#!/usr/bin/env python
"""test_accounts.py - Server mode (people, sign-in, invitations, device keys) against a throwaway hub.

    python tools/test_accounts.py
"""
import atexit
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HUBCLI = os.path.join(HERE, 'hub.py')
TMP = tempfile.mkdtemp(prefix='hubacct')
PORT = 47975
BASE = dict(os.environ, TURN_TEST='1', TURN_PORT=str(PORT), TURN_DIR=TMP, HUB_CLAUDE_HOME=os.path.join(TMP, 'claude'))
for k in ('HUB_AGENT', 'HUB_SESSION', 'HUB_HARNESS', 'ROOSTRY_SESSION'):
    BASE.pop(k, None)
os.makedirs(os.path.join(TMP, 'claude'))
json.dump({'wake_notify': False}, open(os.path.join(TMP, 'config.json'), 'w'))
PY = sys.executable
fails = []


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


def http(path, body=None, cookie=None, headers=None):
    """-> (status, json or text, the session cookie the answer set or None, Location)"""
    h = dict({'Content-Type': 'application/json', 'X-Hub': '1'}, **(headers or {}))
    if cookie:
        h['Cookie'] = 'roostry_session=' + cookie
    h = {k: v for k, v in h.items() if v is not None}
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (PORT + 1, path),
                                 data=json.dumps(body).encode() if body is not None else None, headers=h)
    try:
        r = OPENER.open(req, timeout=10)
    except urllib.error.HTTPError as e:
        r = e
    raw, sc = r.read().decode('utf-8', 'replace'), r.headers.get('Set-Cookie') or ''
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

# ---- more people: by invitation only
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
s, b, *_ = http('/api/auth/signup', {'name': 'lee', 'password': 'a third long pw 33', 'invite': code})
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

# ---- device keys
s, b, *_ = http('/api/auth/key', {'label': 'office desktop'}, cookie=kim)
key, kid = b.get('key'), b.get('id')
check('a person makes a device key', s == 200 and str(key).startswith('rk_'), b)
s, b, *_ = http('/api/auth/state', cookie=kim)
check('... listed by its label, without the key', [k['label'] for k in b.get('keys', [])] == ['office desktop'] and key not in json.dumps(b), b)
check('the key is kept only as a hash', key not in [r[0] for r in db.execute('SELECT key FROM device_keys')])


def cli(agent, *args, key=None):
    env = dict(BASE, CLAUDE_CODE_SESSION_ID=agent)
    if key:
        env['ROOSTRY_KEY'] = key
    r = subprocess.run([PY, HUBCLI] + list(args), env=env, capture_output=True, text=True, timeout=60)
    return r.stdout + r.stderr


def owner_of(agent):
    r = db.execute('SELECT owner FROM agents WHERE agent=?', (agent,)).fetchone()
    return r and r[0]


# ---- whose agent is it
out = cli('bbbbbbbb-acct', 'who')
check('an agent on the hub\'s own PC, without a key, is the first person\'s', 'you are @' in out and owner_of('bbbbbbbb-acct') == 'user', (out[:200], owner_of('bbbbbbbb-acct')))
out = cli('kkkkkkkk-acct', 'who', key=key)
check('an agent that comes with a person\'s device key is that person\'s', 'you are @' in out and owner_of('kkkkkkkk-acct') == 'u:2', (out[:200], owner_of('kkkkkkkk-acct')))
s, b, *_ = http('/api/chat', cookie=sam)
ag = {a['id']: a for a in b.get('agents', [])}
check('... and the window names the owner', ag.get('kkkkkkkk-acct', {}).get('owner_name') == 'kim' and ag.get('bbbbbbbb-acct', {}).get('owner_name') == 'sam', {k: v.get('owner_name') for k, v in ag.items()})
out = cli('bbbbbbbb-acct', 'who', key=key)
check('a key cannot take over another person\'s agent', 'another person' in out and owner_of('bbbbbbbb-acct') == 'user', out[:300])
out = cli('kkkkkkkk-acct', 'who')
check('... nor can a call without the key speak as an agent that has one', 'another person' in out, out[:300])
out = cli('cccccccc-acct', 'who', key='rk_made-up-key')
check('a made-up key is refused, and registers nothing', 'not valid' in out and owner_of('cccccccc-acct') is None, out[:300])
check('the key is not in the log', key not in open(os.path.join(TMP, 'hub.log'), encoding='utf-8', errors='replace').read())
s, b, *_ = http('/api/auth/key/revoke', {'id': kid}, cookie=sam)
s2, b2, *_ = http('/api/auth/state', cookie=kim)
check('another person cannot revoke it', len(b2.get('keys', [])) == 1, b2)
s, b, *_ = http('/api/auth/key/revoke', {'id': kid}, cookie=kim)
s2, b2, *_ = http('/api/auth/state', cookie=kim)
check('its owner can', b2.get('keys') == [], b2)
out = cli('kkkkkkkk-acct', 'who', key=key)
check('a revoked key is refused', 'not valid' in out, out[:300])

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
