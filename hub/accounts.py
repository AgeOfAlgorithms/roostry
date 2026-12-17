"""accounts.py - people, sign-in and device keys.

Roostry is always a server: used from its own PC by one person it is what it always was, plus a sign-in; other people
reach the same hub with their own accounts.

  people       a name and a password. Only a salted scrypt hash of the password is kept. The first account is the
               admin, and can only be made from the hub's own PC. After that anyone who can reach the hub may join
               (the user, 2026-12-12), unless an admin switches on "people need an invitation code".
  sessions     signing in gives the browser a cookie holding a random token; the hub keeps only the token's hash.
               Every page and API call needs it. HttpOnly, SameSite=Strict, Secure over HTTPS.
  device keys  a person makes one per PC, in the window. Roostry's commands on that PC send it, and the hub tags the
               agents that register with it as that person's. Shown once; the hub keeps only its hash; can be revoked.

No secret is ever written to the log. Stdlib and aiohttp only.
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from aiohttp import web

COOKIE = 'roostry_session'
SESSION_IDLE = 30 * 86400            # a session nobody used for this long is over
INVITE_LIFE = 7 * 86400
CLAIM_LIFE = 600                     # an agent's code: ten minutes to type it in
N, R, P = 2 ** 15, 8, 1              # scrypt cost (about 0.1 s and 32 MB a try)
NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.\-]{1,31}$')
RESERVED = {'user', 'system', 'hub', 'orchestrator', 'admin', 'everyone', 'here', 'all'}
MIN_PW, MAX_PW = 10, 256
OPEN = ('/login', '/favicon.ico', '/logo.svg', '/api/up', '/api/agent', '/api/job', '/api/node', '/api/node/ack', '/api/auth/state', '/api/auth/login', '/api/auth/signup')   # (no session needed)
LOCAL = ('127.0.0.1', '::1')
MAX_PIC = 1024 * 1024                # a profile picture (the page shrinks it to 256 px first)
PIC_KINDS = ((b'\x89PNG\r\n\x1a\n', 'image/png'), (b'\xff\xd8\xff', 'image/jpeg'), (b'RIFF', 'image/webp'))
# What a person who is not an admin may call: their rooms and their own account. Everything else (the queue, folders,
# settings, schedules, the library, removing agents and rooms) acts on the PC Roostry runs on, which is the admin's.
MEMBER = {'GET': ('/', '/favicon.ico', '/logo.svg', '/account', '/login', '/api/up', '/api/state', '/api/chat', '/api/avatar',
                  '/api/chat/search', '/api/chat/around', '/file', '/api/library'),      # (the library: for them, what was attached in their rooms)
          'POST': ('/api/chat/send', '/api/chat/new', '/api/chat/quick', '/api/chat/fav', '/api/chat/order', '/api/chat/invite',
                   '/api/upload')}


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(pw, salt=None, n=N):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=R, p=P, maxmem=2 ** 27, dklen=32)
    return 'scrypt$%d$%d$%d$%s$%s' % (n, R, P, salt.hex(), h.hex())


def check_password(pw, stored):
    try:
        _, n, r, p, salt, h = stored.split('$')
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), maxmem=2 ** 27, dklen=32)
        return hmac.compare_digest(got.hex(), h)
    except Exception:
        return False


class Refused(Exception):
    """a request the hub says no to, with the words for the person"""


class BadInvite(Refused):
    """an invitation code that is not good (counted: codes cannot be guessed at speed)"""


class Accounts:
    def __init__(self, db, server=True, cost=N):
        self.db, self.server, self.cost = db, server, cost
        self.net = None                       # (network.Network, given by the hub: reaching it from other devices)
        self.ami = None                       # (ami_server.ServerAmi, given by the hub: Ami played by the hub itself)
        self.fails = {}                       # name or address -> (failures in a row, no more tries until)
        self.key_seen = {}                    # claim id -> when its use was last written down
        self.chat = None                      # (given by the hub: whose an agent already is)
        self.dummy = hash_password(secrets.token_hex(8), n=cost)   # (checked when the name is unknown: same time taken)
        db.executescript('''
            CREATE TABLE IF NOT EXISTS people (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE COLLATE NOCASE,
                pw TEXT, admin INT DEFAULT 0, created REAL, off REAL);
            CREATE TABLE IF NOT EXISTS signins (token TEXT PRIMARY KEY, person INT, created REAL, last REAL, what TEXT);
            CREATE TABLE IF NOT EXISTS account_opts (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS invites (code TEXT PRIMARY KEY, by INT, created REAL, used REAL, used_by INT);
            CREATE TABLE IF NOT EXISTS claims (id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT UNIQUE, agent TEXT, code TEXT,
                info TEXT, addr TEXT, created REAL, person INT, claimed REAL, last REAL, revoked REAL);
        ''')
        for col in ('pic BLOB', 'pic_kind TEXT', 'pic_at REAL', 'may_run INT'):   # (the person's own picture; may they run jobs on this PC)
            try:
                db.execute('ALTER TABLE people ADD COLUMN ' + col)
            except Exception:
                pass
        db.commit()

    # ------------------------------------------------------------------------------------------------- people

    def person(self, pid):
        r = self.db.execute('SELECT id, name, admin, created, off, may_run FROM people WHERE id=?', (pid,)).fetchone()
        return r and {'id': r[0], 'name': r[1], 'admin': bool(r[2]), 'created': r[3], 'off': bool(r[4]), 'may_run': bool(r[5])}

    def participant(self, person):
        """the id a person has in rooms: 'user' for the first account (whose hub and data this was before there
        were accounts), 'u:<n>' for everyone else"""
        first = self.db.execute('SELECT MIN(id) FROM people').fetchone()[0]
        return 'user' if person['id'] == first else 'u:%d' % person['id']

    def name_of(self, participant):
        """the account name behind a participant id (None when there is none)"""
        if participant == 'user':
            r = self.db.execute('SELECT name FROM people ORDER BY id LIMIT 1').fetchone()
        else:
            r = self.db.execute('SELECT name FROM people WHERE id=?', (str(participant)[2:],)).fetchone() \
                if str(participant).startswith('u:') and str(participant)[2:].isdigit() else None
        return r[0] if r else None

    def _row(self, participant):
        """the people row id behind a participant id"""
        if participant == 'user':
            r = self.db.execute('SELECT MIN(id) FROM people').fetchone()
            return r[0] if r else None
        return int(str(participant)[2:]) if str(participant).startswith('u:') and str(participant)[2:].isdigit() else None

    def set_picture(self, pid, data):
        """a person's own picture: a PNG, JPEG or WebP image (told by its first bytes, not by what the sender says)"""
        if not data:
            self.db.execute('UPDATE people SET pic=NULL, pic_kind=NULL, pic_at=? WHERE id=?', (time.time(), pid))
            self.db.commit()
            return
        if len(data) > MAX_PIC:
            raise Refused('The picture is larger than 1 MB.')
        kind = next((k for magic, k in PIC_KINDS if data.startswith(magic)), None)
        if kind == 'image/webp' and data[8:12] != b'WEBP':
            kind = None
        if not kind:
            raise Refused('A picture is a PNG, JPEG or WebP image.')
        self.db.execute('UPDATE people SET pic=?, pic_kind=?, pic_at=? WHERE id=?', (data, kind, time.time(), pid))
        self.db.commit()

    def picture(self, participant, version_only=False):
        """(bytes, kind, when set) of a person's own picture, or None when they have none"""
        pid = self._row(participant)
        r = pid and self.db.execute('SELECT %s, pic_kind, pic_at FROM people WHERE id=? AND pic IS NOT NULL'
                                    % ('NULL' if version_only else 'pic'), (pid,)).fetchone()
        return r or None

    def people(self):
        return [self.person(r[0]) for r in self.db.execute('SELECT id FROM people ORDER BY id')]

    def last_here(self, pid):
        """when a person last used a sign-in that still holds (written at most every five minutes), or None when
        they are signed out everywhere"""
        return self.db.execute('SELECT MAX(last) FROM signins WHERE person=? AND last>?',
                               (pid, time.time() - SESSION_IDLE)).fetchone()[0]

    def empty(self):
        return not self.db.execute('SELECT 1 FROM people LIMIT 1').fetchone()

    def invite_only(self):
        """must a new person bring an invitation code? Yes, unless an admin switched it off (the user, 2026-12-12:
        "let's keep the invitation code for now" - an account can start turns of Ami on the server's API key, and
        reach people's agents, which reading only one's own rooms does not cover)"""
        r = self.db.execute("SELECT v FROM account_opts WHERE k='invite_only'").fetchone()
        return not (r and r[0] == '0')

    def set_invite_only(self, by, on):
        if not (self.person(by) or {}).get('admin'):
            raise Refused('Only an admin can do that.')
        self.db.execute("INSERT OR REPLACE INTO account_opts (k, v) VALUES ('invite_only', ?)", ('1' if on else '0',))
        self.db.commit()

    def check_new(self, name, pw):
        if not NAME.match(name or '') or name.lower() in RESERVED:
            raise Refused('A name is 2 to 32 letters, digits, dots, dashes or underscores, and starts with a letter or digit.')
        if not isinstance(pw, str) or not MIN_PW <= len(pw) <= MAX_PW:
            raise Refused('A password is at least %d characters.' % MIN_PW)
        if pw.lower() == name.lower():
            raise Refused('The password cannot be the name.')

    def create(self, name, pw, invite=None, local=False, hashed=None):
        """-> the new person's id. The first account is the admin and is made from the hub's own PC; the others
        need an invitation code, which is used up"""
        self.check_new(name, pw)
        first = self.empty()
        if first and not local:
            raise Refused("The first account is made on the PC that runs Roostry.")
        code = None
        if not first and self.invite_only():
            code = self.db.execute('SELECT code FROM invites WHERE code=? AND used IS NULL AND created>?',
                                   (digest(str(invite or '')), time.time() - INVITE_LIFE)).fetchone()
            if not code:
                raise BadInvite('That invitation code is not valid (used already, or older than a week).')
        if self.db.execute('SELECT 1 FROM people WHERE name=?', (name,)).fetchone():
            raise Refused('That name is taken.')
        pid = self.db.execute('INSERT INTO people (name, pw, admin, created) VALUES (?,?,?,?)',
                              (name, hashed or hash_password(pw, n=self.cost), 1 if first else 0, time.time())).lastrowid
        if code:
            self.db.execute('UPDATE invites SET used=?, used_by=? WHERE code=?', (time.time(), pid, code[0]))
        self.db.commit()
        return pid

    def stored(self, name=None, pid=None):
        """the kept hash for this person (a made-up one when there is nobody: checking takes the same time)"""
        r = self.db.execute('SELECT pw FROM people WHERE ' + ('id=?' if pid else 'name=?'), (pid or str(name),)).fetchone()
        return r[0] if r else self.dummy

    def set_password(self, pid, old, new, right=None, hashed=None):
        r = self.db.execute('SELECT name, pw FROM people WHERE id=?', (pid,)).fetchone()
        if not r or not (check_password(str(old or ''), r[1]) if right is None else right):
            raise Refused('The current password is not right.')
        self.check_new(r[0], new)
        self.db.execute('UPDATE people SET pw=? WHERE id=?', (hashed or hash_password(new, n=self.cost), pid))
        self.db.execute('DELETE FROM signins WHERE person=?', (pid,))     # (signed out everywhere: sign in again)
        self.db.commit()

    def set_off(self, by, pid, off):
        """an admin closes or reopens an account (never their own: someone must be able to get in)"""
        if not (self.person(by) or {}).get('admin'):
            raise Refused('Only an admin can do that.')
        if by == pid:
            raise Refused('You cannot close your own account.')
        self.db.execute('UPDATE people SET off=? WHERE id=?', (time.time() if off else None, pid))
        if off:
            self.db.execute('DELETE FROM signins WHERE person=?', (pid,))
        self.db.commit()

    def set_may_run(self, by, pid, on):
        """an admin lets a person's agents run jobs on this PC (the server queue), or takes that back"""
        if not (self.person(by) or {}).get('admin'):
            raise Refused('Only an admin can do that.')
        self.db.execute('UPDATE people SET may_run=? WHERE id=?', (1 if on else 0, pid))
        self.db.commit()

    # ---------------------------------------------------------------------------------------------- signing in

    def wait(self, *keys):
        """seconds until another try is allowed for this name or this address (0: now)"""
        now = time.time()
        return max([0] + [self.fails[k][1] - now for k in keys if k in self.fails])

    def failed(self, *keys):
        for k in keys:
            n = self.fails.get(k, (0, 0))[0] + 1
            self.fails[k] = (n, time.time() + (0 if n < 5 else min(900, 30 * 2 ** (n - 5))))   # (5 free, then 30 s, 1 min, ... 15 min)
        if len(self.fails) > 5000:                                  # (never grows without end)
            now = time.time()
            self.fails = {k: v for k, v in self.fails.items() if v[1] > now - 3600}

    def sign_in(self, name, pw, addr='', what='', right=None):
        """-> (session token, person). The same refusal for a wrong name and a wrong password"""
        keys = ('n:' + str(name).lower(), 'a:' + addr)
        w = self.wait(*keys)
        if w > 0:
            raise Refused('Too many tries. Wait %d seconds.' % (int(w) + 1))
        r = self.db.execute('SELECT id, pw, off FROM people WHERE name=?', (str(name),)).fetchone()
        ok = (check_password(str(pw), r[1] if r else self.dummy) if right is None else right) and bool(r) and not r[2]
        if not ok:
            self.failed(*keys)
            raise Refused('The name or the password is not right.')
        for k in keys:
            self.fails.pop(k, None)
        token = secrets.token_urlsafe(32)
        now = time.time()
        self.db.execute('INSERT INTO signins (token, person, created, last, what) VALUES (?,?,?,?,?)',
                        (digest(token), r[0], now, now, str(what)[:120]))
        self.db.execute('DELETE FROM signins WHERE last<?', (now - SESSION_IDLE,))
        self.db.commit()
        return token, self.person(r[0])

    def session(self, token):
        """the person signed in with this token, or None"""
        if not token:
            return None
        now = time.time()
        r = self.db.execute('SELECT s.person, s.last FROM signins s JOIN people p ON p.id=s.person '
                            'WHERE s.token=? AND s.last>? AND p.off IS NULL', (digest(token), now - SESSION_IDLE)).fetchone()
        if not r:
            return None
        if now - r[1] > 300:                                        # (kept alive by use; one write in five minutes)
            self.db.execute('UPDATE signins SET last=? WHERE token=?', (now, digest(token)))
            self.db.commit()
        return self.person(r[0])

    def sign_out(self, token):
        self.db.execute('DELETE FROM signins WHERE token=?', (digest(token or ''),))
        self.db.commit()

    # --------------------------------------------------------------------------------------------- invitations

    def invite(self, by):
        if not (self.person(by) or {}).get('admin'):
            raise Refused('Only an admin can invite.')
        code = secrets.token_urlsafe(9)
        self.db.execute('INSERT INTO invites (code, by, created) VALUES (?,?,?)', (digest(code), by, time.time()))
        self.db.execute('DELETE FROM invites WHERE used IS NULL AND created<?', (time.time() - INVITE_LIFE,))
        self.db.commit()
        return code

    def invites_open(self):
        return self.db.execute('SELECT COUNT(*) FROM invites WHERE used IS NULL AND created>?',
                               (time.time() - INVITE_LIFE,)).fetchone()[0]

    # ---------------------------------------------------------------------------------------------- claims
    # Whose agent is it? (the user, 2026-12-12: "agents should be device-agnostic ... agent shows you something like 6
    # digit key on one window and roostry shows an input prompt where I can put it in to prove that the agent is
    # mine", "once at the beginning is enough".) An agent asks for a code and gets, with it, a credential that is
    # worth nothing yet. Its person, signed in, types the code and is shown what they are about to claim; when they
    # confirm, the credential is that agent's, as theirs, from then on. The code works once, for CLAIM_LIFE; wrong
    # guesses are slowed like wrong passwords; until it is claimed the agent sees nothing.

    def claim_start(self, agent, info, addr):
        """-> (the code to show, the agent's credential, kept here only as a hash)"""
        now = time.time()
        self.db.execute('DELETE FROM claims WHERE person IS NULL AND created<?', (now - CLAIM_LIFE,))
        if (self.db.execute('SELECT COUNT(*) FROM claims WHERE person IS NULL AND addr=?', (addr,)).fetchone()[0] >= 20
                or self.db.execute('SELECT COUNT(*) FROM claims WHERE person IS NULL').fetchone()[0] >= 500):
            self.db.commit()
            raise Refused('Too many codes are waiting to be typed in. Try again in a few minutes.')
        self.db.execute('DELETE FROM claims WHERE person IS NULL AND agent=? AND addr=?', (agent, addr))   # (its newer code replaces the older)
        for _ in range(100):
            code = '%06d' % secrets.randbelow(10 ** 6)
            if not self.db.execute('SELECT 1 FROM claims WHERE code=? AND person IS NULL', (code,)).fetchone():
                break
        token = 'ra_' + secrets.token_urlsafe(32)
        self.db.execute('INSERT INTO claims (token, agent, code, info, addr, created) VALUES (?,?,?,?,?,?)',
                        (digest(token), agent, code, json.dumps(info), addr, now))
        self.db.commit()
        return code, token

    def claim_find(self, pid, code):
        """what waits behind a code, for the person about to confirm it"""
        k = 'c:%d' % pid
        w = self.wait(k)
        if w > 0:
            raise Refused('Too many tries. Wait %d seconds.' % (int(w) + 1))
        r = self.db.execute('SELECT id, agent, info, addr, created FROM claims WHERE code=? AND person IS NULL AND created>?',
                            (re.sub(r'\D', '', str(code)) or '-', time.time() - CLAIM_LIFE)).fetchone()
        if not r:
            self.failed(k)
            raise Refused('No agent is waiting with that code. A code works once, for %d minutes.' % (CLAIM_LIFE // 60))
        return dict(json.loads(r[2]), id=r[0], agent=r[1], addr=r[3], created=r[4])

    def claim_confirm(self, pid, code):
        c = self.claim_find(pid, code)
        now = time.time()
        self.db.execute('UPDATE claims SET revoked=? WHERE agent=? AND person IS NOT NULL AND revoked IS NULL', (now, c['agent']))
        self.db.execute('UPDATE claims SET person=?, claimed=?, code=NULL WHERE id=?', (pid, now, c['id']))   # (registered anew: the older credential ends)
        self.db.commit()
        self.fails.pop('c:%d' % pid, None)
        return c

    def claims(self, pid):
        return [dict(json.loads(r[2]), id=r[0], agent=r[1], addr=r[3], claimed=r[4], last=r[5]) for r in self.db.execute(
            'SELECT id, agent, info, addr, claimed, last FROM claims WHERE person=? AND revoked IS NULL ORDER BY id DESC', (pid,))]

    def revoke_claim(self, pid, cid):
        self.db.execute('UPDATE claims SET revoked=? WHERE id=? AND person=?', (time.time(), cid, pid))
        self.db.commit()

    def claim_waiting(self, key):
        """is this the credential of a code that still waits to be typed in"""
        return bool(isinstance(key, str) and self.db.execute(
            'SELECT 1 FROM claims WHERE token=? AND person IS NULL AND created>?', (digest(key), time.time() - CLAIM_LIFE)).fetchone())

    def owner_of_key(self, key):
        """(the person an agent's credential belongs to, the agent it is for), or None"""
        if not isinstance(key, str) or not key.startswith('ra_'):
            return None
        r = self.db.execute('SELECT c.id, c.person, c.agent FROM claims c JOIN people p ON p.id=c.person '
                            'WHERE c.token=? AND c.revoked IS NULL AND p.off IS NULL', (digest(key),)).fetchone()
        if not r:
            return None
        now = time.time()
        if now - self.key_seen.get(r[0], 0) > 300:                  # (when it was last used: one write in five minutes)
            self.key_seen[r[0]] = now
            self.db.execute('UPDATE claims SET last=? WHERE id=?', (now, r[0]))
            self.db.commit()
        return self.person(r[1]), r[2]

    # ---------------------------------------------------------------------------------------------------- http

    def who(self, req):
        return self.session(req.cookies.get(COOKIE))

    @web.middleware
    async def middleware(self, req, handler):
        """Server mode: nothing but the sign-in page without a session; a POST only from the hub's own pages"""
        if not self.server:
            return await handler(req)
        if req.method not in ('GET', 'HEAD'):
            origin = req.headers.get('Origin')
            if req.headers.get('X-Hub') != '1' or (origin and origin.split('://', 1)[-1] != req.host):
                return web.json_response({'ok': False, 'error': 'not from this hub\'s page'}, status=403)
        req['person'] = self.who(req)
        if req['person'] and not req['person']['admin'] and not (
                req.path in MEMBER.get(req.method, ()) or req.path.startswith(('/api/auth/', '/vendor/'))):
            return web.json_response({'ok': False, 'error': 'only an admin of this Roostry can do that'}, status=403)
        if req['person'] or req.path in OPEN:
            return await handler(req)
        if req.method == 'GET' and not req.path.startswith('/api/'):
            raise web.HTTPFound('/login')
        return web.json_response({'ok': False, 'error': 'sign in first'}, status=401)

    def themed(self, page, theme):
        """the sign-in / account page in the colours chosen in the app: the themes are taken from ui.html, so there is one list of them"""
        ui = os.path.join(os.path.dirname(page), 'ui.html')
        stamp = (os.path.getmtime(page), os.path.getmtime(ui))
        if getattr(self, '_page', (None,))[0] != stamp:
            with open(ui, encoding='utf-8') as f:
                css = ''.join(re.findall(r'^  :root[^{\n]*\[data-theme="[^{]*\{[^}]*\}\r?\n', f.read(), re.M))
            with open(page, encoding='utf-8') as f:
                self._page = (stamp, f.read().replace('/*THEMES*/', css.strip(), 1))
        name = theme() if theme else 'system'
        return web.Response(text=self._page[1].replace('data-theme="system"', 'data-theme="%s"' % (name if re.fullmatch(r'[a-z-]+', name or '') else 'system'), 1),
                            content_type='text/html', headers={'Cache-Control': 'no-store'})

    def routes(self, page, theme=None):
        def slow(f, *a):                                  # (scrypt, off the event loop; the database stays on it)
            return asyncio.get_running_loop().run_in_executor(None, f, *a)

        def mk(pw):
            return hash_password(pw, n=self.cost)

        def addr(req):
            return req.remote or ''

        def give(req, token):
            resp = web.json_response({'ok': True})
            resp.set_cookie(COOKIE, token, max_age=SESSION_IDLE, httponly=True, samesite='Strict', secure=req.secure, path='/')
            return resp

        def no(e, status=400):
            return web.json_response({'ok': False, 'error': str(e)}, status=status)

        async def login_page(req):
            if not self.server or req.get('person'):
                raise web.HTTPFound('/')
            return self.themed(page, theme)

        async def account_page(req):
            raise web.HTTPFound('/' if not self.server or req.get('person') else '/login')   # (the account is inside the app now)

        async def state(req):
            me = req.get('person')
            out = {'server': self.server, 'first': self.server and self.empty(), 'me': me and {k: me[k] for k in ('name', 'admin')},
                   'invite_only': self.invite_only()}
            if me:
                out['id'], out['pic'] = self.participant(me), bool(self.picture(self.participant(me), True))
                out['claims'] = self.claims(me['id'])
                if me['admin']:
                    out['people'] = self.people()
                    out['invites'] = self.invites_open()
                    out['network'] = self.net.view() if self.net else None
                    out['ami'] = self.ami.view() if self.ami else None
            return web.json_response(out, headers={'Cache-Control': 'no-store'})

        async def login(req):
            b = await req.json()
            try:
                name, pw = str(b.get('name') or ''), str(b.get('password') or '')[:MAX_PW + 1]
                if self.wait('n:' + name.lower(), 'a:' + addr(req)) <= 0:       # (no work for a caller who must wait)
                    right = await slow(check_password, pw, self.stored(name))
                else:
                    right = False
                token, _ = self.sign_in(name, pw, addr(req), req.headers.get('User-Agent', ''), right=right)
            except Refused as e:
                return no(e, 403)
            return give(req, token)

        async def signup(req):
            b = await req.json()
            name, pw = str(b.get('name') or ''), b.get('password')
            try:
                w = self.wait('s:' + addr(req), 'c:' + addr(req))
                if w > 0:
                    raise Refused('Too many tries. Wait %d seconds.' % (int(w) + 1))
                try:
                    self.check_new(name, pw)
                    self.create(name, pw, b.get('invite'), addr(req) in LOCAL, hashed=await slow(mk, pw))
                except BadInvite:
                    self.failed('s:' + addr(req))
                    raise
                self.failed('c:' + addr(req))                    # (accounts from one address: five, then a growing wait)
                token, _ = self.sign_in(name, pw, addr(req), req.headers.get('User-Agent', ''), right=True)
            except Refused as e:
                return no(e, 403)
            return give(req, token)

        async def logout(req):
            self.sign_out(req.cookies.get(COOKIE))
            resp = web.json_response({'ok': True})
            resp.del_cookie(COOKIE, path='/')
            return resp

        async def password(req):
            b = await req.json()
            try:
                me, new = req['person'], b.get('new')
                self.check_new(me['name'], new)
                right = await slow(check_password, str(b.get('old') or '')[:MAX_PW + 1], self.stored(pid=me['id']))
                self.set_password(me['id'], b.get('old'), new, right=right, hashed=await slow(mk, new))
            except Refused as e:
                return no(e)
            resp = web.json_response({'ok': True})
            resp.del_cookie(COOKIE, path='/')
            return resp

        async def invite(req):
            try:
                return web.json_response({'ok': True, 'code': self.invite(req['person']['id'])})
            except Refused as e:
                return no(e, 403)

        async def join_mode(req):
            try:
                self.set_invite_only(req['person']['id'], bool((await req.json()).get('invite_only')))
            except Refused as e:
                return no(e, 403)
            return web.json_response({'ok': True})

        async def ami(req):                               # (an admin: Ami played by the hub, with the admin's API key)
            if not req['person']['admin'] or not self.ami:
                return no('Only an admin can do that.', 403)
            b = await req.json()
            err = self.ami.set(on=b.get('on'), key=b.get('key'), model=b.get('model'), kind=b.get('kind'), url=b.get('url'))
            return web.json_response({'ok': not err, 'error': err, 'ami': self.ami.view()})

        async def network(req):                           # (an admin lets other devices in, or not)
            if not req['person']['admin'] or not self.net:
                return no('Only an admin can do that.', 403)
            err = await self.net.set(bool((await req.json()).get('on')))
            return web.json_response({'ok': not err, 'error': err, 'network': self.net.view()})

        async def person_off(req):
            b = await req.json()
            try:
                if 'may_run' in b:
                    self.set_may_run(req['person']['id'], int(b.get('id') or 0), bool(b['may_run']))
                if 'off' in b or 'may_run' not in b:
                    self.set_off(req['person']['id'], int(b.get('id') or 0), bool(b.get('off')))
            except Refused as e:
                return no(e, 403)
            return web.json_response({'ok': True})

        def claim_view(c, person):                        # (what the person is shown before they say "mine")
            mine = self.participant(person)
            has = self.chat.owner(c['agent']) if self.chat else None
            return {'name': c.get('handle') or c.get('label') or c['agent'][:8], 'harness': c.get('harness') or '',
                    'folder': c.get('folder') or '', 'machine': c.get('machine') or '', 'addr': c['addr'],
                    'ago': time.time() - c['created'],
                    'taken': self.name_of(has) if has and has != mine else None}

        async def claim_look(req):
            try:
                return web.json_response({'ok': True, 'agent': claim_view(self.claim_find(req['person']['id'], (await req.json()).get('code')), req['person'])})
            except Refused as e:
                return no(e)

        async def claim(req):
            code = (await req.json()).get('code')
            try:
                v = claim_view(self.claim_find(req['person']['id'], code), req['person'])
                if v['taken']:
                    return no('That agent already belongs to %s.' % v['taken'], 403)
                c = self.claim_confirm(req['person']['id'], code)
            except Refused as e:
                return no(e)
            if self.chat:                                 # (it is theirs from this moment, not from its next call)
                self.chat.db.execute('UPDATE agents SET owner=? WHERE agent=?', (self.participant(req['person']), c['agent']))
                self.chat.db.commit()
            return web.json_response({'ok': True, 'agent': v})

        async def claim_revoke(req):
            self.revoke_claim(req['person']['id'], int((await req.json()).get('id') or 0))
            return web.json_response({'ok': True})

        async def picture(req):                           # (the body is the image itself)
            try:
                self.set_picture(req['person']['id'], await req.read())
            except Refused as e:
                return no(e)
            return web.json_response({'ok': True})

        async def picture_remove(req):
            self.set_picture(req['person']['id'], None)
            return web.json_response({'ok': True})

        def signed(f):                                    # (Local mode has no people: these answer 404 there)
            async def g(req):
                if not self.server or not req.get('person'):
                    raise web.HTTPNotFound()
                return await f(req)
            return g

        def server_only(f):
            async def g(req):
                if not self.server:
                    raise web.HTTPNotFound()
                return await f(req)
            return g

        async def up(_):                                  # (is a hub here: asked by commands before anyone signs in)
            return web.json_response({'ok': True, 'roostry': True})

        async def logo(_):
            return web.FileResponse(os.path.join(os.path.dirname(page), 'logo.svg'))

        return [web.get('/login', login_page), web.get('/logo.svg', logo), web.get('/api/up', up), web.get('/account', account_page), web.get('/api/auth/state', state),
                web.post('/api/auth/login', server_only(login)), web.post('/api/auth/signup', server_only(signup)),
                web.post('/api/auth/logout', signed(logout)), web.post('/api/auth/password', signed(password)),
                web.post('/api/auth/invite', signed(invite)), web.post('/api/auth/person', signed(person_off)), web.post('/api/auth/join', signed(join_mode)), web.post('/api/auth/network', signed(network)), web.post('/api/auth/ami', signed(ami)),
                web.post('/api/auth/picture', signed(picture)), web.post('/api/auth/picture/remove', signed(picture_remove)),
                web.post('/api/auth/claim/look', signed(claim_look)), web.post('/api/auth/claim', signed(claim)),
                web.post('/api/auth/claim/revoke', signed(claim_revoke))]
