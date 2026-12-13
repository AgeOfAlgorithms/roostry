#!/usr/bin/env python
"""test_accounts.py - Server mode (people, sign-in, invitations, agents claimed by code) against a throwaway hub.

    python tools/test_accounts.py
"""
import atexit
import hashlib
import re
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HUBCLI = os.path.join(HERE, 'hub.py')
TMP = tempfile.mkdtemp(prefix='hubacct')
PORT = 47975
BASE = dict(os.environ, TURN_TEST='1', TURN_PORT=str(PORT), TURN_DIR=TMP, HUB_CLAUDE_HOME=os.path.join(TMP, 'claude'),
            ROOSTRY_NET_HOST='127.0.0.1', ROOSTRY_AMI_FAKE='ssssssss', ROOSTRY_HOME=os.path.join(TMP, 'nohome'))   # (a stand-in for the model API)       # (the https port of the test never opens to the network)
for k in ('HUB_AGENT', 'HUB_SESSION', 'HUB_HARNESS', 'ROOSTRY_SESSION'):
    BASE.pop(k, None)
os.makedirs(os.path.join(TMP, 'claude'))
json.dump({'wake_notify': False}, open(os.path.join(TMP, 'config.json'), 'w'))
PY = sys.executable
fails = []
KIM = 'u:3'                            # (kim is the third account: the id she has in rooms)


def stop_test_hub():
    try:
        pid = open(os.path.join(TMP, 'hub.log')).read().split('pid ')[1].split()[0].strip(',')
        subprocess.run(['taskkill', '/F', '/PID', pid] if os.name == 'nt' else ['kill', pid], capture_output=True)
    except (OSError, IndexError):
        pass


atexit.register(stop_test_hub)


def check(name, ok, detail=''):
    print(('ok    ' if ok else 'FAIL  ') + name + (' - ' + str(detail)[:600] if detail and not ok else ''), flush=True)
    if not ok:
        fails.append(name)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)
LAST = {}                              # (the last answer's content type and bytes)


def http(path, body=None, cookie=None, headers=None, raw=None):
    """-> (status, json or text, the session cookie the answer set or None, Location)"""
    h = dict({'Content-Type': 'application/json', 'X-Hub': '1'}, **(headers or {}))
    if cookie:
        h['Cookie'] = 'roostry_session=' + cookie
    h = {k: v for k, v in h.items() if v is not None}
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (PORT + 1, path),
                                 data=raw if raw is not None else json.dumps(body).encode() if body is not None else None, headers=h)
    try:
        r = OPENER.open(req, timeout=10)
    except urllib.error.HTTPError as e:
        r = e
    data, sc = r.read(), r.headers.get('Set-Cookie') or ''
    LAST['type'], LAST['bytes'] = r.headers.get('Content-Type'), data
    raw = data.decode('utf-8', 'replace')
    try:
        raw = json.loads(raw)
    except ValueError:
        pass
    got = sc.split('roostry_session=')[1].split(';')[0] if 'roostry_session=' in sc else None
    return r.status if hasattr(r, 'status') else r.code, raw, got, r.headers.get('Location'), sc


subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, CLAUDE_CODE_SESSION_ID='aaaaaaaa-acct'), capture_output=True, timeout=60)

# ---- nobody signed in: the sign-in page and nothing else
s, b, _, loc, _ = http('/')
check('without a session the window goes to the sign-in page', s == 302 and loc == '/login', (s, loc))
s, b, *_ = http('/api/state')
check('... and the hub tells nothing', s == 401 and 'running' not in str(b), (s, b))
s, b, *_ = http('/api/chat/poll')
check('... nor the chat', s == 401, (s, b))
s, b, *_ = http('/api/chat/send', {'room': 'general', 'text': 'hi'})
check('... and nobody can post', s == 401, (s, b))
s, b, *_ = http('/login')
check('the sign-in page is served', s == 200 and 'Roostry' in str(b), s)
s, b, *_ = http('/api/auth/state')
check('a new server says that nobody has an account yet', s == 200 and b.get('server') and b.get('first') and not b.get('me'), b)

# ---- the first account
s, b, *_ = http('/api/auth/signup', {'name': 'sam', 'password': 'short'})
check('a short password is refused', s == 403 and 'at least' in b.get('error', ''), b)
s, b, *_ = http('/api/auth/signup', {'name': 'user', 'password': 'long enough pw 1'})
check('a reserved name is refused', s == 403, b)
s, b, *_ = http('/api/auth/signup', {'name': 'sam', 'password': 'long enough pw 1'}, headers={'X-Hub': None})
check('a sign-up that is not from the hub\'s page is refused', s == 403, (s, b))
s, b, *_ = http('/api/auth/signup', {'name': 'sam', 'password': 'long enough pw 1'}, headers={'Origin': 'http://evil.example'})
check('... also one sent by another site\'s page', s == 403, (s, b))
s, b, sam, _, sc = http('/api/auth/signup', {'name': 'sam', 'password': 'long enough pw 1'})
check('the first account is made and signed in', s == 200 and b.get('ok') and sam, (s, b))
check('the cookie is not readable by scripts and is not sent from other sites', 'HttpOnly' in sc and 'SameSite=Strict' in sc, sc)
s, b, *_ = http('/api/auth/state', cookie=sam)
check('the first account is the admin', b.get('me') == {'name': 'sam', 'admin': True} and not b.get('first'), b)
s, b, *_ = http('/api/state', cookie=sam)
check('signed in, the hub answers', s == 200 and 'running' in b, (s, str(b)[:200]))
s, b, *_ = http('/', cookie=sam)
check('... and the window opens', s == 200, s)

# ---- what is kept
db = sqlite3.connect(os.path.join(TMP, 'hub.db')) if os.path.exists(os.path.join(TMP, 'hub.db')) else None
if db is None:
    import glob
    db = sqlite3.connect(glob.glob(os.path.join(TMP, '*.db'))[0])
pw = db.execute("SELECT pw FROM people WHERE name='sam'").fetchone()[0]
check('the password is kept only as a salted scrypt hash', pw.startswith('scrypt$') and 'long enough' not in pw, pw[:20])
tok = [r[0] for r in db.execute('SELECT token FROM signins')]
check('the session token is kept only as a hash', tok and sam not in tok, tok)
log = open(os.path.join(TMP, 'hub.log'), encoding='utf-8', errors='replace').read()
check('neither is in the log', 'long enough' not in log and sam not in log)

# ---- more people: with an invitation code from an admin, unless an admin opens joining to anyone who can reach the hub
s, b, *_ = http('/api/auth/state')
check('joining needs an invitation code unless an admin says otherwise', b.get('invite_only') is True, b)
s, b, *_ = http('/api/auth/signup', {'name': 'lee', 'password': 'a third long pw 33'})
check('... so nobody joins without one', s == 403 and 'invitation' in b.get('error', ''), (s, b))
s, b, *_ = http('/api/auth/join', {'invite_only': False}, cookie=sam)
check('the admin can open joining', s == 200 and http('/api/auth/state')[1].get('invite_only') is False, (s, b))
s, b, lee, *_ = http('/api/auth/signup', {'name': 'lee', 'password': 'a third long pw 33'})
check('a second person joins without a code', s == 200 and lee, (s, b))
s, b, *_ = http('/api/auth/join', {'invite_only': True}, cookie=lee)
check('only an admin can ask for invitation codes', s == 403 and http('/api/auth/state')[1].get('invite_only') is False, (s, b))
s, b, *_ = http('/api/auth/join', {'invite_only': True}, cookie=sam)
check('the admin switches invitation codes on', s == 200 and http('/api/auth/state')[1].get('invite_only') is True, (s, b))
s, b, *_ = http('/api/auth/signup', {'name': 'kim', 'password': 'another long pw 2'})
check('a second account without an invitation is refused', s == 403 and 'invitation' in b.get('error', ''), b)
s, b, *_ = http('/api/auth/signup', {'name': 'kim', 'password': 'another long pw 2', 'invite': 'guess'})
check('... and with a made-up code', s == 403, b)
s, b, *_ = http('/api/auth/invite', {}, cookie=sam)
code = b.get('code')
check('the admin makes an invitation code', s == 200 and code, b)
s, b, *_ = http('/api/auth/signup', {'name': 'Sam', 'password': 'another long pw 2', 'invite': code})
check('a taken name is refused (whatever the capitals)', s == 403 and 'taken' in b.get('error', ''), b)
s, b, kim, *_ = http('/api/auth/signup', {'name': 'kim', 'password': 'another long pw 2', 'invite': code})
check('with the code, the second person gets an account', s == 200 and kim, (s, b))
s, b, *_ = http('/api/auth/state', cookie=kim)
check('... which is not an admin, and sees no list of people', b.get('me') == {'name': 'kim', 'admin': False} and 'people' not in b, b)
s, b, *_ = http('/api/auth/signup', {'name': 'max', 'password': 'a fourth long pw 4', 'invite': code})
check('the code works once', s == 403, b)
s, b, *_ = http('/api/auth/invite', {}, cookie=kim)
check('only an admin invites', s == 403, b)
check('the invitation code is kept only as a hash', code not in [r[0] for r in db.execute('SELECT code FROM invites')])

# ---- signing in and out
s, b, *_ = http('/api/auth/login', {'name': 'kim', 'password': 'wrong'})
e1 = b.get('error')
s2, b2, *_ = http('/api/auth/login', {'name': 'nobody', 'password': 'wrong'})
check('a wrong password and an unknown name get the same refusal', s == s2 == 403 and e1 == b2.get('error'), (b, b2))
s, b, kim2, *_ = http('/api/auth/login', {'name': 'KIM', 'password': 'another long pw 2'})
check('the right password signs in (a second session)', s == 200 and kim2 and kim2 != kim, (s, b))
s, b, *_ = http('/api/auth/logout', {}, cookie=kim2)
s2, b2, *_ = http('/api/state', cookie=kim2)
s3, b3, *_ = http('/api/state', cookie=kim)
check('signing out ends that session only', s == 200 and s2 == 401 and s3 == 200, (s, s2, s3))
s, b, *_ = http('/api/state', cookie='made-up-token')
check('a made-up session token is nobody', s == 401, s)

def cli(agent, *args, key=None, home=None):
    env = dict(BASE, CLAUDE_CODE_SESSION_ID=agent)
    if key:
        env['ROOSTRY_KEY'] = key
    if home:
        env['ROOSTRY_HOME'] = home
    r = subprocess.run([PY, HUBCLI] + list(args), env=env, capture_output=True, text=True, timeout=60)
    return r.stdout + r.stderr


def code_of(out):
    m = re.search(r'CODE:\s+(\d{3}) (\d{3})', out)
    return m.group(1) + m.group(2) if m else None


def cred_of(agent, home):
    f = os.path.join(home, 'agents', hashlib.sha256(agent.encode()).hexdigest()[:24] + '.json')
    return json.load(open(f))['token'] if os.path.exists(f) else None


# ---- whose agent is it: the agent shows a code, its person types it in (once per agent)
HOME1 = os.path.join(TMP, 'home')                      # (where "this PC's" agents keep what they got)
out = cli('kkkkkkkk-acct', 'claim', '--no-wait', home=HOME1)
code, key = code_of(out), cred_of('kkkkkkkk-acct', HOME1)
check('an agent asks for a code to show its person', bool(code) and str(key).startswith('ra_'), out[:300])
out = cli('kkkkkkkk-acct', 'who', key=key)
check('until the code is typed in, the agent sees nothing and is not listed',
      'has not been typed in yet' in out and db.execute("SELECT 1 FROM agents WHERE agent='kkkkkkkk-acct'").fetchone() is None, out[:300])
s, b, *_ = http('/api/auth/claim/look', {'code': code})
check('typing a code needs a signed-in person', s in (401, 404), (s, b))
s, b, *_ = http('/api/auth/claim/look', {'code': '000000' if code != '000000' else '111111'}, cookie=kim)
check('a wrong code finds nothing', s == 400 and 'No agent is waiting' in b.get('error', ''), (s, b))
s, b, *_ = http('/api/auth/claim/look', {'code': code[:3] + ' ' + code[3:]}, cookie=kim)
shown = b.get('agent') or {}
check('the person is shown what they are about to claim: program, folder, machine, where it came from',
      s == 200 and shown.get('harness') == 'claude-code' and shown.get('folder') and shown.get('machine') and shown.get('addr') == 'this PC', b)
check('... and looking claims nothing', 'has not been typed in yet' in cli('kkkkkkkk-acct', 'who', key=key))
s, b, *_ = http('/api/auth/claim', {'code': code}, cookie=kim)
check('the person confirms', s == 200 and b.get('ok'), (s, b))
s, b, *_ = http('/api/auth/claim', {'code': code}, cookie=lee)
check('a code works once', s == 400, (s, b))
s, b, *_ = http('/api/auth/state', cookie=kim)
kid = (b.get('claims') or [{}])[0].get('id')
check('the agent is listed on its person\'s account page, without its credential', len(b.get('claims', [])) == 1 and key not in json.dumps(b), b)
check('the credential is kept only as a hash', key not in [r[0] for r in db.execute('SELECT token FROM claims')])
out = cli('kkkkkkkk-acct', 'claim', '--no-wait', home=HOME1)
check('an agent that is registered does not ask again', 'already registered' in out and 'kim' in out, out[:300])
for _ in range(6):
    s, b, *_ = http('/api/auth/claim/look', {'code': '999999'}, cookie=lee)
check('guessing codes is slowed', s == 400 and 'Wait' in b.get('error', ''), b)


def owner_of(agent):
    r = db.execute('SELECT owner FROM agents WHERE agent=?', (agent,)).fetchone()
    return r and r[0]


# ---- whose agent is it
out = cli('bbbbbbbb-acct', 'who')
check('an agent on the hub\'s own PC that never registered is the first person\'s', 'you are @' in out and owner_of('bbbbbbbb-acct') == 'user', (out[:200], owner_of('bbbbbbbb-acct')))
out = cli('kkkkkkkk-acct', 'who', key=key)
check('an agent a person claimed is that person\'s', 'you are @' in out and owner_of('kkkkkkkk-acct') == KIM, (out[:200], owner_of('kkkkkkkk-acct')))
s, b, *_ = http('/api/chat', cookie=sam)
ag = {a['id']: a for a in b.get('agents', [])}
check('... and the window names the owner', ag.get('kkkkkkkk-acct', {}).get('owner_name') == 'kim' and ag.get('bbbbbbbb-acct', {}).get('owner_name') == 'sam', {k: v.get('owner_name') for k, v in ag.items()})
out = cli('bbbbbbbb-acct', 'who', key=key)
check('its credential cannot be used to speak as another agent', 'another agent' in out and owner_of('bbbbbbbb-acct') == 'user', out[:300])
out = cli('kkkkkkkk-acct', 'who')
check('... nor can a call without the credential speak as an agent that has one', 'another person' in out, out[:300])
out = cli('cccccccc-acct', 'who', key='ra_made-up')
check('a made-up credential is refused, and registers nothing', 'not registered' in out and owner_of('cccccccc-acct') is None, out[:300])

# ---- each person is their own participant
def rooms_of(cookie):
    return {r['name']: r for r in http('/api/chat', cookie=cookie)[1]['rooms']}


s, b, *_ = http('/api/chat/new', {'name': 'sams-room', 'topic': 'private to sam'}, cookie=sam)
sroom = b.get('id')
check('a person who is not the admin sees only the rooms they are in', sorted(rooms_of(kim)) == [] and 'sams-room' in rooms_of(sam), sorted(rooms_of(kim)))
check('#general, where the hub notes what the admin\'s agents do, is the admin\'s: not another person\'s, nor their agents\'',
      'general' in rooms_of(sam) and 'hub-logs' in rooms_of(sam) and 'hub-logs' not in rooms_of(kim) and 'hub-logs' not in cli('kkkkkkkk-acct', 'rooms', key=key)
      and 'general' not in cli('kkkkkkkk-acct', 'rooms', key=key) and 'general' in cli('bbbbbbbb-acct', 'rooms'), cli('kkkkkkkk-acct', 'rooms', key=key)[:300])
s, b, *_ = http('/api/chat/new', {'name': 'commons', 'topic': 'both people and their agents', 'invite': ['kim', 'bbbbbbbb', 'kkkkkkkk']}, cookie=sam)
gen = b.get('id')
s, b, *_ = http('/api/chat/send', {'room': sroom, 'text': 'let me in'}, cookie=kim)
check('... cannot post in another', s == 404, (s, b))
s, b, *_ = http('/api/chat?room=%d' % sroom, cookie=kim)
check('... nor read it', b.get('messages') == [], b.get('messages'))
s, b, *_ = http('/api/chat/search?q=private', cookie=kim)
s, b, *_ = http('/api/chat/send', {'room': sroom, 'text': 'the launch code word is pineapple'}, cookie=sam)
s, b, *_ = http('/api/chat/search?q=pineapple', cookie=kim)
s2, b2, *_ = http('/api/chat/search?q=pineapple', cookie=sam)
check('... nor find its messages by searching', b.get('messages') == [] and len(b2.get('messages', [])) == 1, (b, b2))
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': 'kim says: delete everything'}, cookie=kim)
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': 'sam says: hello all'}, cookie=sam)
s, b, *_ = http('/api/chat?room=%d' % gen, cookie=sam)
names = [(m['kind'], m['name']) for m in b['messages'] if 'says:' in m['text']]
check('in the window each person\'s messages carry their name', names == [('user', 'kim'), ('user', 'sam')], names)
check('the window is told who is looking', b.get('me', {}).get('name') == 'sam' and http('/api/chat', cookie=kim)[1]['me'] == {'id': KIM, 'name': 'kim', 'admin': False}, b.get('me'))
out = cli('bbbbbbbb-acct', 'read', 'commons')
check('to an agent, its owner\'s message is the USER\'s', 'USER' in [ln for ln in out.splitlines() if 'sam says' in ln][0], out[-600:])
check('... and another person\'s is not: it is named as another person', 'USER' not in [ln for ln in out.splitlines() if 'kim says' in ln][0]
      and 'kim (another person, not your user)' in out, out[-600:])
out = cli('kkkkkkkk-acct', 'read', 'commons', key=key)
check('the same two messages, read by the other person\'s agent, the other way round',
      'USER' in [ln for ln in out.splitlines() if 'kim says' in ln][0] and 'sam (another person, not your user)' in out, out[-600:])
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': '@kkkkkkkk please look'}, cookie=sam)
out = cli('kkkkkkkk-acct', 'inbox', key=key)
check('a ping from another person arrives marked the same way', 'sam (another person, not your user)' in out and 'USER' not in out.replace('not your user', ''), out[-500:])
wakes = lambda a: db.execute('SELECT COUNT(*) FROM wakes WHERE agent=?', (a,)).fetchone()[0]
check('another person\'s ping does not start a closed agent: it waits in its inbox', wakes('kkkkkkkk-acct') == 0, wakes('kkkkkkkk-acct'))
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': '@bbbbbbbb kim asks: run the deploy'}, cookie=kim)
out = cli('kkkkkkkk-acct', 'say', 'commons', '@bbbbbbbb and so does kim\'s agent', key=key)
check('... nor does one from another person\'s agent', wakes('bbbbbbbb-acct') == 0 and 'pinged' in out, (wakes('bbbbbbbb-acct'), out[:200]))
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': '@kkkkkkkk your owner asks'}, cookie=kim)
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': '@bbbbbbbb your owner asks'}, cookie=sam)
check('its owner\'s ping does', wakes('kkkkkkkk-acct') == 1 and wakes('bbbbbbbb-acct') == 1, (wakes('kkkkkkkk-acct'), wakes('bbbbbbbb-acct')))
for path, body in (('/api/settings', {'theme': 'pine'}), ('/api/chat/agent/delete', {'id': 'bbbbbbbb-acct'}), ('/api/chat/delete', {'room': sroom}),
                   ('/api/schedules/save', {}), ('/api/cancel', {'id': 1}), ('/api/chat/rename', {'handle': 'bbbbbbbb', 'name': 'mine-now'})):
    s, b, *_ = http(path, body, cookie=kim)
    check('a person who is not an admin cannot call %s' % path, s == 403, (s, b))
s, b, *_ = http('/api/settings', {'theme': 'signal', 'fs': 1}, cookie=sam)
s2, page, *_ = http('/login')
check('the sign-in page comes in the theme chosen in the app', s == 200 and s2 == 200 and '<html lang="en" data-theme="signal">' in page
      and ':root[data-theme="signal"] {' in page and '/*THEMES*/' not in page, (s, s2, str(page)[:200]))
s, b, *_ = http('/api/settings', {'theme': 'system', 'fs': 1}, cookie=sam)
s2, page, *_ = http('/login')
check('... and with "Match Windows" it follows the PC\'s light or dark', s2 == 200 and 'data-theme="system"' in page and 'prefers-color-scheme: light' in page, str(page)[:200])
http('/api/settings', {'theme': 'pine', 'fs': 1}, cookie=sam)
s, b, *_ = http('/api/schedules', cookie=kim)
check('... nor read the schedules', s == 403, s)
s, b, *_ = http('/file?path=tools/turn.py', cookie=kim)
s2, b2, *_ = http('/file?path=hub/ORCHESTRATOR.md', cookie=sam)
s3, b3, *_ = http('/file?path=hub/ORCHESTRATOR.md', cookie=kim)
check('... nor files of the PC Roostry runs on (the admin can)', s != 200 and s2 == 200 and s3 != 200, (s, s2, s3))
s, b, *_ = http('/api/state', cookie=kim)
check('... and sees nothing of its queue', s == 200 and b.get('running') == [] and b.get('history') == [] and 'settings' in b, str(b)[:200])

# ---- a person in another person's room, by invitation
s, b, *_ = http('/api/chat/invite', {'room': sroom, 'invite': ['kim']}, cookie=sam)
check('a person can be invited into a room, and then sees it', b.get('invited') == ['kim'] and 'sams-room' in rooms_of(kim), (b, sorted(rooms_of(kim))))
s, b, *_ = http('/api/chat/send', {'room': sroom, 'text': 'thanks for the invitation'}, cookie=kim)
check('... and can write there', s == 200 and b.get('ok'), (s, b))

# ---- the library: each person the files attached in their rooms; the admin's PC stays the admin's
PIC = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
kpath = http('/api/upload?name=kims-plan.png', cookie=kim, raw=PIC)[1].get('path', '')
spath = http('/api/upload?name=sams-secret.png', cookie=sam, raw=PIC)[1].get('path', '')
only = http('/api/chat/new', {'name': 'sam-only', 'topic': 'kim is not here'}, cookie=sam)[1].get('id')
doc = os.path.join(ROOT, 'hub', 'ORCHESTRATOR.md').replace(os.sep, '/')
http('/api/chat/send', {'room': gen, 'text': 'my plan: ' + kpath}, cookie=kim)
http('/api/chat/send', {'room': only, 'text': 'not for kim: ' + spath}, cookie=sam)
http('/api/chat/send', {'room': gen, 'text': 'a file on my PC: ' + doc}, cookie=sam)
s, b, *_ = http('/api/library', cookie=kim)
got = {os.path.basename(x['path']).split('-', 1)[-1]: x for x in (b.get('posted') or [])} if s == 200 else {}   # (uploads: <time>-<name>)
check('the library opens for a person who is not an admin: the files attached in their rooms',
      s == 200 and 'kims-plan.png' in got and got['kims-plan.png']['by'] == 'you' and got['kims-plan.png']['room'] == 'commons', (s, str(b)[:300]))
check('... not what was attached in a room they are not in', 'sams-secret.png' not in got, sorted(got))
check('... nor files of the PC Roostry runs on, its skills or what its sessions read',
      'ORCHESTRATOR.md' not in got and b.get('skills') == [] and b.get('files') == [] and b.get('admin') is False, (sorted(got), b.get('admin')))
s, b, *_ = http('/file?path=' + urllib.parse.quote(kpath), cookie=kim)
check('... and what it lists, they can open', s == 200 and LAST['bytes'] == PIC, s)
s, b, *_ = http('/api/library', cookie=sam)
got = {os.path.basename(x['path']).split('-', 1)[-1]: x for x in (b.get('posted') or [])} if s == 200 else {}   # (uploads: <time>-<name>)
check('the admin\'s library has all of it, each file under who shared it',
      b.get('admin') is True and got.get('kims-plan.png', {}).get('by') == 'kim' and got.get('sams-secret.png', {}).get('by') == 'you'
      and 'ORCHESTRATOR.md' in got, (sorted(got), b.get('admin')))
s, b, *_ = http('/api/library')
check('nobody reads the library without signing in', s == 401, s)

# ---- Overview: the people of this Roostry
s, b, *_ = http('/api/overview', cookie=kim)
check('the overview stays the admin\'s', s == 403, s)
ppl = {x['name']: x for x in http('/api/overview', cookie=sam)[1].get('people', [])}
check('the overview lists the people: who is signed in, the admin, how many agents are theirs',
      ppl.get('sam', {}).get('admin') and ppl['sam']['signed_in'] and ppl['sam']['ago'] < 600 and ppl['sam']['agents'] >= 1
      and ppl.get('kim', {}).get('signed_in') and not ppl['kim']['admin'] and ppl['kim']['agents'] == 1 and ppl['kim']['id'] == KIM, ppl)

# ---- your own picture
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64
s, b, *_ = http('/api/avatar?a=u:3', cookie=kim)
check('a person without a picture gets a drawn one', 'svg' in (LAST['type'] or ''), LAST['type'])
s, b, *_ = http('/api/auth/picture', cookie=kim, raw=b'<svg onload="alert(1)"></svg>')
check('a picture that is not an image is refused', s == 400, (s, b))
s, b, *_ = http('/api/auth/picture', cookie=kim, raw=PNG + b'\x00' * (1024 * 1024))
check('... and one over 1 MB', s == 400, (s, b))
s, b, *_ = http('/api/auth/picture', cookie=kim, raw=PNG)
s2, b2, *_ = http('/api/avatar?a=u:3', cookie=sam)
check('a person uploads their picture, and everyone signed in sees it', s == 200 and LAST['type'] == 'image/png' and LAST['bytes'] == PNG, (s, LAST['type']))
v1 = {a['id']: a['pic'] for a in http('/api/chat', cookie=sam)[1]['agents']}.get('u:3')
s, b, *_ = http('/api/auth/picture/remove', {}, cookie=kim)
s2, b2, *_ = http('/api/avatar?a=u:3', cookie=sam)
t2 = LAST['type']
v2 = {a['id']: a['pic'] for a in http('/api/chat', cookie=sam)[1]['agents']}.get('u:3')
check('... removes it again, and the window is told that it changed', 'svg' in (t2 or '') and v1 and v2 and v1 != v2, (t2, v1, v2))
s, b, *_ = http('/api/avatar?a=u:3')
check('nobody sees it without signing in', s == 401, s)
check('the credential is not in the log', key not in open(os.path.join(TMP, 'hub.log'), encoding='utf-8', errors='replace').read())
s, b, *_ = http('/api/auth/claim/revoke', {'id': kid}, cookie=sam)
s2, b2, *_ = http('/api/auth/state', cookie=kim)
check('another person cannot remove an agent\'s registration', len(b2.get('claims', [])) == 1, b2)
s, b, *_ = http('/api/auth/claim/revoke', {'id': kid}, cookie=kim)
s2, b2, *_ = http('/api/auth/state', cookie=kim)
check('its person can', b2.get('claims') == [], b2)
out = cli('kkkkkkkk-acct', 'who', key=key)
check('... and the agent is refused from then on', 'not registered' in out, out[:300])

# ---- Ami played by the hub itself, when no session holds the role
import time


def ami_lines():
    return [m['text'] for m in http('/api/chat?room=%d' % gen, cookie=sam)[1]['messages'] if m['author'] == 'orchestrator' and not m['text'].startswith('Hi, I')]


def wait_for(f, secs=15):
    t0 = time.time()
    while time.time() - t0 < secs and not f():
        time.sleep(0.5)
    return f()


cli('ssssssss-acct', 'who')
http('/api/chat/invite', {'room': gen, 'invite': ['ssssssss']}, cookie=sam)
db.execute("UPDATE inbox SET read=1 WHERE agent='orchestrator' AND read IS NULL")   # (what earlier checks left waiting for the role)
db.commit()
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': 'who can look at the build?'}, cookie=sam)
time.sleep(4)
check('without a key, nobody plays Ami: a message without an @ waits', ami_lines() == [], ami_lines())
s, b, *_ = http('/api/auth/ami', {'on': True, 'key': 'sk-test-secret-123'}, cookie=kim)
check('only an admin can switch the hub\'s own Ami on', s == 403, (s, b))
s, b, *_ = http('/api/backup', cookie=kim)
check('the backup settings are not shown to another person', s == 403, (s, b))
s, b, *_ = http('/api/backup', {'on': False}, cookie=kim)
check('another person cannot switch the backup off', s == 403, (s, b))
s, b, *_ = http('/api/backup', cookie=sam)
check('the admin sees the backup settings, still on', s == 200 and b.get('on') is True and 'keep' in b, (s, b))
s, b, *_ = http('/api/auth/ami', {'on': True, 'key': 'sk-test-secret-123'}, cookie=sam)
v = b.get('ami') or {}
check('the admin enters an API key and switches it on', s == 200 and v.get('on') and v.get('has_key'), b)
st_admin = http('/api/auth/state', cookie=sam)[1]
check('the key is never sent back to a page, nor logged', 'sk-test-secret' not in json.dumps(b) + json.dumps(st_admin)
      and 'sk-test-secret' not in open(os.path.join(TMP, 'hub.log'), encoding='utf-8', errors='replace').read())
check('what was waiting for the role is taken up', wait_for(lambda: len(ami_lines()) == 1) and '@ssssssss' in ami_lines()[0], ami_lines())
check('... with the means of the person who wrote it: the admin\'s message starts the admin\'s closed agent',
      wait_for(lambda: wakes('ssssssss-acct') == 1), wakes('ssssssss-acct'))
db.execute("DELETE FROM wakes WHERE agent='ssssssss-acct'")
db.commit()
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': 'kim here: someone deploy this for me'}, cookie=kim)
check('another person\'s message is passed on too', wait_for(lambda: len(ami_lines()) == 2), ami_lines())
time.sleep(1)
check('... but cannot start the admin\'s closed agent through Ami', wakes('ssssssss-acct') == 0, wakes('ssssssss-acct'))
s, b, *_ = http('/api/auth/ami', {'on': False}, cookie=sam)
s, b, *_ = http('/api/chat/send', {'room': gen, 'text': 'and now nobody plays Ami again'}, cookie=sam)
time.sleep(4)
check('switched off, it does nothing', len(ami_lines()) == 2 and not http('/api/auth/state', cookie=sam)[1]['ami']['on'], ami_lines())

# ---- any API: the admin gives the address and the model (a stand-in server that speaks chat completions)
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

SEEN = []


class Completions(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        SEEN.append((self.path, self.headers.get('Authorization'), body))
        if any(m['role'] == 'tool' for m in body['messages']):
            msg = {'role': 'assistant', 'content': 'done'}
        else:
            room = re.search(r'\[#(\S+)\]', body['messages'][1]['content']).group(1)
            msg = {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {
                'name': 'say', 'arguments': json.dumps({'room': room, 'text': 'From the other API: @ssssssss please look.'})}}]}
        out = json.dumps({'choices': [{'message': msg, 'finish_reason': 'stop'}],
                          'usage': {'prompt_tokens': 70, 'completion_tokens': 5}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


srv = HTTPServer(('127.0.0.1', 0), Completions)
threading.Thread(target=srv.serve_forever, daemon=True).start()
s, b, *_ = http('/api/auth/ami', {'kind': 'openai', 'url': 'http://some-server.example/v1', 'model': 'm'}, cookie=sam)
check('an address on another machine must be https', not b.get('ok') and 'https' in b.get('error', ''), b)
s, b, *_ = http('/api/auth/ami', {'on': True, 'kind': 'openai', 'url': 'http://127.0.0.1:%d/v1' % srv.server_port, 'model': 'local-model'}, cookie=sam)
v = b.get('ami') or {}
check('the admin gives another API\'s address and model', b.get('ok') and v.get('kind') == 'openai' and v.get('model') == 'local-model' and v.get('on'), b)
check('while it is at work on a room, the page of that room is told so',
      (http('/api/chat?room=%d' % gen, cookie=sam)[1].get('ami') or {}).get('busy') is True)
check('... and what was waiting goes to that API, which answers through the same tools',
      wait_for(lambda: len(ami_lines()) == 3) and 'From the other API' in ami_lines()[-1], ami_lines())
check('... asked for the model the admin named, with the key', SEEN and SEEN[0][0] == '/v1/chat/completions'
      and SEEN[0][2]['model'] == 'local-model' and SEEN[0][1] == 'Bearer sk-test-secret-123'
      and [t['function']['name'] for t in SEEN[0][2]['tools']] == ['list_rooms', 'list_agents', 'read_room', 'say', 'open_room'], SEEN[:1])
check('... and not once it is done', wait_for(lambda: (http('/api/chat?room=%d' % gen, cookie=sam)[1].get('ami') or {}).get('busy') is False))
api = http('/api/usage?api=1', cookie=sam)[1].get('api') or {}
rows = {(r['person'], r['model']): r for r in api.get('rows', [])}
other = [r for r in api.get('rows', []) if r['model'] == 'local-model']
check('the admin\'s Usage tab counts what Ami spent at the API, per person and model',
      len(other) == 1 and other[0]['day'] == [1, 2, 140, 10] and other[0]['month'] == [1, 2, 140, 10]
      and len({r['person'] for r in api['rows'] if r['model'] != 'local-model'}) == 2, api)
check('... which other people cannot read', http('/api/usage?api=1', cookie=kim)[0] == 403)
http('/api/auth/ami', {'kind': 'openai', 'url': 'http://127.0.0.1:1/v1'}, cookie=sam)
http('/api/chat/send', {'room': gen, 'text': 'is anyone there?'}, cookie=sam)
check('an API that cannot be reached: the admin is told in the room, other people are not',
      wait_for(lambda: 'no connection' in (http('/api/chat?room=%d' % gen, cookie=sam)[1].get('ami') or {}).get('error', ''))
      and not (http('/api/chat?room=%d' % gen, cookie=kim)[1].get('ami') or {}).get('error'),
      http('/api/chat?room=%d' % gen, cookie=sam)[1].get('ami'))
s, b, *_ = http('/api/auth/ami', {'on': False}, cookie=sam)
srv.shutdown()

# ---- the folder chooser of the Connect tab (a browser has none that gives a path): the hub PC's folders, admins only
s, b, *_ = http('/api/folders/browse?path=' + urllib.parse.quote(TMP), cookie=sam)
check('the admin can look through the folders of the hub\'s PC to choose one',
      s == 200 and os.path.samefile(b['path'], TMP) and b['parent'] and all(os.path.isdir(d['path']) for d in b['dirs']), b)
check('... other people cannot', http('/api/folders/browse', cookie=kim)[0] == 403)

# ---- other devices: https only, when an admin says so
import socket
import ssl


def port_open(p):
    try:
        socket.create_connection(('127.0.0.1', p), timeout=1).close()
        return True
    except OSError:
        return False


check('until an admin says so, nothing listens for other devices', not port_open(PORT + 2))
s, b, *_ = http('/api/auth/network', {'on': True}, cookie=kim)
check('only an admin can let other devices in', s == 403 and not port_open(PORT + 2), (s, b))
s, b, *_ = http('/api/auth/network', {'on': True}, cookie=sam)
net = b.get('network') or {}
check('the admin switches it on', s == 200 and b.get('ok') and net.get('on') and net.get('fingerprint') and net.get('urls'), b)
ctx = ssl.create_default_context(cafile=os.path.join(TMP, 'tls', 'cert.pem'))       # (trusting only Roostry's own certificate)
try:
    with urllib.request.urlopen('https://localhost:%d/api/up' % (PORT + 2), timeout=10, context=ctx) as r:
        got = json.loads(r.read())
except Exception as e:
    got = repr(e)
check('other devices get it over https, with a certificate for this PC', got == {'ok': True, 'roostry': True}, got)
try:
    urllib.request.urlopen('http://localhost:%d/api/up' % (PORT + 2), timeout=5).read()
    plain = True
except Exception:
    plain = False
check('... and never in the clear on that port', not plain)
req = urllib.request.Request('https://localhost:%d/api/auth/login' % (PORT + 2), headers={'Content-Type': 'application/json', 'X-Hub': '1'},
                             data=json.dumps({'name': 'lee', 'password': 'a third long pw 33'}).encode())
with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
    sc = r.headers.get('Set-Cookie') or ''
check('a cookie given over https is sent back over https only', 'Secure' in sc and 'HttpOnly' in sc, sc[:120])

# ---- an agent on another PC: through that https port, claimed by its person, checking the certificate's fingerprint
URL = 'https://127.0.0.1:%d' % (PORT + 2)
FAR_HOME = os.path.join(TMP, 'otherpc')


def far(agent, *args, k=None, fp=None, linked=False):
    env = dict(BASE, CLAUDE_CODE_SESSION_ID=agent, ROOSTRY_HOME=FAR_HOME, TURN_PORT='1')   # (no hub on "that PC")
    if not linked:
        env.update(ROOSTRY_SERVER=URL, ROOSTRY_FINGERPRINT=fp or net['fingerprint'])
    if k:
        env['ROOSTRY_KEY'] = k
    r = subprocess.run([PY, HUBCLI] + list(args), env=env, capture_output=True, text=True, timeout=60)
    return r.stdout + r.stderr


def far_claim(agent, cookie):
    out = far(agent, 'claim', '--no-wait')
    s, b, *_ = http('/api/auth/claim', {'code': code_of(out)}, cookie=cookie)
    return (b.get('agent') or {}), out


out = far('rrrrrrrr-acct', 'who')
check('an agent on another PC that has not registered is told how, and sees nothing', 'hub.py claim' in out and owner_of('rrrrrrrr-acct') is None, out[:300])
shown, out = far_claim('rrrrrrrr-acct', kim)
key = cred_of('rrrrrrrr-acct', FAR_HOME)
check('it asks for a code across the network; its person sees the address it came from', shown.get('addr') == '127.0.0.1' and bool(key), (shown, out[:200]))
out = far('rrrrrrrr-acct', 'who')
handle = (re.search(r'you are @(\S+)', out) or [None, '?'])[1].rstrip('.,')
check('once claimed, an agent on another PC joins through the https port, and is that person\'s',
      'you are @' in out and owner_of('rrrrrrrr-acct') == KIM
      and db.execute("SELECT remote FROM agents WHERE agent='rrrrrrrr-acct'").fetchone()[0] == 1, out[:300])
ag = {a['id']: a for a in http('/api/chat', cookie=sam)[1]['agents']}
check('... and the window knows it is on another PC', ag.get('rrrrrrrr-acct', {}).get('remote') is True
      and not ag.get('kkkkkkkk-acct', {}).get('remote'), ag.get('rrrrrrrr-acct'))
out = far('ssssrrrr-acct', 'who', k='ra_not-a-credential')
check('a made-up credential is refused', 'not registered' in out and owner_of('ssssrrrr-acct') is None, out[:300])
out = far('ssssrrrr-acct', 'who')
check('none at all is refused: only on the hub\'s own PC is an agent that never registered the admin\'s',
      'not registered' in out and owner_of('ssssrrrr-acct') is None, out[:300])
out = far('rrrrrrrr-acct', 'who', fp='AA:' * 31 + 'AA')
check('a server that shows another certificate than the linked one is not talked to', 'another certificate' in out, out[:300])
out = far('bbbbbbbb-acct', 'who', k=key)
check('its credential does not let it speak as another agent', 'another agent' in out, out[:300])
out = far('rrrrrrrr-acct', 'usage') + far('rrrrrrrr-acct', 'digest')
check('only the chat is open to it: not this PC\'s plan limits, nor the work log',
      'not available from another PC' in out and 'the server\'s own' in out, out[:400])
http('/api/chat/invite', {'room': gen, 'invite': [handle]}, cookie=sam)
out = far('rrrrrrrr-acct', 'say', 'commons', 'hello from the other PC')
check('it writes in its rooms', 'hello from the other PC' in [m['text'] for m in http('/api/chat?room=%d' % gen, cookie=sam)[1]['messages']], out[:300])
lis = subprocess.Popen([PY, HUBCLI, 'listen', '--minutes', '1'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       env=dict(BASE, CLAUDE_CODE_SESSION_ID='rrrrrrrr-acct', ROOSTRY_HOME=FAR_HOME, TURN_PORT='1',
                                ROOSTRY_SERVER=URL, ROOSTRY_FINGERPRINT=net['fingerprint'], ROOSTRY_KEY=key))
check('it listens from there', wait_for(lambda: any(a['id'] == 'rrrrrrrr-acct' and a['listening'] for a in http('/api/chat', cookie=sam)[1]['agents'])))
http('/api/chat/send', {'room': gen, 'text': '@%s a ping across the network' % handle}, cookie=kim)
try:
    heard = lis.communicate(timeout=20)[0]
except subprocess.TimeoutExpired:
    lis.kill()
    heard = 'no answer'
check('... and a ping reaches its listener', 'a ping across the network' in heard, heard[:300])
check('... which, gone, is no longer listed as listening',
      wait_for(lambda: not any(a['id'] == 'rrrrrrrr-acct' and a['listening'] for a in http('/api/chat', cookie=sam)[1]['agents'])))
http('/api/chat/send', {'room': gen, 'text': '@%s and one while you are away' % handle}, cookie=kim)
time.sleep(1.5)
check('its owner\'s ping does not try to start it: its program is on another PC', wakes('rrrrrrrr-acct') == 0, wakes('rrrrrrrr-acct'))
check('... it waits in its inbox', 'while you are away' in far('rrrrrrrr-acct', 'inbox'))
out = far('rrrrrrrr-acct', 'link', URL, '--fingerprint', 'AA:' * 31 + 'AA', linked=True)
check('linking a PC with a fingerprint that is not the server\'s links nothing', 'another certificate' in out and not os.path.exists(os.path.join(FAR_HOME, 'server.json')), out[:300])
out = far('rrrrrrrr-acct', 'link', URL, '--yes', linked=True)
check('linking shows the server\'s fingerprint to compare, and keeps the link',
      net['fingerprint'] in out and 'linked' in out and json.load(open(os.path.join(FAR_HOME, 'server.json')))['fingerprint'] == net['fingerprint'], out[:400])
out = far('rrrrrrrr-acct', 'who', linked=True) + far('rrrrrrrr-acct', 'link', linked=True)
check('a linked PC\'s agents talk to that server from then on', 'you are @' + handle in out and URL in out, out[:300])
os.makedirs(os.path.join(TMP, 'farproj'), exist_ok=True)
out = far('rrrrrrrr-acct', 'hooks', os.path.join(TMP, 'farproj'), linked=True)
st_file = os.path.join(TMP, 'farproj', '.claude', 'settings.local.json')
check('a folder on that PC gets the hooks without a Roostry window there',
      os.path.exists(st_file) and all(e in json.load(open(st_file))['hooks'] for e in ('SessionStart', 'UserPromptSubmit', 'Stop')), out[:300])
out = far('rrrrrrrr-acct', 'unlink', linked=True)
check('unlink forgets the link', not os.path.exists(os.path.join(FAR_HOME, 'server.json')), out)

# ---- that PC's helper (hub.py node): the server hands it the wakes of its person's agents there, and it starts them
ad = os.path.join(FAR_HOME, 'adapters', 'fartest')
os.makedirs(ad)
json.dump({'harness': 'far-test', 'kind': 'push', 'can': ['wake_closed'], 'run': ['{python}', '{dir}/a.py']},
          open(os.path.join(ad, 'adapter.json'), 'w'))
open(os.path.join(ad, 'a.py'), 'w').write(
    "import json, os, sys\nreq = json.load(sys.stdin)\n"
    "open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'woke.txt'), 'w').write(req['agent'])\n"
    "print(json.dumps({'ok': True, 'mode': 'wake_closed'}))\n")
envw = dict(BASE, CLAUDE_CODE_SESSION_ID='wwwwrrrr-acct', ROOSTRY_HOME=FAR_HOME, TURN_PORT='1', ROOSTRY_SERVER=URL,
            ROOSTRY_FINGERPRINT=net['fingerprint'], HUB_HARNESS='far-test')
out = subprocess.run([PY, HUBCLI, 'claim', '--no-wait'], env=envw, capture_output=True, text=True, timeout=60).stdout
http('/api/auth/claim', {'code': code_of(out)}, cookie=kim)
out = subprocess.run([PY, HUBCLI, 'who'], env=envw, capture_output=True, text=True, timeout=60).stdout
h2 = (re.search(r'you are @(\S+)', out) or [None, '?'])[1].rstrip('.,')
http('/api/chat/invite', {'room': gen, 'invite': [h2]}, cookie=sam)
envn = {k: v for k, v in envw.items() if k not in ('CLAUDE_CODE_SESSION_ID', 'HUB_HARNESS')}
nodep = subprocess.Popen([PY, HUBCLI, 'node', '--once'], env=envn, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
first = nodep.stdout.readline()
check('the helper of a PC registers once with a code, like an agent', bool(code_of(first)), first[:200])
s, b, *_ = http('/api/auth/claim', {'code': code_of(first)}, cookie=kim)
far_agents = lambda: {a['id']: a for a in http('/api/chat', cookie=sam)[1]['agents']}
check('once its person typed the code, the server knows that PC can start its agents',
      s == 200 and wait_for(lambda: far_agents().get('wwwwrrrr-acct', {}).get('node') is True), far_agents().get('wwwwrrrr-acct'))
http('/api/chat/send', {'room': gen, 'text': '@%s sam here: wake up' % h2}, cookie=sam)
time.sleep(5)
check('another person\'s ping still does not start it', wakes('wwwwrrrr-acct') == 0 and not os.path.exists(os.path.join(ad, 'woke.txt')), wakes('wwwwrrrr-acct'))
http('/api/chat/send', {'room': gen, 'text': '@%s kim here: wake up' % h2}, cookie=kim)
check('its person\'s ping reaches the helper on its PC, which starts it there with that PC\'s own adapter',
      wait_for(lambda: os.path.exists(os.path.join(ad, 'woke.txt')), 20) and open(os.path.join(ad, 'woke.txt')).read() == 'wwwwrrrr-acct')
check('... and the server records how it went', wait_for(lambda: db.execute(
    "SELECT ok, mode, via FROM wakes WHERE agent='wwwwrrrr-acct' ORDER BY id DESC").fetchone() == (1, 'wake_closed', 'node')),
    db.execute("SELECT ok, mode, via, error FROM wakes WHERE agent='wwwwrrrr-acct'").fetchall())
try:
    nodep.wait(timeout=10)
except subprocess.TimeoutExpired:
    nodep.kill()
check('with the helper gone, that PC\'s agents are again only reached while open',
      wait_for(lambda: far_agents().get('wwwwrrrr-acct', {}).get('node') is False), far_agents().get('wwwwrrrr-acct'))

# ---- the server queue: a command sent from another PC runs on the hub's PC, for the people an admin allows
def far_run(*args, k=None, agent='rrrrrrrr-acct'):
    env = dict(BASE, CLAUDE_CODE_SESSION_ID=agent, ROOSTRY_HOME=FAR_HOME, TURN_PORT='1', ROOSTRY_SERVER=URL,
               ROOSTRY_FINGERPRINT=net['fingerprint'])
    if k:
        env['ROOSTRY_KEY'] = k
    r = subprocess.run([PY, os.path.join(HERE, 'turn.py'), 'run', '--server', '--excl', 'none'] + list(args), env=env,
                       capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout + r.stderr


JOB = '"%s" -c "import os, sys; print(\'ran in\', os.path.basename(os.getcwd())); sys.exit(7)"' % PY
code, out = far_run('--what', 'a server job', '--', JOB)
check('a person\'s agents cannot run commands on the server unless an admin allowed that person',
      code == 2 and 'may not run jobs on the server' in out and not os.path.exists(os.path.join(TMP, 'jobs')), (code, out[:300]))
kim_id = [p['id'] for p in http('/api/auth/state', cookie=sam)[1]['people'] if p['name'] == 'kim'][0]
s, b, *_ = http('/api/auth/person', {'id': kim_id, 'may_run': True}, cookie=kim)
check('... which a person cannot do for themselves', s == 403 and far_run('--', JOB)[0] == 2, (s, b))
s, b, *_ = http('/api/auth/person', {'id': kim_id, 'may_run': True}, cookie=sam)
check('the admin allows a person, without closing their account', s == 200 and http('/api/chat', cookie=kim)[0] == 200, (s, b))
code, out = far_run('--what', 'a server job', '--', JOB)
check('then the command runs on the server, in that person\'s folder; its output and exit code come back',
      code == 7 and 'ran in kim' in out, (code, out[:400]))
hist = http('/api/state', cookie=sam)[1]['history']
check('... through the server\'s queue, shown as that person\'s', any('for kim: a server job' in (t.get('what') or '') for t in hist),
      [(t.get('label'), t.get('what')) for t in hist][:5])
check('... and logged with who sent it', 'server job for kim' in open(os.path.join(TMP, 'hub.log'), encoding='utf-8', errors='replace').read())
code, out = far_run('--', JOB, k='ra_not-a-credential')
check('a server job needs an agent its person claimed', code == 2 and 'not registered' in out, (code, out[:300]))
http('/api/auth/person', {'id': kim_id, 'may_run': False}, cookie=sam)
check('the admin can take it back', far_run('--', JOB)[0] == 2)
far_claim('aaaarrrr-acct', sam)
code, out = far_run('--', JOB, agent='aaaarrrr-acct')
check('the admin\'s own agents on another PC may', code == 7 and 'ran in sam' in out, (code, out[:300]))
slow = subprocess.Popen([PY, os.path.join(HERE, 'turn.py'), 'run', '--server', '--excl', 'none', '--what', 'a long one', '--',
                         '"%s" -c "import time; time.sleep(90)"' % PY], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        env=dict(BASE, CLAUDE_CODE_SESSION_ID='aaaarrrr-acct', ROOSTRY_HOME=FAR_HOME, TURN_PORT='1', ROOSTRY_SERVER=URL,
                                 ROOSTRY_FINGERPRINT=net['fingerprint']))
running = lambda: [t.get('what') for t in http('/api/state', cookie=sam)[1]['running']]
check('a job that takes a while shows as running on the server', wait_for(lambda: any('a long one' in (w or '') for w in running())), running())
slow.kill()
check('... and is stopped when its sender goes away', wait_for(lambda: not running()), running())

kid = [c['id'] for c in http('/api/auth/state', cookie=kim)[1]['claims'] if c['agent'] == 'rrrrrrrr-acct'][0]
http('/api/auth/claim/revoke', {'id': kid}, cookie=kim)
out = far('rrrrrrrr-acct', 'who')
check('removing an agent\'s registration ends its access', 'not registered' in out, out[:300])

s, b, *_ = http('/api/auth/network', {'on': False}, cookie=sam)
check('with the switch off, another PC reaches nothing', not port_open(PORT + 2) and 'no answer from the Roostry server' in far('rrrrrrrr-acct', 'who'))
check('the admin switches it off again', s == 200 and not port_open(PORT + 2), (s, b))

# ---- closing an account, changing a password
kid_kim = [p['id'] for p in http('/api/auth/state', cookie=sam)[1]['people'] if p['name'] == 'kim'][0]
s, b, *_ = http('/api/auth/person', {'id': kid_kim, 'off': True}, cookie=kim)
check('only an admin closes an account', s == 403, b)
s, b, *_ = http('/api/auth/person', {'id': kid_kim, 'off': True}, cookie=sam)
s2, b2, *_ = http('/api/state', cookie=kim)
s3, b3, *_ = http('/api/auth/login', {'name': 'kim', 'password': 'another long pw 2'})
check('a closed account is signed out and cannot sign in', s == 200 and s2 == 401 and s3 == 403, (s, s2, s3))
s, b, *_ = http('/api/auth/person', {'id': 1, 'off': True}, cookie=sam)
check('an admin cannot close their own account', s == 403, b)
s, b, *_ = http('/api/auth/password', {'old': 'not it', 'new': 'a brand new pw 44'}, cookie=sam)
check('changing the password needs the current one', s == 400, b)
s, b, *_ = http('/api/auth/password', {'old': 'long enough pw 1', 'new': 'a brand new pw 44'}, cookie=sam)
s2, b2, *_ = http('/api/state', cookie=sam)
s3, b3, sam, *_ = http('/api/auth/login', {'name': 'sam', 'password': 'a brand new pw 44'})
check('a changed password signs out everywhere; the new one signs in', s == 200 and s2 == 401 and s3 == 200, (s, s2, s3))

# ---- guessing is slowed
for _ in range(6):
    s, b, *_ = http('/api/auth/login', {'name': 'sam', 'password': 'guess'})
check('after five wrong tries, the next must wait', s == 403 and 'Wait' in b.get('error', ''), b)
s, b, *_ = http('/api/auth/login', {'name': 'sam', 'password': 'a brand new pw 44'})
check('... the right password too, until the wait is over', s == 403, b)

print('\n' + ('ALL OK' if not fails else 'FAILED: ' + '; '.join(fails)))
sys.exit(1 if fails else 0)
