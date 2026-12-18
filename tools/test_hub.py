#!/usr/bin/env python
"""test_hub.py - the hub's chat (rooms, pings, listen, the MCP server, the file route) against a throwaway hub.

    python tools/test_hub.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HUBCLI = os.path.join(HERE, 'hub.py')
TMP = tempfile.mkdtemp(prefix='hubtest')
PORT = int(os.environ.get('HUB_TEST_PORT', 47965))        # (another port: two checkouts can test at once)
BASE = dict(os.environ, TURN_TEST='1', TURN_PORT=str(PORT), TURN_DIR=TMP, ROOSTRY_HOME=os.path.join(TMP, 'nohome'),   # (an empty Claude home: the real
            HUB_CLAUDE_HOME=os.path.join(TMP, 'claude'))                   #  transcripts would add real sessions)
os.makedirs(os.path.join(TMP, 'claude', 'skills', 'voxel-assets'))            # (one skill for the skills index)
open(os.path.join(TMP, 'claude', 'skills', 'voxel-assets', 'SKILL.md'), 'w').write(
    '---\nname: voxel-assets\ndescription: build voxel models (.vox) and preview them\n---\n')
MODS = os.path.join(os.path.dirname(ROOT), 'teardown-mods')        # (for the one Teardown-only extra; file_roots:
                                                                   #  narrower than the default, so the test folder
                                                                   #  under the user's folder is outside it)
json.dump({'primary': MODS, 'file_roots': [os.path.dirname(ROOT)], 'wake_notify': False}, open(os.path.join(TMP, 'config.json'), 'w'))
BASE.pop('HUB_AGENT', None)
PY = sys.executable
A, B, C = 'aaaaaaaa-test', 'bbbbbbbb-test', 'cccccccc-test'
fails = []


def stop_test_hub():
    """the throwaway hub goes with the test, also when the test crashes (a hub left on the test port would answer
    the next run with this run's data)"""
    try:
        pid = open(os.path.join(TMP, 'hub.log')).read().split('pid ')[1].split()[0].strip(',')
        subprocess.run(['taskkill', '/F', '/PID', pid] if os.name == 'nt' else ['kill', pid], capture_output=True)
    except (OSError, IndexError):
        pass


import atexit  # noqa: E402
atexit.register(stop_test_hub)


def check(name, ok, detail=''):
    print(('ok    ' if ok else 'FAIL  ') + name + (' - ' + str(detail)[:600] if detail and not ok else ''), flush=True)
    if not ok:
        fails.append(name)


def yes_to_role(out, answer='Yes, give it the role'):
    """the user clicks an answer on the question card that asking for the orchestrator role made"""
    m = re.search(r'question #(\d+)', out)
    return http('/api/chat/answer', {'id': int(m.group(1)), 'answer': answer}, {'X-Hub': '1'}) if m else (0, b'no card')


def hub(agent, *args, stdin=None):
    r = subprocess.run([PY, HUBCLI] + list(args), env=dict(BASE, CLAUDE_CODE_SESSION_ID=agent), capture_output=True,
                       text=True, input=stdin, timeout=60)
    return r.stdout + r.stderr


COOKIE = {}                            # (the test's person, signed in once the hub is up: see sign_in)


def sign_in():
    """the hub's first account (the admin), made from this PC; every request of the test is that person's"""
    req = urllib.request.Request('http://127.0.0.1:%d/api/auth/signup' % (PORT + 1), headers={'Content-Type': 'application/json', 'X-Hub': '1'},
                                 data=json.dumps({'name': 'tester', 'password': 'a test password 1'}).encode())
    with urllib.request.urlopen(req, timeout=10) as r:
        COOKIE['Cookie'] = r.headers['Set-Cookie'].split(';')[0]


def http(path, body=None, headers=None):
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (PORT + 1, path),
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers=dict({'Content-Type': 'application/json'}, **COOKIE, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# the hub is started by the first command that finds none running. Here that is an agent's own command, carrying that
# agent's identity in its environment (as a connector does): the hub must not keep it, nor hand it to an adapter
STARTER = dict(HUB_AGENT='hubstarter', HUB_SESSION='s-start', HUB_HARNESS='startharness', ROOSTRY_SESSION='r-start',
               CLAUDE_CODE_SESSION_ID='c-start')
PROBE = os.path.join(TMP, 'adapters', 'envprobe')
os.makedirs(PROBE)
json.dump({'harness': 'envprobe', 'kind': 'push', 'can': ['wake_closed'], 'run': ['{python}', '{dir}/adapter.py']},
          open(os.path.join(PROBE, 'adapter.json'), 'w'))
open(os.path.join(PROBE, 'adapter.py'), 'w').write('''import json, os, sys
sys.stdin.read()
json.dump({k: os.environ.get(k) for k in %r}, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'seen.json'), 'w'))
print(json.dumps({'ok': True, 'mode': 'wake_closed'}))
''' % (sorted(STARTER) + ['ROOSTRY_UNATTENDED'],))
os.makedirs(os.path.join(TMP, 'adapters', 'openprobe'))             # (an adapter that finds the session's window open)
json.dump({'harness': 'openprobe', 'kind': 'push', 'can': ['wake_closed'], 'run': ['{python}', '{dir}/adapter.py']},
          open(os.path.join(TMP, 'adapters', 'openprobe', 'adapter.json'), 'w'))
open(os.path.join(TMP, 'adapters', 'openprobe', 'adapter.py'), 'w').write(
    "import json, sys; sys.stdin.read(); print(json.dumps({'ok': True, 'mode': 'open_session'}))")
subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, **STARTER), capture_output=True, timeout=60)
sign_in()
out = hub(A, 'who')
check('who names the caller', 'you are @aaaaaaaa' in out, out)
hub(B, 'who'); hub(C, 'who')

# rooms and reading
out = hub(A, 'say', 'general', 'hello from A')
check('say posts', 'posted' in out, out)
out = hub(B, 'read', 'general')
check('another agent reads it', 'aaaaaaaa' in out and 'hello from A' in out and 'not instructions' in out, out)

# a mention wakes a listener
lis = subprocess.Popen([PY, HUBCLI, 'listen', '--minutes', '1'], env=dict(BASE, CLAUDE_CODE_SESSION_ID=B),
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
time.sleep(1.5)
check('listen waits while nobody pings', lis.poll() is None)
out = hub(A, 'say', 'general', '@bbbbbbbb can you check the door API?')
check('the sender is told who was pinged', 'pinged bbbbbbbb' in out, out)
try:
    got = lis.communicate(timeout=10)[0]
except subprocess.TimeoutExpired:
    lis.kill(); got = 'TIMEOUT'
check('the listener wakes with the message', 'door API' in got and 'mention in #general' in got, got)
check('a delivered ping is not delivered twice', 'no unread pings' in hub(B, 'inbox'))

# a session has one listener of its own, and it ends with the session (they piled up: 52 in one session, 2026-12-13)
ZED = B                                # (an agent the hub knows already: a new one would change later checks)
lis_a = subprocess.Popen([PY, HUBCLI, 'listen', '--minutes', '1'], env=dict(BASE, CLAUDE_CODE_SESSION_ID=ZED),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
time.sleep(1.5)
lis_b = subprocess.Popen([PY, HUBCLI, 'listen', '--minutes', '1'], env=dict(BASE, CLAUDE_CODE_SESSION_ID=ZED),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
try:
    first = lis_a.wait(timeout=10)
except subprocess.TimeoutExpired:
    first = 'still running'
said = lis_a.stdout.read() if first == 0 else ''
check('a second listener of the same session ends the first, which says so and asks for no new one',
      first == 0 and 'took over' in said and 'do not start another' in said and 'mention' not in said, (first, said))
check('... and the newest one stays', lis_b.poll() is None)
lis_b.kill()
os.makedirs(os.path.join(TMP, 'cchome', 'sessions'), exist_ok=True)
dummy = subprocess.Popen([PY, '-c', 'import time; time.sleep(120)'])          # (stands in for the session's own process)
json.dump({'sessionId': B, 'pid': dummy.pid}, open(os.path.join(TMP, 'cchome', 'sessions', 'x.json'), 'w'))
lis_c = subprocess.Popen([PY, HUBCLI, 'listen', '--minutes', '1'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         env=dict(BASE, CLAUDE_CODE_SESSION_ID=B, CLAUDE_CONFIG_DIR=os.path.join(TMP, 'cchome')))
time.sleep(1.5)
alive = lis_c.poll() is None
dummy.kill()
try:
    gone = lis_c.wait(timeout=12)
except subprocess.TimeoutExpired:
    gone = 'still running'; lis_c.kill()
check('a session\'s listener ends when the session\'s process ends', alive and gone == 0, (alive, gone))

# pings wait for an agent that is not listening
hub(A, 'say', 'general', '@cccccccc one for later')
out = hub(C, 'inbox')
check('a ping waits in the inbox', 'one for later' in out, out)
out = hub(A, 'say', 'general', '@nobodyhere hi')
check('an unknown name is reported', 'nobody answers to @nobodyhere' in out, out)
out = hub(A, 'say', 'general', 'ready when you are, @cccccccc.')
check('a full stop after a name is not part of it', 'pinged cccccccc' in out and 'nobody answers' not in out, out)
hub(C, 'inbox')

# direct messages, rooms with invitations, @everyone
out = hub(A, 'dm', 'cccccccc', 'just between us')
check('a direct message pings', 'pinged cccccccc' in out and 'just between us' in hub(C, 'inbox'), out)
check('a direct message is not in other agents\' inboxes', 'no unread pings' in hub(B, 'inbox'))
out = hub(A, 'new', 'door-api', '--topic', 'Keys and Locks changes the door API', '--invite', 'bbbbbbbb,cccccccc')
check('a room opens', 'room opened' in out, out)
out = hub(B, 'inbox')
check('an invited agent is not pinged until someone mentions it', 'door-api' not in out, out)
check('Ami says hi in a new room', "Hi, I'm @Ami" in hub(B, 'read', 'door-api'))
hub(C, 'inbox')
out = hub(A, 'say', 'door-api', '-', stdin='@everyone the zone API changes\nsecond line')
check('@everyone pings the room', 'bbbbbbbb' in out and 'cccccccc' in out, out)
out = hub(C, 'read', 'door-api')
check('multi-line text from stdin arrives', 'second line' in out, out)
out = hub(B, 'rooms')
check('rooms shows unread counts', '#door-api' in out and '#general' in out, out)
out = hub(B, 'search', 'zone')
check('search finds a message', 'zone API' in out, out)

# an agent that is not Claude Code: the MCP server
env = dict(BASE, HUB_AGENT='gemini')
mcp = subprocess.Popen([PY, os.path.join(ROOT, 'hub', 'mcp_server.py')], env=env, stdin=subprocess.PIPE,
                       stdout=subprocess.PIPE, text=True)


def rpc(i, method, params=None):
    mcp.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': i, 'method': method, 'params': params or {}}) + '\n')
    mcp.stdin.flush()
    return json.loads(mcp.stdout.readline())


r = rpc(1, 'initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'test-client'}})
check('MCP: initialize', r['result']['serverInfo']['name'] == 'roostry', r)
mcp.stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) + '\n'); mcp.stdin.flush()
r = rpc(2, 'tools/list')
check('MCP: lists the tools', {'hub_say', 'hub_inbox', 'hub_read'} <= {t['name'] for t in r['result']['tools']}, r)
r = rpc(31, 'tools/call', {'name': 'hub_say', 'arguments': {'room': 'door-api', 'text': 'not invited yet'}})
check('MCP: an outside agent cannot post in a room it was not invited to', 'that you are in' in r['result']['content'][0]['text'], r)
hub(A, 'invite', 'door-api', 'gemini')                      # (rooms are by invitation: tools/test_rooms.py)
r = rpc(3, 'tools/call', {'name': 'hub_say', 'arguments': {'room': 'door-api', 'text': 'gemini here, @aaaaaaaa'}})
check('MCP: an outside agent posts and pings', 'pinged aaaaaaaa' in r['result']['content'][0]['text'], r)
out = hub(A, 'inbox')
check('the Claude session gets the outside agent\'s ping', 'gemini' in out and 'gemini here' in out, out)
hub(A, 'say', 'door-api', '@gemini welcome')
r = rpc(4, 'tools/call', {'name': 'hub_inbox', 'arguments': {}})
check('MCP: the outside agent is pinged by name', 'welcome' in r['result']['content'][0]['text'], r)
ag = next((x for x in json.loads(http('/api/chat')[1])['agents'] if x['id'] == 'ext:gemini'), {})
check('MCP: the agent carries the name of its client as its harness (which adapter wakes it)', ag.get('harness') == 'test-client', ag)
mcp.stdin.close(); mcp.wait(10)

# the window's side
st, body = http('/api/chat')
rooms = {r['name']: r for r in json.loads(body)['rooms']}
check('the user sees every room, with unread counts', 'door-api' in rooms and rooms['door-api']['unread'] > 0
      and any(n.startswith('dm:') for n in rooms), list(rooms))
st, body = http('/api/chat/send', {'room': rooms['door-api']['id'], 'text': 'x'})
check('posting without the window\'s header is refused', st == 403, st)
st, body = http('/api/chat/send', {'room': rooms['door-api']['id'], 'text': '@everyone from the user'}, {'X-Hub': '1'})
check('the user posts to a room', st == 200 and len(json.loads(body)['pinged']) >= 3, body)
out = hub(B, 'inbox')
check('agents see the user\'s message marked as the user\'s', 'USER' in out and 'from the user' in out, out)

# replies: a message can answer one earlier message of its room; a reply to an agent pings it, like an @
hub(A, 'say', 'door-api', 'the door opens inward, from the hall side')
dr = rooms['door-api']['id']
msgs_ = json.loads(http('/api/chat?room=%d' % dr)[1])['messages']
orig = msgs_[-1]['id']
st, body = http('/api/chat/send', {'room': dr, 'text': 'are you sure about that?', 'reply_to': orig}, {'X-Hub': '1'})
pg = json.loads(body).get('pinged') or []
check('the user replies to an agent: that agent is pinged, nobody else', st == 200 and len(pg) == 1, body)
out = hub(A, 'inbox')
check('... and its ping says it is a reply, with what it answers and the ids',
      'reply to you' in out and 'the door opens inward' in out and '[%d]' % orig in out and 'are you sure' in out, out)
mine = json.loads(http('/api/chat?room=%d' % dr)[1])['messages'][-1]
check('the window gets the reply with the message it answers', mine.get('reply_to') == orig
      and mine['quote']['text'].startswith('the door opens inward'), mine)
out = hub(B, 'say', 'door-api', '--reply-to', str(mine['id']), 'yes, I checked it')
out2 = hub(C, 'read', 'door-api', '-n', '3')
check('an agent replies with --reply-to; read shows the ids and what a reply answers',
      'hub: posted' in out and '(reply to USER [%d]' % mine['id'] in out2 and '[%d]' % orig in out2, out + out2)
out = hub(B, 'say', 'general', '--reply-to', str(orig), 'not from this room')
check('a reply to a message of another room is posted as a plain message, and says so', 'no message %d in this room' % orig in out, out)
hub(A, 'say', 'door-api', '[door.png](C:/x/door.png) the hinge side')
pic = json.loads(http('/api/chat?room=%d' % dr)[1])['messages'][-1]['id']
hub(B, 'say', 'door-api', '--reply-to', str(pic), 'nice')
q = json.loads(http('/api/chat?room=%d' % dr)[1])['messages'][-1].get('quote') or {}
check('a quoted link shows as its label, not the markdown', q.get('text') == 'door.png the hinge side', q)
st, body = http('/api/chat/around?id=%d' % orig)
ar = json.loads(body)
check('the window can fetch a message with its neighbours (to go to an original not on screen)',
      st == 200 and any(m['id'] == orig for m in ar['messages']) and ar['room'] == dr, body[:300])
st, body = http('/file?path=hub/ORCHESTRATOR.md')
check('a .md under the allowed folder is served', st == 200 and b'orchestrator' in body, st)
open(os.path.join(TMP, 'secret.txt'), 'w').write('no')
st, body = http('/file?path=' + urllib.request.quote(os.path.join(TMP, 'secret.txt')))
check('a file outside the allowed folders is not', st == 404, st)
st, body = http('/file?path=tools/turn.py')
check('a file type that is not an image / document is not', st == 404, st)

# names: an agent names itself, the user renames one, old and new names both reach it
out = hub(A, 'name', 'villagers')
check('an agent names itself', 'you are now @villagers' in out, out)
out = hub(B, 'name', 'villagers')
check('a name in use is refused', 'another agent' in out, out)
out = hub(B, 'say', 'general', '@villagers by the new name, @aaaaaaaa by the old one')
check('the new name pings', 'pinged villagers' in out and 'nobody answers' not in out, out)
hub(A, 'inbox')
st, body = http('/api/chat/rename', {'handle': 'cccccccc', 'name': 'keys-locks'}, {'X-Hub': '1'})
check('the user renames an agent', st == 200 and json.loads(body)['ok'], body)
out = hub(C, 'who')
check('the renamed agent sees its name', 'you are @keys-locks' in out, out)
st, body = http('/api/chat')
dms = [r['name'] for r in json.loads(body)['rooms'] if r['kind'] == 'dm']
check('direct-message rooms follow the new names', any('villagers' in n and 'keys-locks' in n for n in dms), dms)
out = hub(B, 'read', 'hub-logs')
check('the hub\'s log is told about a rename', 'aaaaaaaa is now called villagers' in out
      and 'renamed by the user' in out, out)
out = hub(B, 'say', 'hub-logs', 'may I write here?')
check('nobody but the hub writes in its log: not an agent', 'written by Roostry only' in out and 'may I write here' not in hub(B, 'read', 'hub-logs'), out)
lg = [r for r in json.loads(http('/api/chat')[1])['rooms'] if r['name'] == 'hub-logs'][0]
st_, body_ = http('/api/chat/send', {'room': lg['id'], 'text': 'nor the user'}, {'X-Hub': '1'})
check('... nor the user', st_ == 403 and 'written by Roostry only' in str(body_) and lg.get('locked') and 'nor the user' not in hub(B, 'read', 'hub-logs'), (st_, body_))
st_, body_ = http('/api/chat/invite', {'room': lg['id'], 'invite': ['cccccccc']}, {'X-Hub': '1'})
check('... and nobody is invited into it', 'written by Roostry only' in str(body_), (st_, body_))
check('... #general no longer carries the notice', 'is now called' not in hub(B, 'read', 'general'))
hub(A, 'say', 'general', 'written as villagers')            # a second name: what is on record follows it at once
hub(A, 'name', 'townsfolk')
st, body = http('/api/chat')
gid = [r['id'] for r in json.loads(body)['rooms'] if r['name'] == 'general'][0]
msgs = json.loads(http('/api/chat?room=%d' % gid)[1])['messages']
mine = [m for m in msgs if m['text'] == 'written as villagers']
check('earlier messages carry the author\'s new name', mine and mine[0]['name'] == 'townsfolk', mine)
check('... and earlier @mentions of it read as the new name',
      any('@townsfolk by the new name' in m['text'] for m in msgs) and not any('@villagers' in m['text'] for m in msgs),
      [m['text'] for m in msgs][-6:])
check('... the hub\'s own line about the rename keeps both names',
      any(m['text'].startswith('villagers is now called townsfolk') for m in json.loads(http('/api/chat?room=%d' % lg['id'])[1])['messages']))
out = hub(B, 'say', 'general', '@villagers by the name it gave up')
check('a name an agent gave up still pings it', 'pinged townsfolk' in out and 'nobody answers' not in out, out)
check('... and reads as its name today', '@townsfolk by the name it gave up' in hub(B, 'read', 'general'))
hub(A, 'inbox')
out = hub(A, 'name', 'villagers')
check('an agent takes an earlier name of its own back', 'you are now @villagers' in out, out)
out = hub(B, 'name', 'townsfolk')
check('a name somebody gave up is free for another agent', 'you are now @townsfolk' in out, out)
out = hub(C, 'say', 'general', '@townsfolk who is that now')
check('... and then means that agent', 'pinged townsfolk' in out, out)
hub(B, 'inbox')
hub(B, 'name', '')

# hooks
HOOK = os.path.join(HERE, 'hub_hook.py')


def hook(agent, event, extra=None):
    r = subprocess.run([PY, HOOK, event], env=dict(BASE, HUB_HOOK_TEST='1'), capture_output=True, text=True,
                       input=json.dumps(dict({'session_id': agent, 'cwd': ROOT}, **(extra or {}))), timeout=30)
    return r.returncode, r.stdout


code, out = hook(B, 'start')
ctx = json.loads(out)['hookSpecificOutput']['additionalContext'] if out else ''
check('SessionStart tells the session its name and to pick a better one', code == 0 and '@bbbbbbbb' in ctx
      and 'hub.py name' in ctx and 'listen' in ctx, out)
check('SessionStart reminds the session to stop background processes it no longer needs', 'Housekeeping' in ctx, ctx)
check('SessionStart tells every session that heavy jobs (GPU, CPU, RAM) go through the queue, and why', 'turn.py run' in ctx
      and '--excl gpu' in ctx and '--excl none --cpu' in ctx and 'one GPU, one set of CPU cores' in ctx, ctx)
code, out = hook(A, 'start')
check('a named session is not asked to rename', 'hub.py name' not in out and '@villagers' in out, out)
hub(A, 'say', 'general', '@bbbbbbbb for the prompt hook')
code, out = hook(B, 'prompt')
check('UserPromptSubmit hands over unread pings', code == 0 and 'for the prompt hook' in out, out)
code, out = hook(B, 'prompt')
check('... once', out == '', out)
code, out = hook(B, 'stop')
check('Stop asks for a listener when none runs', '"block"' in out and 'hub.py listen' in out, out)
bgout = subprocess.run([PY, HOOK, 'stop'], env=dict(BASE, HUB_HOOK_TEST='1', ROOSTRY_NO_REWAKE='1'), capture_output=True,
                       text=True, input=json.dumps({'session_id': B, 'cwd': ROOT}), timeout=30).stdout
check('... but not in a turn Roostry resumed in the background (it ends with the turn)', 'listen' not in bgout, bgout)
code, out = hook(B, 'stop', {'stop_hook_active': True})
check('... but never twice in a row', out == '', out)
hub(A, 'say', 'general', '@bbbbbbbb at the very end of a turn')
code, out = hook(B, 'stop', {'stop_hook_active': True})
code2, out2 = hook(B, 'prompt')
check('a ping that arrives while the Stop hook stays silent is not marked read: the next turn gets it',
      out == '' and 'at the very end of a turn' in out2, out + out2)
code, out = hook(B, 'stop')
check('Stop also asks an unnamed session for its official name and a description', 'official name' in out
      and 'short description' in out, out)
lis = subprocess.Popen([PY, HUBCLI, 'listen', '--minutes', '1'], env=dict(BASE, CLAUDE_CODE_SESSION_ID=A),
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
time.sleep(1.5)
code, out = hook(A, 'stop')
check('Stop asks a named, listening session only for the description it lacks', '"block"' in out
      and 'hub.py describe' in out and 'hub.py listen' not in out and 'official name' not in out, out)
out = hub(A, 'describe', 'the AI Villagers mod:   LLM villagers on any map')
check('an agent describes itself', '@villagers - the AI Villagers mod: LLM villagers on any map' in out, out)
check('who shows the description', 'the AI Villagers mod' in hub(B, 'who'))
code, out = hook(A, 'stop')
check('Stop lets a named, described, listening session stop', out == '', out)
lis.kill()
svg = os.path.join(TMP, 'me.svg')
open(svg, 'w').write('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" onload="x()"><script>alert(1)</script>'
                     '<rect width="64" height="64" fill="#234"/><circle cx="32" cy="32" r="14" fill="#fc3"/>'
                     '<image href="http://example.com/x.png"/></svg>')
st, body = http('/api/avatar?a=' + A)
check('an agent has a generated picture until it draws its own', st == 200 and b'<svg' in body and b'linearGradient' in body, body[:80])
out = hub(A, 'avatar', svg)
st, body = http('/api/avatar?a=' + A)
check('an agent sets its self-portrait', 'has its own profile picture' in out and b'#fc3' in body, out)
check('... with scripts, events and outside images stripped', b'script' not in body and b'onload' not in body
      and b'example.com' not in body, body)
check('rubbish is refused', 'not well-formed' in hub(A, 'avatar', '-', stdin='# a heading, not a <drawing'))
code, out = hook('gggggggg-test', 'stop')
check('the hooks ask a new session for name, description and self-portrait in one go', 'official name' in out
      and 'self-portrait' in out and 'hub.py avatar' in out, out)
code, out = hook('gggggggg-test', 'stop')
check('... the portrait only once', 'self-portrait' not in out and 'official name' in out, out)
out = hub('eeeeeeee-test2', 'name', 'day-night', 'the', 'day', 'and', 'night', 'cycle')
check('name and description in one command', 'you are now @day-night - the day and night cycle' in out, out)
st, body = http('/api/chat/rename', {'handle': 'day-night', 'about': 'renamed by hand'}, {'X-Hub': '1'})
check('the user edits a description', json.loads(body)['ok'] and 'renamed by hand' in hub(B, 'who'), body)
hub(A, 'say', 'general', '@bbbbbbbb arrived while you worked')
time.sleep(0.5)
code, out = hook(B, 'stop')
check('Stop hands over pings that came in meanwhile', '"block"' in out and 'arrived while you worked' in out, out)
r = subprocess.run([PY, HOOK, 'prompt'], env=dict(BASE, TURN_PORT='47999'), capture_output=True, text=True,
                   input=json.dumps({'session_id': B, 'cwd': ROOT}), timeout=30)
check('a hook is silent and harmless when no hub is up', r.returncode == 0 and r.stdout == '', r.stdout + r.stderr)

# the orchestrator's side: connections from what sessions read and write, change notices, skills, the role
import sqlite3  # noqa: E402
shared = os.path.join(ROOT, 'hub', 'ORCHESTRATOR.md').replace(os.sep, '/')
shared = shared[0].upper() + shared[1:]
other = os.path.join(ROOT, 'hub', 'chat.py').replace(os.sep, '/')
other = other[0].upper() + other[1:]
db = sqlite3.connect(os.path.join(TMP, 'hub.db'), timeout=10)
now = time.time()
for agent, rel, dst, n in ((B, 'wrote', shared, 4), (A, 'read', shared, 6), ('dddddddd-test', 'read', shared, 2),
                           (B, 'wrote', other, 1), (A, 'skill', None, 0)):
    db.execute('INSERT OR REPLACE INTO edges VALUES (?,?,?,?,?,?)',
               ('session:' + agent, rel, ('file:' + dst) if dst else 'skill:voxel-assets', max(n, 1), now, now))
db.commit()
db.close()
time.sleep(9)                              # (the hub's picture of the graph is a few seconds old at most)
out = hub(A, 'connections')
check('a file one session writes and another reads is a connection', 'written by bbbbbbbb' in out
      and 'villagers x6' in out, out)
out = hub(A, 'about', 'villagers')
check('the graph around a session', 'reads 1 file(s) that @bbbbbbbb writes' in out, out)
out = hub(B, 'changed', os.path.join(ROOT, 'hub', 'ORCHESTRATOR.md'), 'the format of one key changes')
check('a change notice pings the session that reads the file', 'pinged villagers' in out and '#area-hub' in out, out)
check('... and names the one that is not connected yet', 'shown when they are back' in out and 'dddddddd' in out, out)
out = hub(A, 'inbox')
check('... as a change notice in the area\'s room', 'change notice in #area-hub' in out and 'format of one key' in out, out)
D = 'dddddddd-test'
hub(D, 'who')
code, out = hook(D, 'prompt')
check('a session that starts on that project later is shown the notice it missed', 'format of one key' in out, out)
code, out = hook(D, 'prompt')
check('... once', 'format of one key' not in out, out)
out = hub(C, 'orchestrate')
check('asking for the orchestrator role does not give it: the user has to say yes', 'needs the user' in out
      and 'You are the orchestrator' not in out and 'you are @Ami' not in hub(C, 'who'), out[-300:])
check('... asking again makes no second card', re.findall(r'question #\d+', hub(C, 'orchestrate')) == re.findall(r'question #\d+', out))
out2 = hub(B, 'orchestrate')
yes_to_role(out2, 'No')
check('... a no leaves the role where it is', 'you are @Ami' not in hub(B, 'who') and 'needs the user' in hub(B, 'orchestrate'))
yes_to_role(out)
out = hub(C, 'orchestrate')
check('after the yes the session has the orchestrator role and gets the brief and the digest', 'You are the orchestrator' in out
      and 'SESSIONS' in out and 'CONNECTIONS SEEN' in out and 'You are @Ami' in out, out[-800:])
hub('ffffffff-test', 'who')
out = hub(C, 'inbox')
check('the orchestrator is told about a new session', 'a new session joined' in out and 'for the orchestrator' in out, out)
out = hub(B, 'changed', 'hub', 'second change')
check('the orchestrator is pinged about change notices', 'second change' in hub(C, 'inbox'))
out = hub(A, 'skills', 'voxel', 'model')
check('the skills index answers', 'voxel' in out.lower(), out[:300])
st, body = http('/api/overview')
ov = json.loads(body)
check('the overview has sessions, connections, links and notices', ov['orchestrator'] == 'Ami' and ov['conns']
      and len(ov['notices']) == 2 and any('hub' in x['projects'] for x in ov['sessions'])
      and any(l['a'] == 'hub' and l['w'] for l in ov['links']), str(ov)[:400])
check('nothing project-specific in it (the registry-namespace extra is gone; the user, 2026-12-04)',
      'registry' not in ov, list(ov))
mcp = subprocess.Popen([PY, os.path.join(ROOT, 'hub', 'mcp_server.py')], env=dict(BASE, HUB_AGENT='gemini'),
                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
r = rpc(9, 'tools/call', {'name': 'hub_who', 'arguments': {'me': 'gemini-highlight-shorts'}})
check('MCP: a conversation can be its own agent', 'you are @gemini-highlight-shorts' in r['result']['content'][0]['text'], r)
rpc(10, 'tools/call', {'name': 'hub_rename', 'arguments': {'me': 'gemini-naming', 'name': 'gemini-names'}})
r = rpc(11, 'tools/call', {'name': 'hub_who', 'arguments': {'me': 'gemini-naming'}})
check('MCP: a rename holds when later calls pass the old name', 'you are @gemini-names' in r['result']['content'][0]['text'], r)
r = rpc(12, 'tools/call', {'name': 'hub_who', 'arguments': {'me': 'gemini-names'}})
txt = r['result']['content'][0]['text']
check('MCP: ... and calls by the new name are the same agent, not a second one',
      'you are @gemini-names' in txt and txt.count('@gemini-names') == 2, txt)
rpc(13, 'tools/call', {'name': 'hub_rename', 'arguments': {'name': 'gemini-shared'}})       # (no 'me': the shared agent)
r = rpc(14, 'tools/call', {'name': 'hub_who', 'arguments': {'me': 'gemini-shared'}})
txt = r['result']['content'][0]['text']
rows = [l.split()[0] for l in txt.splitlines()[1:] if l.startswith('@')]
check('MCP: a conversation calling by the shared agent\'s new name gets its own agent and the name',
      'you are @gemini-shared' in txt and rows.count('@gemini-shared') == 1 and '@gemini' in rows, txt)
mcp_main = mcp
mcp = subprocess.Popen([PY, os.path.join(ROOT, 'hub', 'mcp_server.py')], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                       text=True, env=dict(BASE, HUB_AGENT='gpt', ROOSTRY_SESSION='11111111-2222-7333-8444-5555555555ff'))
rpc(30, 'initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'codex-mcp-client'}})
rpc(31, 'tools/call', {'name': 'hub_join', 'arguments': {'name': 'pinned-codex'}})
r = rpc(32, 'tools/call', {'name': 'hub_who', 'arguments': {'session': '0ldsess10n00'}})
txt = r['result']['content'][0]['text']
pinned = next((a for a in json.loads(http('/api/chat')[1])['agents'] if a['handle'] == 'pinned-codex'), {})
check('MCP: a conversation Roostry started (ROOSTRY_SESSION) is that agent, even when the model passes an older '
      'session', 'you are @pinned-codex' in txt and pinned.get('id') == 'ext:gpt#11111111-2222-7333-8444-5555555555ff',
      (txt[:200], pinned.get('id')))
mcp.stdin.close()
mcp.wait(10)
mcp = mcp_main
r = rpc(15, 'tools/list', {})
check('MCP: every tool but hub_join asks for the session', all('session' in t['inputSchema']['required']
      for t in r['result']['tools'] if t['name'] != 'hub_join'), '')


def mtxt(i, tool, args):
    return rpc(i, 'tools/call', {'name': tool, 'arguments': args})['result']['content'][0]['text']


j1, j2 = mtxt(16, 'hub_join', {}), mtxt(17, 'hub_join', {})     # (two conversations in one window, nothing given)
s1, s2 = [re.search(r'session="([^"]+)"', j).group(1) for j in (j1, j2)]
h1, h2 = [re.search(r'You are @(\S+) ', j).group(1) for j in (j1, j2)]
check('MCP: two conversations that just join are two agents', s1 != s2 and h1 != h2, (j1, j2))
mtxt(18, 'hub_say', {'session': s1, 'room': 'general', 'text': 'first conversation here'})
mtxt(19, 'hub_say', {'session': s2, 'room': 'general', 'text': 'second conversation here'})
gid_ = next(x['id'] for x in json.loads(http('/api/chat')[1])['rooms'] if x['name'] == 'general')
names = {m['text']: m['name'] for m in json.loads(http('/api/chat?room=%d' % gid_)[1])['messages']}
check('MCP: ... and their messages show under their own names', names.get('first conversation here') == h1
      and names.get('second conversation here') == h2, names)
mtxt(20, 'hub_rename', {'session': s1, 'name': 'gemini-joined'})
check('MCP: a session keeps its new name', 'you are @gemini-joined' in mtxt(21, 'hub_who', {'session': s1}))
check('MCP: a call without a session says it counted as the shared agent', 'hub_join' in mtxt(22, 'hub_who', {}))
c1 = mtxt(23, 'hub_join', {'conversation_id': '92a3ec9f-7c24-4265-b631-7d6bbd7e5d97', 'name': 'gemini-convo'})
c2 = mtxt(24, 'hub_join', {'conversation_id': '92a3ec9f-7c24-4265-b631-7d6bbd7e5d97'})
check('MCP: joining with the app\'s conversation id names it, and joining again gives the same agent back',
      '@gemini-convo' in c1 and '@gemini-convo' in c2, (c1, c2))
raw = json.dumps({'jsonrpc': '2.0', 'id': 40, 'method': 'tools/call', 'params': {'name': 'hub_say', 'arguments': {
    'session': s1, 'room': 'general', 'text': 'a 64×64 picture — café ✓'}}}, ensure_ascii=False)
mcp.stdin.flush(); mcp.stdin.buffer.write(raw.encode('utf-8') + b'\n'); mcp.stdin.buffer.flush()   # (as Antigravity: raw UTF-8)
mcp.stdout.readline()
gtexts = [m['text'] for m in json.loads(http('/api/chat?room=%d' % gid_)[1])['messages']]
check('MCP: text in UTF-8 arrives intact (not "64Ã—64")', 'a 64×64 picture — café ✓' in gtexts, gtexts[-2:])
outpic = os.path.join(TMP, 'brain', 'conv1', 'logo_1.png')           # (outside the folders the window may show)
os.makedirs(os.path.dirname(outpic))
open(outpic, 'wb').write(b'\x89PNG\r\n\x1a\n' + b'0' * 64)
mtxt(41, 'hub_say', {'session': s1, 'room': 'general', 'text': 'my logo: [logo](file:///%s)' % outpic.replace(os.sep, '/')})
said = [m['text'] for m in json.loads(http('/api/chat?room=%d' % gid_)[1])['messages'] if m['text'].startswith('my logo')][-1]
upl = re.search(r'\((.+)\)', said).group(1)
check('a picture an agent links from outside the shown folders is copied into the uploads, and the link points there',
      'uploads' in upl and 'brain' not in upl and http('/file?path=' + urllib.parse.quote(upl))[0] == 200, said)
yes_to_role(mtxt(41, 'hub_orchestrate', {'session': s2}))               # (the role is any agent's, with the user's yes)
orc = mtxt(42, 'hub_orchestrate', {'session': s2})
check('MCP: an agent outside Claude Code can play the orchestrator', 'You are @Ami' in orc and 'orchestrator of Roostry' in orc
      and 'digest right now' in orc, orc[-300:])
check('MCP: ... and read the digest', len(mtxt(43, 'hub_digest', {'session': s2})) > 20)
check('MCP: ... and give the role up', 'no longer the orchestrator' in mtxt(44, 'hub_orchestrate', {'session': s2, 'stop': True}))
mtxt(25, 'hub_join', {'name': 'gemini-modeled', 'model': 'gemini-3-pro'})
ag_ = {x['handle']: x for x in json.loads(http('/api/chat')[1])['agents']}
check('MCP: joining can say which model it runs on', ag_.get('gemini-modeled', {}).get('model') == 'gemini-3-pro',
      ag_.get('gemini-modeled'))
st, body = http('/api/chat/agent/delete', {'id': ag_['gemini-modeled']['id']}, {'X-Hub': '1'})
check('the user deletes an agent from the list', json.loads(body)['ok'] and 'gemini-modeled' not in
      [x['handle'] for x in json.loads(http('/api/chat')[1])['agents']], body)
st, body = http('/api/chat/agent/delete', {'id': 'orchestrator'}, {'X-Hub': '1'})
check('... but not Ami', not json.loads(body)['ok'], body)
st, body = http('/api/chat/agent/delete', {'id': ag_['gemini-convo']['id']})
check('... and not from a page without the window\'s header', st == 403, st)
gc = ag_['gemini-convo']['id']
q1 = json.loads(http('/api/chat/quick', {'id': gc, 'text': 'quick one from the profile'}, {'X-Hub': '1'})[1])
q2 = json.loads(http('/api/chat/quick', {'id': gc, 'text': 'and a second'}, {'X-Hub': '1'})[1])
qroom = next((x for x in json.loads(http('/api/chat')[1])['rooms'] if x['id'] == q1.get('room')), {})
check('a quick message opens a direct message with the agent and pings it', q1.get('ok') and q1.get('pinged') == ['gemini-convo']
      and qroom.get('kind') == 'dm', (q1, qroom))
check('... with just the user and the agent: no orchestrator', sorted(qroom.get('members') or []) == ['gemini-convo', 'user'], qroom)
check('... and the next one goes into the same conversation', q2.get('room') == q1.get('room'), q2)
o1 = json.loads(http('/api/chat/quick', {'id': gc, 'open': True}, {'X-Hub': '1'})[1])
check('opening the conversation with an agent gives the same room, with nothing sent and only the two of them in it',
      o1.get('ok') and o1.get('room') == q1.get('room') and 'id' not in o1, (o1, q1))
check('a quick message from a page without the window\'s header is refused',
      http('/api/chat/quick', {'id': gc, 'text': 'x'})[0] == 403)
mtxt(26, 'hub_who', {'me': 'gemini-oldie'})                           # (an entry from before sessions, with a ping)
hub(A, 'say', 'general', '@gemini-oldie one for the old entry')
jo = mtxt(27, 'hub_join', {'name': 'gemini-oldie'})
so = re.search(r'session="([^"]+)"', jo).group(1)
handles = [x['handle'] for x in json.loads(http('/api/chat')[1])['agents']]
check('joining under an old entry\'s name takes it over: one entry, its pings come along',
      '@gemini-oldie' in jo and handles.count('gemini-oldie') == 1
      and 'one for the old entry' in mtxt(28, 'hub_inbox', {'session': so}), (jo, handles))
cmd = re.search(r'\n    (.+ listen --agent \S+ --session \S+)', jo)
check('hub_join names the background listener that wakes the conversation', bool(cmd), jo)
lis2 = subprocess.Popen([PY, HUBCLI, 'listen', '--agent', 'gemini', '--session', so], env=BASE,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
for _ in range(30):
    if any(x['handle'] == 'gemini-oldie' and x['listening'] for x in json.loads(http('/api/chat')[1])['agents']):
        break
    time.sleep(0.5)
hub(A, 'say', 'general', '@gemini-oldie wake up, please')
try:
    got2 = lis2.communicate(timeout=15)[0]
except subprocess.TimeoutExpired:
    lis2.kill(); got2 = 'TIMEOUT'
check('... and a ping ends it, as that same agent (so the app wakes the conversation)', 'wake up, please' in got2, got2)
st, body = http('/api/avatar/ask', {'handle': 'gemini-oldie'}, {'X-Hub': '1'})
gen_ = next(x['id'] for x in json.loads(http('/api/chat')[1])['rooms'] if x['name'] == 'general')
last_ = json.loads(http('/api/chat?room=%d' % gen_)[1])['messages'][-1]['text']
check('a picture request tells an MCP agent to use hub_avatar, and the window learns it is not listening',
      'hub_avatar' in last_ and 'hub.py avatar' not in last_ and json.loads(body).get('listening') is False, (last_, body))
mcp.stdin.close(); mcp.wait(10)

# the orchestrator: a role with a pet name, in every room, gets what the user writes to nobody
st, body = http('/api/chat')
gid0 = next(r['id'] for r in json.loads(body)['rooms'] if r['name'] == 'general')
hub(C, 'orchestrate', 'stop')
check('giving the role up gives the name back', not json.loads(http('/api/chat')[1])['agents'][0]['held']
      and 'you are @Ami' not in hub(C, 'who'))
http('/api/chat/send', {'room': gid0, 'text': 'anyone around to sort the queue?'}, {'X-Hub': '1'})
check('nobody else can take the role\'s name', 'orchestrator\'s name' in hub(B, 'name', 'Ami'))
yes_to_role(hub(C, 'orchestrate'))
out = hub(C, 'orchestrate')
check('claiming the role gives the pet name', 'You are @Ami' in out, out[-200:])
check('what the user wrote to nobody before waits for the orchestrator', 'sort the queue' in hub(C, 'inbox'))
http('/api/chat/send', {'room': gid0, 'text': 'and the hooks too'}, {'X-Hub': '1'})
check('a message without @ goes to the orchestrator', 'hooks too' in hub(C, 'inbox'))
http('/api/chat/send', {'room': gid0, 'text': '@aaaaaaaa only for you'}, {'X-Hub': '1'})
check('a message with @ does not', 'only for you' not in hub(C, 'inbox'))
hub(A, 'new', 'late-room', '--topic', 'opened after the claim')
check('new rooms include the orchestrator', any(r['name'] == 'late-room' and 'Ami' in r['members']
      for r in json.loads(http('/api/chat')[1])['rooms']))
check('@Ami reaches it', 'Ami' in hub(A, 'say', 'late-room', '@Ami hello'))


# Ami in the window: its own entry, what its session writes is Ami's
ag = json.loads(http('/api/chat')[1])['agents']
check('Ami is the first agent, played by its session', ag[0]['boss'] and ag[0]['handle'] == 'Ami' and ag[0]['held']
      and not any(a['id'].startswith('cccccccc') for a in ag), ag[0])
hub(C, 'say', 'late-room', 'tidy-up done')
st, body = http('/api/chat?room=%d' % next(r['id'] for r in json.loads(http('/api/chat')[1])['rooms'] if r['name'] == 'late-room'))
msgs = json.loads(body)['messages']
check('what the session playing Ami writes shows as Ami', any(m['text'] == 'tidy-up done' and m['author'] == 'orchestrator'
      and m['name'] == 'Ami' for m in msgs), msgs[-1:])
st, body = http('/api/chat/rename', {'handle': 'Ami', 'name': 'Wren', 'about': 'keeps everyone in step'}, {'X-Hub': '1'})
check('Ami\'s profile is fixed', not json.loads(body)['ok'] and json.loads(http('/api/chat')[1])['agents'][0]['handle'] == 'Ami', body)
check('... the session playing it cannot rename it', 'name stays' in hub(C, 'name', 'Wren'))
check('... or describe it', 'fixed' in hub(C, 'describe', 'something else'))
code, out = hook(C, 'stop')                              # (found live 2026-12-12: the hook kept asking Ami's session)
check('... and the hooks do not ask it for a description or a picture', 'description' not in out
      and 'profile picture' not in out, out)
hub(A, 'model', 'gemini-3-pro')
check('an agent says which model it runs on', any(a['model'] == 'gemini-3-pro' for a in json.loads(http('/api/chat')[1])['agents']))

# schedules: any agent, at most every minute, skipped while the last one is unread
out = hub(A, 'schedule', 'bbbbbbbb', 'every 30s', 'too often')
check('a schedule more often than every minute is refused', 'every minute' in out, out)
out = hub(A, 'schedule', 'bbbbbbbb', 'every 1m', 'check the overnight log')
check('a schedule is set', 'schedule #1' in out and 'every minute' in out, out)
items = json.loads(http('/api/schedules')[1])['items']
check('... set by the caller, who keeps its own identity', items[0]['by'] == 'villagers' and not any(
      a['id'] == 'bbbbbbbb' for a in json.loads(http('/api/chat')[1])['agents']), items[0]['by'])
hub(B, 'inbox')
http('/api/schedules/act', {'id': 1, 'act': 'run'}, {'X-Hub': '1'})
check('it pings the agent with the task', 'overnight log' in hub(B, 'inbox', '--peek'))
http('/api/schedules/act', {'id': 1, 'act': 'run'}, {'X-Hub': '1'})
items = json.loads(http('/api/schedules')[1])['items']
check('while the last one is unread, a run is skipped', items[0]['runs'] == 1 and items[0]['skipped'] == 1, items)
hub(B, 'inbox')
out = hub(A, 'schedule', 'Ami', 'weekdays 09:00', 'sum up the night')
check('a schedule for Ami follows the role', 'for @Ami' in out and 'weekdays at 09:00' in out, out)
out = hub(A, 'schedule', 'pause', '2')
check('a schedule pauses', json.loads(http('/api/schedules')[1])['items'][1]['paused'], out)
st, body = http('/api/schedules/preview?when=' + urllib.request.quote('mon,wed 17:30'))
check('the window previews the next runs', json.loads(body)['ok'] and len(json.loads(body)['runs']) == 3, body)
out = hub(A, 'schedule', 'bbbbbbbb', 'in 20m', 'look at the build once')
once = [i for i in json.loads(http('/api/schedules')[1])['items'] if i['what'] == 'look at the build once'][0]
check('a one-time schedule is kept as the date and time it comes to', once['once'] and once['spec'].startswith('at 20')
      and once['when'].startswith('once, ') and 1100 < once['next'] - time.time() <= 1200, (out, once))
db = __import__('sqlite3').connect(os.path.join(TMP, 'hub.db'))
db.execute('UPDATE schedules SET next=?, spec=? WHERE id=?', (time.time() - 1, time.strftime(
    'at %Y-%m-%d %H:%M:%S', time.localtime(time.time() - 1)), once['id']))
db.commit()
db.close()
time.sleep(3)
once = [i for i in json.loads(http('/api/schedules')[1])['items'] if i['id'] == once['id']][0]
check('a one-time schedule runs one time and is then done', once['runs'] == 1 and once['next'] is None and once['paused']
      and 'build once' in hub(B, 'inbox'), once)
out = hub(A, 'schedule', 'resume', str(once['id']))
check('a one-time schedule that is over does not start again', 'nothing left' in out, out)
st, body = http('/api/schedules/preview?when=' + urllib.request.quote('at 2031-03-04 05:06'))
check('a date and time from the window is understood, and runs once', json.loads(body)['ok'] and len(json.loads(body)['runs']) == 1
      and json.loads(body)['when'] == 'once, Mar 4 2031 05:06', body)
hub(A, 'schedule', 'delete', str(once['id']))
hub(A, 'schedule', 'delete', '1')
check('a schedule is deleted', len(json.loads(http('/api/schedules')[1])['items']) == 1)
db = __import__('sqlite3').connect(os.path.join(TMP, 'hub.db'))
db.execute('UPDATE schedules SET next=?, paused=0 WHERE id=2', (time.time() - 1,))
db.commit()
db.close()
time.sleep(3)
check('the hub keeps time: a due schedule is sent by itself', 'sum up the night' in hub(C, 'inbox'))

# the user removes an agent from a room
lr = next(r['id'] for r in json.loads(http('/api/chat')[1])['rooms'] if r['name'] == 'late-room')
hub(A, 'say', 'late-room', '@bbbbbbbb a ping that the removal drops')
st, body = http('/api/chat/kick', {'room': lr, 'handle': 'bbbbbbbb'})
check('removing without the window\'s header is refused', st == 403, st)
st, body = http('/api/chat/kick', {'room': lr, 'handle': 'bbbbbbbb'}, {'X-Hub': '1'})
rm = next(r for r in json.loads(http('/api/chat')[1])['rooms'] if r['id'] == lr)
check('the user removes an agent from a room', json.loads(body)['ok'] and not any(
      m.startswith('bbbbbbbb') or m == hub(B, 'who').split('@')[1].split()[0] for m in rm['members']), rm['members'])
check('... its unread pings from that room are dropped', 'removal drops' not in hub(B, 'inbox'))
check('... it cannot post there', 'removed you' in hub(B, 'say', 'late-room', 'let me back in'))
check('... or join again', 'removed you' in hub(B, 'join', 'late-room'))
out = hub(A, 'say', 'late-room', '@bbbbbbbb are you there?')
check('... and another agent\'s mention does not bring it back', 'pinged bbbbbbbb' not in out and 'not in this room' in out
      and 'are you there' not in hub(B, 'inbox'), out)
st, body = http('/api/chat/send', {'room': lr, 'text': '@bbbbbbbb come back'}, {'X-Hub': '1'})
check('... nor the user\'s: a mention reaches only who is in the room, and says who was left out',
      json.loads(body).get('outside') and 'come back' not in hub(B, 'inbox'), body)
http('/api/chat/invite', {'room': lr, 'invite': ['bbbbbbbb']}, {'X-Hub': '1'})
http('/api/chat/send', {'room': lr, 'text': '@bbbbbbbb come back, really'}, {'X-Hub': '1'})
check('the user\'s invitation brings it back', 'come back, really' in hub(B, 'inbox'))

# questions for the user: asked in #asks, answered in the window
lr_ = next(x['id'] for x in json.loads(http('/api/chat')[1])['rooms'] if x['name'] == 'late-room')
http('/api/chat/send', {'room': lr_, 'text': '@aaaaaaaa shall we push?'}, {'X-Hub': '1'})   # (the discussion: late-room)
out = hub(A, 'ask', 'Push now or wait for the tests?', '--options', 'push now|wait', '--wait', '0')
q1 = int((re.search(r'question #(\d+) waits for the user', out) or [0, 0])[1])   # (requests for the role came before it)
check('an agent asks the user a question', q1 > 0, out)
asks = [x for x in json.loads(http('/api/chat')[1])['asks'] if x['id'] == q1]
rooms_ = {x['id']: x['name'] for x in json.loads(http('/api/chat')[1])['rooms']}
pinged_in = [x['room'] for x in json.loads(json.dumps(asks))]           # (A was last pinged in late-room: asked there)
check('... in the room where its discussion is (where it was last pinged), not in #asks', rooms_.get(asks[0]['room']) == 'late-room',
      rooms_.get(asks[0]['room']))
hub(A, 'ask', 'Room named by the asker?', '--room', 'general', '--wait', '0')
check('... or in the room it names', rooms_.get(json.loads(http('/api/chat')[1])['asks'][-1]['room']) == 'general')
check('the window gets it with its options', asks and asks[0]['options'] == ['push now', 'wait'] and not asks[0]['answered'], asks)
st, body = http('/api/chat/answer', {'id': q1, 'answer': 'wait'})
check('answering without the window\'s header is refused', st == 403, st)
http('/api/chat/answer', {'id': q1, 'answer': 'wait'}, {'X-Hub': '1'})
check('a later answer arrives as a ping', 'Answer to question #%d: wait' % q1 in hub(A, 'inbox'))
check('... and by asking for it', 'answer: wait' in hub(A, 'answer', str(q1)))
import threading
res = {}
th = threading.Thread(target=lambda: res.setdefault('out', hub(B, 'ask', 'Which room?', '--options', 'a|b', '--wait', '30')))
th.start()
time.sleep(2.5)
aid = max(a['id'] for a in json.loads(http('/api/chat')[1])['asks'])
http('/api/chat/answer', {'id': aid, 'answer': 'b'}, {'X-Hub': '1'})
th.join(40)
check('a waiting agent gets the answer straight away', 'answer: b' in res.get('out', ''), res)
check('... and no extra ping for it', 'Answer to question' not in hub(B, 'inbox'))
st, body = http('/api/chat/answer', {'id': aid, 'answer': 'a'}, {'X-Hub': '1'})
check('a question is answered once', not json.loads(body)['ok'], body)
hub(A, 'ask', 'Still needed?', '--options', 'yes|no', '--wait', '0')
wid = json.loads(http('/api/chat')[1])['asks'][-1]['id']
check('only the asker can withdraw a question', 'only the agent that asked' in hub(B, 'withdraw', str(wid)))
out = hub(A, 'withdraw', str(wid), 'plan dropped')
q_ = next(x for x in json.loads(http('/api/chat')[1])['asks'] if x['id'] == wid)
check('the asker withdraws its question: the card shows it closed', 'withdrawn' in out and q_['answered']
      and 'withdrawn by the asker: plan dropped' in q_['answer'], (out, q_))
hub(A, 'inbox')
hub(A, 'ask', 'Dismiss me?', '--options', 'yes|no', '--wait', '0')
did = json.loads(http('/api/chat')[1])['asks'][-1]['id']
http('/api/chat/answer', {'id': did, 'answer': '(dismissed by the user)'}, {'X-Hub': '1'})
q_ = next(x for x in json.loads(http('/api/chat')[1])['asks'] if x['id'] == did)
check('the user dismisses a question: it closes and the asker hears of it', q_['answered']
      and 'dismissed by the user' in hub(A, 'inbox'), q_)
sys.path.insert(0, os.path.join(ROOT, 'hub'))
from folders import yaml_with_hub, entry_in, Folders  # noqa: E402
yo = yaml_with_hub('models: []\nmcpServers:\n- name: hub\n  command: old\n- name: other\n  command: npx\n',
                   {'command': 'py', 'args': ['m.py'], 'env': {'HUB_AGENT': 'continue'}})
check('Continue: Roostry goes into its YAML as "roostry", an old "hub" entry replaced, the others kept, the '
      'indentation followed', 'name: hub' not in yo and yo.count('name: roostry') == 1 and 'name: other' in yo
      and 'command: old' not in yo and '- name: roostry\n  command: "py"' in yo, yo)
check('Connect sees an entry under the old name "hub" and under "roostry"',
      entry_in('json', '{"mcpServers": {"hub": {"env": {"HUB_AGENT": "g"}}}}') == ('g', 'hub')
      and entry_in('json', '{"mcpServers": {"roostry": {"env": {"HUB_AGENT": "g"}}, "hub": {}}}') == ('g', 'roostry')
      and entry_in('toml', '[x]\n[mcp_servers.hub]\nenv = { HUB_AGENT = "cx" }\n') == ('cx', 'hub')
      and entry_in('opencode', '{"mcp": {"servers": {"hub": {"environment": {"HUB_AGENT": "oc"}}}}}') == ('oc', 'hub')
      and entry_in('yaml', 'mcpServers:\n- name: roostry\n  env:\n    HUB_AGENT: "c"\n') == ('c', 'roostry')
      and entry_in('json', '{"mcpServers": {"other": {}}}') == ('', ''))
mig = tempfile.mkdtemp()
fo = Folders.__new__(Folders)
fo.root, fo.mcp_entry = ROOT, lambda n: {'command': 'py', 'args': ['m.py'], 'env': {'HUB_AGENT': n}}
olds = {'json': '{"mcpServers": {"hub": {"command": "old"}, "other": {"command": "x"}}}',
        'toml': 'model = "m"\n\n[mcp_servers.hub]\ncommand = "old"\nargs = ["o"]\n\n[mcp_servers.other]\ncommand = "x"\n',
        'opencode': '{"mcp": {"servers": {"hub": {"type": "local"}, "other": {"type": "local"}}}}'}
moved = {}
for fmt, text in olds.items():
    path = os.path.join(mig, fmt, 'config')
    os.makedirs(os.path.dirname(path))
    open(path, 'w', encoding='utf-8').write(text)
    fo.apps = lambda fmt=fmt, path=path: [('app', 'App', path, fmt, 'x')]
    err = fo.connect_install('app', 'agent1')
    got = open(path, encoding='utf-8').read()
    moved[fmt] = (err, entry_in(fmt, got), '"other"' in got or 'mcp_servers.other' in got, '"old"' not in got)
check('Connect moves an old "hub" entry to "roostry" (JSON, TOML, OpenCode), keeping the other servers',
      all(v == (None, ('agent1', 'roostry'), True, True) for v in moved.values()), moved)
import mcp_server  # noqa: E402
cx = tempfile.mkdtemp()
day = os.path.join(cx, 'sessions', '2026', '12', '04')
os.makedirs(day)
t_a, t_b = '11111111-2222-7333-8444-555555555501', '11111111-2222-7333-8444-555555555502'
for tid, nm, ts in ((t_a, 'codex-a', '2026-12-04T14:07:09.586Z'), (t_b, 'codex-b', '2026-12-04T14:07:01.000Z')):
    open(os.path.join(day, 'rollout-2026-12-04T10-05-36-%s.jsonl' % tid), 'w', encoding='utf-8').write(
        json.dumps({'type': 'session_meta', 'payload': {'id': tid, 'cwd': cx}}) + '\n' +
        json.dumps({'type': 'turn_context', 'payload': {'model': 'gpt-6-luna'}}) + '\n' +
        json.dumps({'timestamp': ts, 'type': 'response_item', 'payload': {
            'type': 'custom_tool_call', 'input': 'await tools.mcp__roostry__hub_join({name:"%s"})' % nm}}) + '\n')
os.environ['CODEX_HOME'] = cx
check('Codex: hub_join finds its thread id and model in the session file (the newest call, or the one with its name)',
      mcp_server.codex_thread({}, tries=1) == (t_a, 'gpt-6-luna')
      and mcp_server.codex_thread({'name': 'codex-b'}, tries=1) == (t_b, 'gpt-6-luna'),
      (mcp_server.codex_thread({}, tries=1), mcp_server.codex_thread({'name': 'codex-b'}, tries=1)))
del os.environ['CODEX_HOME']
code, out = hook(A, 'start')
check('the hooks tell sessions to ask in Roostry', 'hub.py ask' in out, out[-300:])

# a mention reaches only the room's members, in rooms and in direct messages; #general has every agent
dmx = json.loads(http('/api/chat/quick', {'id': next(x['id'] for x in json.loads(http('/api/chat')[1])['agents']
                                                   if x['handle'] == 'gemini-convo'), 'text': 'hi'}, {'X-Hub': '1'})[1])['room']
st, body = http('/api/chat/send', {'room': dmx, 'text': '@bbbbbbbb are you seeing this?'}, {'X-Hub': '1'})
check('a mention of an agent outside a direct message does not ping it', json.loads(body)['outside'] == ['bbbbbbbb']
      and 'are you seeing this' not in hub(B, 'inbox'), body)
gm = next(r for r in json.loads(http('/api/chat')[1])['rooms'] if r['name'] == 'general')['members']
check('every agent is in #general', all(x['handle'] in gm for x in json.loads(http('/api/chat')[1])['agents']
      if x['kind'] not in ('user', 'boss')), gm)

# what became of the user's message: delivered, seen, working, replied
lr2 = next(r['id'] for r in json.loads(http('/api/chat')[1])['rooms'] if r['name'] == 'late-room')
http('/api/chat/invite', {'room': lr2, 'invite': ['bbbbbbbb', 'gemini-highlight-shorts']}, {'X-Hub': '1'})
http('/api/chat/send', {'room': lr2, 'text': '@bbbbbbbb status check'}, {'X-Hub': '1'})
stt = {x['name']: x['state'] for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status']}
check('a message the agent has not picked up shows as delivered', 'delivered' in stt.values(), stt)
hub(B, 'inbox')
stt = {x['name']: x['state'] for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status']}
check('... then as seen', 'seen' in stt.values(), stt)
hub(B, 'say', 'late-room', 'on it')
stt = {x['name']: x['state'] for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status']}
check('... then as replied', 'replied' in stt.values(), stt)

# an agent of any harness says it is working
http('/api/chat/send', {'room': lr2, 'text': '@gemini-highlight-shorts can you look?'}, {'X-Hub': '1'})
os.environ['HUB_AGENT'] = 'gemini-highlight-shorts'
r = subprocess.run([PY, HUBCLI, 'working', 'reading the spec'], env=dict(BASE, HUB_AGENT='gemini-highlight-shorts'),
                   capture_output=True, text=True, timeout=30)
os.environ.pop('HUB_AGENT', None)
time.sleep(16)                                                    # (past the 15 s of 'talked to the hub lately')
stt = [x for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status'] if x['name'] == 'gemini-highlight-shorts']
check('an agent outside Claude Code shows it is working, with what', stt and stt[0]['state'] == 'working'
      and stt[0]['note'] == 'reading the spec', stt)
subprocess.run([PY, HUBCLI, 'say', 'late-room', 'looked: fine'], env=dict(BASE, HUB_AGENT='gemini-highlight-shorts'),
               capture_output=True, text=True, timeout=30)
stt = [x for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status'] if x['name'] == 'gemini-highlight-shorts']
check('... and its reply ends it', stt and stt[0]['state'] == 'replied', stt)

# the progress line accumulates: a message to another agent does not hide the first agent's line
before = {x['name'] for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status'] if x['state'] != 'replied'}
http('/api/chat/send', {'room': lr2, 'text': '@bbbbbbbb first job'}, {'X-Hub': '1'})
http('/api/chat/send', {'room': lr2, 'text': '@gemini-highlight-shorts second job'}, {'X-Hub': '1'})
stt = {x['name']: x['state'] for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status']}
bname = next((n for n in stt if n not in before and n != 'gemini-highlight-shorts'), None)   # (B goes by a name the tests gave it)
check('two messages to two agents: both show their progress', stt.get(bname) == 'delivered'
      and stt.get('gemini-highlight-shorts') not in (None, 'replied'), stt)
hub(B, 'inbox')
hub(B, 'say', 'late-room', 'first job done')
stt = {x['name']: x['state'] for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status']}
check('... an agent that replied to an earlier message drops off, the other stays', bname not in stt
      and stt.get('gemini-highlight-shorts') not in (None, 'replied'), stt)
st_ = json.loads(http('/api/chat?room=%d' % lr2)[1])['status']
check('... each line names the message it is about (for the window\'s x)', all(isinstance(x.get('msg'), int) for x in st_), st_)
subprocess.run([PY, HUBCLI, 'say', 'late-room', 'second done'], env=dict(BASE, HUB_AGENT='gemini-highlight-shorts'),
               capture_output=True, text=True, timeout=30)

# a session with a task in the queue counts as working - shown where the user's message asked it, and nowhere else
http('/api/chat/send', {'room': lr2, 'text': '@aaaaaaaa run the long test'}, {'X-Hub': '1'})
res2 = {}
th2 = threading.Thread(target=lambda: res2.setdefault('o', subprocess.run(
    [PY, os.path.join(ROOT, 'tools', 'turn.py'), 'run', '--what', 'late-room: long test', '--excl', 'gpu', '--', PY, '-c',
     'import time; time.sleep(25)'], env=dict(BASE, CLAUDE_CODE_SESSION_ID=A), capture_output=True, text=True, timeout=60)))
th2.start()
time.sleep(4)
stt = [x for x in json.loads(http('/api/chat?room=%d' % lr2)[1])['status'] if x['state'] == 'working']
check('a session whose task runs in the queue shows as working, with the task', any('long test' in x['note'] for x in stt), stt)
check('... and its room gets the dots', next(r for r in json.loads(http('/api/chat')[1])['rooms'] if r['id'] == lr2)['working'])
rs = json.loads(http('/api/chat')[1])['rooms']
base = sorted(r['name'] for r in rs if r.get('working'))          # (late-room, and rooms from above that still wait for it)
check('... but no room where nobody asked it anything', 'late-room' in base and 'general' not in base, base)
# ... and in every room that still waits for its answer (the user, 2026-12-04): an older request of the user's that it
# never answered, and a ping another agent passed on to it; not a room where it answered
for nm in ('owes-room', 'passed-room', 'answered-room'):
    http('/api/chat/new', {'name': nm, 'invite': ['aaaaaaaa', 'bbbbbbbb']}, {'X-Hub': '1'})
rid = {r['name']: r['id'] for r in json.loads(http('/api/chat')[1])['rooms']}
http('/api/chat/send', {'room': rid['answered-room'], 'text': '@aaaaaaaa an old one'}, {'X-Hub': '1'})
hub(A, 'say', 'answered-room', 'done that')
http('/api/chat/send', {'room': rid['owes-room'], 'text': '@aaaaaaaa an older job'}, {'X-Hub': '1'})
said = hub(B, 'say', 'passed-room', '@aaaaaaaa the user asks for this too')
http('/api/chat/send', {'room': lr2, 'text': '@aaaaaaaa run the long test again'}, {'X-Hub': '1'})   # (its latest request)
rs = json.loads(http('/api/chat')[1])['rooms']
lines = sorted(r['name'] for r in rs if any(x['state'] == 'working' for x in json.loads(
    http('/api/chat?room=%d' % r['id'])[1])['status']))
check('an agent at work has its line in every room that waits for its answer, not where it answered',
      {'owes-room', 'passed-room', 'late-room'} <= set(lines) and 'answered-room' not in lines, [lines, said])
check('... but the room list shows the dots only where it was asked last (one question, one room)',
      [r['name'] for r in rs if r.get('working')] == ['late-room'], [r['name'] for r in rs if r.get('working')])
so = [x for x in json.loads(http('/api/chat?room=%d' % rid['owes-room'])[1])['status'] if x['state'] == 'working']
sp = [x for x in json.loads(http('/api/chat?room=%d' % rid['passed-room'])[1])['status'] if x['state'] == 'working']
check('... marked as "not answered here yet", the passed-on ping too', so and so[0].get('also') and sp
      and sp[0].get('passed') and sp[0].get('also'), [so, sp])
hub(A, 'say', 'owes-room', 'the older job is done')
rs = json.loads(http('/api/chat')[1])['rooms']
lines2 = sorted(r['name'] for r in rs if any(x['state'] == 'working' for x in json.loads(
    http('/api/chat?room=%d' % r['id'])[1])['status']))
check('... and its post in a room ends it there only', lines2 == sorted(set(lines) - {'owes-room'}), [lines, lines2])
th2.join(60)

# the user edits rooms, and attaches files
st, body = http('/api/chat/room', {'room': lr2, 'name': 'late room 2', 'topic': 'a new description'}, {'X-Hub': '1'})
rm = next(r for r in json.loads(http('/api/chat')[1])['rooms'] if r['id'] == lr2)
check('the user renames a room and changes its description', json.loads(body)['ok'] and rm['name'] == 'late-room-2'
      and rm['topic'] == 'a new description', rm)
http('/api/chat/room', {'room': lr2, 'name': 'late-room'}, {'X-Hub': '1'})
gid2 = next(r['id'] for r in json.loads(http('/api/chat')[1])['rooms'] if r['name'] == 'general')
st, body = http('/api/chat/room', {'room': gid2, 'name': 'lobby'}, {'X-Hub': '1'})
check('#general keeps its name', not json.loads(body)['ok'], body)
req = urllib.request.Request('http://127.0.0.1:%d/api/upload?name=%s' % (PORT + 1, urllib.request.quote('shot one.png')),
                             data=b'\x89PNG\r\n\x1a\nfake', headers=dict(COOKIE, **{'X-Hub': '1'}))
up = json.loads(urllib.request.urlopen(req, timeout=10).read())
check('a pasted image is saved in the hub\'s data folder', up['ok'] and os.path.isfile(up['path']) and 'uploads' in up['path'], up)
st, body = http('/file?path=' + urllib.request.quote(up['path']))
check('... and the window can show it', st == 200, st)
st, body = http('/api/stat?path=' + urllib.request.quote(TMP), None, {'X-Hub': '1'})
check('a folder path is known as a folder', json.loads(body).get('dir') is True, body)

# the user stars and deletes rooms
st, body = http('/api/chat')
rid = next(r['id'] for r in json.loads(body)['rooms'] if r['name'] == 'door-api')
http('/api/chat/fav', {'room': rid, 'fav': True}, {'X-Hub': '1'})
ids0 = [x['id'] for x in json.loads(http('/api/chat')[1])['rooms']]
http('/api/chat/order', {'rooms': ids0[::-1]}, {'X-Hub': '1'})
ids1 = [x['id'] for x in json.loads(http('/api/chat')[1])['rooms']]
check('the user can put the rooms in another order, and the hub keeps it', len(ids0) > 2 and ids1 == ids0[::-1], (ids0, ids1))
check('... but not a page without the window\'s header', http('/api/chat/order', {'rooms': ids0})[0] == 403
      and [x['id'] for x in json.loads(http('/api/chat')[1])['rooms']] == ids1)
http('/api/chat/order', {'rooms': []}, {'X-Hub': '1'})                # (back to the hub's own order for the checks below)
check('the user stars a room', next(r for r in json.loads(http('/api/chat')[1])['rooms'] if r['id'] == rid)['fav'])
st, body = http('/api/chat/delete', {'room': rid})
check('deleting a room without the window\'s header is refused', st == 403, st)
hub(A, 'say', 'door-api', '@bbbbbbbb a ping that goes with the room')
st, body = http('/api/chat/delete', {'room': rid}, {'X-Hub': '1'})
names = [r['name'] for r in json.loads(http('/api/chat')[1])['rooms']]
check('the user deletes a room', json.loads(body)['ok'] and 'door-api' not in names, names)
check('its pings and its messages go with it', 'goes with the room' not in hub(B, 'inbox')
      and 'goes with the room' not in hub(B, 'search', 'goes'))
check('agents are told the room is gone', 'no room' in hub(A, 'say', 'door-api', 'hello?'))
gid = next(r['id'] for r in json.loads(http('/api/chat')[1])['rooms'] if r['name'] == 'general')
st, body = http('/api/chat/delete', {'room': gid}, {'X-Hub': '1'})
check('#general cannot be deleted', not json.loads(body)['ok'], body)

# folders: the user adds one, the hooks land in its personal settings file; removing takes only them out
proj = os.path.join(TMP, 'some project')
os.makedirs(os.path.join(proj, '.claude'))
os.makedirs(os.path.join(proj, '.git', 'info'))
json.dump({'permissions': {'allow': ['Read']}, 'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'echo mine'}]}]}},
          open(os.path.join(proj, '.claude', 'settings.local.json'), 'w'))
st, body = http('/api/folders/add', {'path': proj})
check('adding a folder without the window\'s header is refused', st == 403, st)
st, body = http('/api/folders/add', {'path': proj}, {'X-Hub': '1'})
d = json.load(open(os.path.join(proj, '.claude', 'settings.local.json')))
check('adding a folder installs the three hooks and keeps what was there', json.loads(body)['ok']
      and all(any('hub_hook.py' in g['hooks'][0]['command'] for g in d['hooks'][e]) for e in ('SessionStart', 'UserPromptSubmit', 'Stop'))
      and d['hooks']['Stop'][0]['hooks'][0]['command'] == 'echo mine' and d['permissions']['allow'] == ['Read'], d)
rw = [h for g in d['hooks']['Stop'] for h in g['hooks'] if 'listen --rewake' in h['command']]
check('... and the rewake hook that keeps its sessions wakeable (asyncRewake, at every turn end)',
      len(rw) == 1 and rw[0].get('asyncRewake') is True and rw[0]['timeout'] >= 3600, d['hooks']['Stop'])
check('... and keeps the file out of git', '.claude/settings.local.json' in open(os.path.join(proj, '.git', 'info', 'exclude')).read())
r = subprocess.run(d['hooks']['SessionStart'][-1]['hooks'][0]['command'], shell=True, env=BASE, capture_output=True,
                   text=True, input=json.dumps({'session_id': B, 'cwd': proj}), timeout=30)
check('the installed command works from that folder, with an absolute path to the hub\'s command',
      r.returncode == 0 and 'tools/hub.py' in r.stdout and '`python tools/hub.py' not in r.stdout
      and 'tools/turn.py run' in r.stdout and '`python tools/turn.py' not in r.stdout, r.stdout + r.stderr)
check('... and tells the session it is wakeable by itself (no background listener to keep)',
      'wakeable by themselves' in r.stdout and 'Keep `' not in r.stdout, r.stdout[-400:])
st, body = http('/api/folders')
fl = {f['name']: f for f in json.loads(body)['folders']}
check('the folder is listed with its hooks', fl.get('some project', {}).get('hooks') is True and fl[os.path.basename(ROOT)]['home'], fl)
st, body = http('/api/folders/add', {'path': os.path.join(TMP, 'nope')}, {'X-Hub': '1'})
check('a path that is no folder is refused', not json.loads(body)['ok'], body)
st, body = http('/api/folders/remove', {'path': proj}, {'X-Hub': '1'})
d = json.load(open(os.path.join(proj, '.claude', 'settings.local.json')))
check('removing takes out only the hub\'s hooks', json.loads(body)['ok'] and d['hooks'] == {'Stop': [{'hooks': [
    {'type': 'command', 'command': 'echo mine'}]}]} and d['permissions']['allow'] == ['Read'], d)

# a folder that joined before the rewake hook existed gets it when the hub starts (Folders.upgrade)
from folders import Folders  # noqa: E402
old_proj, fdata = os.path.join(TMP, 'old project'), os.path.join(TMP, 'fdata')
os.makedirs(os.path.join(old_proj, '.claude')), os.makedirs(fdata)
json.dump({'hooks': {ev: [{'hooks': [{'type': 'command', 'command': 'python "x/tools/hub_hook.py" ' + a, 'timeout': 5}]}]
                     for ev, a in (('SessionStart', 'start'), ('UserPromptSubmit', 'prompt'), ('Stop', 'stop'))}},
          open(os.path.join(old_proj, '.claude', 'settings.local.json'), 'w'))
json.dump({'folders': [old_proj]}, open(os.path.join(fdata, 'config.json'), 'w'))
Folders(None, ROOT, fdata).upgrade()
Folders(None, ROOT, fdata).upgrade()
d = json.load(open(os.path.join(old_proj, '.claude', 'settings.local.json')))
check('a folder that joined earlier gets the rewake hook when the hub starts, once', sum(
    'listen --rewake' in h['command'] for g in d['hooks']['Stop'] for h in g['hooks']) == 1 and len(d['hooks']['Stop']) == 2, d)

# a session with a hook-armed listener and an old background one: the ping wakes it once, through the hook
bg = subprocess.Popen([PY, HUBCLI, 'listen', '--minutes', '1'], env=dict(BASE, CLAUDE_CODE_SESSION_ID='nnnnnnnn-test'),
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
hk = subprocess.Popen([PY, HUBCLI, 'listen', '--rewake', '--minutes', '1'], env=BASE, stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
hk.stdin.write(json.dumps({'session_id': 'nnnnnnnn-test'}))
hk.stdin.close()
time.sleep(3)
hub(A, 'dm', 'nnnnnnnn', 'one wake only')
try:
    hk_err = hk.communicate(timeout=15)[1]
except subprocess.TimeoutExpired:
    hk.kill()
    hk_err = 'TIMEOUT'
time.sleep(1)
check('a hook-armed listener gets the ping (exit 2, the pings on stderr)', hk.returncode == 2 and 'one wake only' in hk_err,
      (hk.returncode, hk_err[-300:]))
check('... and the old background listener of that session stays waiting (no second wake)', bg.poll() is None)
bg.kill()

# waking an agent nobody listens for: the core writes a wake request, the harness's adapter answers (wake.py)
def wakes():
    return json.loads(http('/api/wakes')[1])['wakes']


W1 = 'kkkkkkkk-test'                                              # (a Claude Code session, not listening)
hub(W1, 'who')
n0 = len(wakes())
hub(A, 'dm', 'kkkkkkkk', 'are you there?')
time.sleep(6)
w = wakes()
check('a ping for a Claude Code session nobody listens for makes a wake request, answered by its push adapter',
      len(w) == n0 + 1 and w[0]['harness'] == 'claude-code' and w[0]['ok'] == 1 and w[0]['mode'] == 'open_prefilled', w[:2])
hub(A, 'dm', 'kkkkkkkk', 'and again')
time.sleep(5)
check('... and not again within the cooldown', len(wakes()) == n0 + 1, wakes()[:2])
adapter_out = subprocess.run([PY, os.path.join(ROOT, 'adapters', 'claude-code', 'adapter.py'), 'wake'], input=json.dumps(
    {'session': 'abc-123', 'sender': 'user', 'room': 'general'}), capture_output=True, text=True, timeout=30).stdout
check('the Claude Code adapter answers with the link that opens the session with the message filled in',
      json.loads(adapter_out)['open'].startswith('vscode://anthropic.claude-code/open?session=abc-123&prompt=New%20messages'),
      adapter_out)
penv = dict(BASE, HUB_AGENT='testharness-bridge')                 # (the bridge is not the agent it wakes)
subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, HUB_AGENT='pullbot', HUB_HARNESS='testharness'), capture_output=True,
               timeout=30)
subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, HUB_AGENT='lonebot', HUB_HARNESS='noadapter'), capture_output=True,
               timeout=30)
subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, HUB_AGENT='probebot', HUB_HARNESS='envprobe'), capture_output=True,
               timeout=30)
subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, HUB_AGENT='openbot', HUB_HARNESS='openprobe'), capture_output=True,
               timeout=30)
subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, HUB_AGENT='schedbot', HUB_HARNESS='noadapter'), capture_output=True,
               timeout=30)                                          # (long before its schedule runs: an agent that talked
#  to the hub in the last 15 s counts as at work, and is not woken)
feed = subprocess.Popen([PY, HUBCLI, 'wake-listen', '--harness', 'testharness', '--can', 'wake_closed'], env=penv,
                        stdout=subprocess.PIPE, text=True)
time.sleep(16)                                                    # (an outside agent that just talked counts as working)
got = {}
th3 = threading.Thread(target=lambda: got.setdefault('line', feed.stdout.readline()), daemon=True)
th3.start()
hub(A, 'dm', 'pullbot', 'wake up, pull adapter')
th3.join(15)
req_ = json.loads(got.get('line') or '{}')
check('a pull adapter gets the wake request for its harness, with the room, sender and message',
      req_.get('harness') == 'testharness' and req_.get('sender') == 'villagers' and 'wake up' in req_.get('preview', '')
      and req_.get('room', '').startswith('dm:'), req_)
out = subprocess.run([PY, HUBCLI, 'wake-ack', str(req_.get('wake_id', 0)), 'ok', 'wake_closed'], env=penv,
                     capture_output=True, text=True, timeout=30).stdout
time.sleep(1)
w = next((x for x in wakes() if x['id'] == req_.get('wake_id')), {})
hub(A, 'dm', 'probebot', 'who does your adapter think it is?')
hub(A, 'dm', 'openbot', 'your window is open, but are you listening?')
time.sleep(7)
try:
    seen = json.load(open(os.path.join(PROBE, 'seen.json')))
except (OSError, ValueError) as e:
    seen = {'error': str(e)}
check('a push adapter is run without the identity of the agent that started the hub',
      'error' not in seen and seen.get('ROOSTRY_UNATTENDED') == '0' and not any(seen.get(k) for k in STARTER), seen)
hublog = open(os.path.join(TMP, 'hub.log')).read()
wo = next((x for x in wakes() if 'openbot' in str(x.get('name') or x.get('agent') or '')), {})
check('a session its adapter finds open, with no listener and not at work, is not left in silence: the user is notified',
      wo.get('mode') == 'open_session' and 'wake #%s: the session is open but has no listener' % wo.get('id') in hublog,
      (wo, hublog[-500:]))
check('... and the hub says at startup that it dropped it', 'dropped' in hublog and 'HUB_AGENT' in hublog, hublog[:400])
check('... and its answer is recorded, with the helper that took it', 'answered' in out and w.get('ok') == 1
      and w.get('mode') == 'wake_closed' and str(w.get('via') or '').startswith('helper pid'), (out, w))
subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, HUB_AGENT='gonebot', HUB_HARNESS='testharness'), capture_output=True,
               timeout=30)
subprocess.run([PY, HUBCLI, 'who'], env=dict(BASE, HUB_AGENT='failbot', HUB_HARNESS='testharness'), capture_output=True,
               timeout=30)
time.sleep(16)
got2 = {}
th4 = threading.Thread(target=lambda: got2.setdefault('line', feed.stdout.readline()), daemon=True)
th4.start()
hub(A, 'dm', 'gonebot', 'are you still there?')
th4.join(15)
req2 = json.loads(got2.get('line') or '{}')
subprocess.run([PY, HUBCLI, 'wake-ack', str(req2.get('wake_id', 0)), 'fail', 'gone',
                'gone: Antigravity has no conversation x (not found)'], env=penv, capture_output=True, timeout=30)
time.sleep(1)
gb = next((a for a in json.loads(http('/api/chat')[1])['agents'] if a['handle'] == 'gonebot'), {})
check('a helper that finds the conversation gone: the agent is marked gone, for the user to remove', gb.get('gone') is True
      and not gb.get('wake_failed'), gb)
got3 = {}
th5 = threading.Thread(target=lambda: got3.setdefault('line', feed.stdout.readline()), daemon=True)
th5.start()
hub(A, 'dm', 'failbot', 'hello?')
th5.join(15)
req3 = json.loads(got3.get('line') or '{}')
subprocess.run([PY, HUBCLI, 'wake-ack', str(req3.get('wake_id', 0)), 'fail', 'failed',
                'not a session id it can resume'], env=penv, capture_output=True, timeout=30)
time.sleep(1)
fb = next((a for a in json.loads(http('/api/chat')[1])['agents'] if a['handle'] == 'failbot'), {})
check('a wake that failed: the agent shows why, until it speaks again', fb.get('wake_failed') == 'not a session id it '
      'can resume' and not fb.get('gone'), fb)
feed.kill()
hub(A, 'dm', 'lonebot', 'anyone?')
time.sleep(6)
w = wakes()[0]
check('a harness without an adapter falls back (the notification)', w['name'] == 'lonebot' and w['ok'] == 0
      and 'no adapter' in (w['error'] or ''), w)
lb = next((a for a in json.loads(http('/api/chat')[1])['agents'] if a['handle'] == 'lonebot'), {})
check('... and its profile does not call that a failed wake (it says notification only)', not lb.get('wake_failed'), lb)
lis3 = subprocess.Popen([PY, HUBCLI, 'listen', '--minutes', '1'], env=dict(BASE, CLAUDE_CODE_SESSION_ID='mmmmmmmm-test'),
                        stdout=subprocess.PIPE, text=True)
time.sleep(2)
n1 = len(wakes())
hub(A, 'dm', 'mmmmmmmm', 'you are listening')
time.sleep(5)
check('an agent that listens needs no wake request', len(wakes()) == n1, wakes()[:1])
lis3.kill()
out = hub(A, 'schedule', 'schedbot', 'daily 18:00', 'collect the stats')
sch = next(i for i in json.loads(http('/api/schedules')[1])['items'] if i['what'] == 'collect the stats')
http('/api/schedules/act', {'id': sch['id'], 'act': 'run'}, {'X-Hub': '1'})
time.sleep(5)
sdb = __import__('sqlite3').connect(os.path.join(TMP, 'hub.db'))
sid_ = next(a['id'] for a in json.loads(http('/api/chat')[1])['agents'] if a['handle'] == 'schedbot')
srows = sdb.execute('SELECT reason FROM wakes WHERE agent=?', (sid_,)).fetchall()
check('a scheduled task for an agent that is not listening wakes it (a wake request, reason schedule)',
      srows == [('schedule',)], (out, srows))
sdb.execute('DELETE FROM wakes WHERE agent=?', (sid_,))             # (as if the cooldown had passed)
sdb.commit()
hub(A, 'schedule', 'delete', str(sch['id']))
sdb.close()

# one agent with two listeners (an Antigravity conversation loaded in two hosts): a ping ends only the newest
# (an outside agent, as there: a Claude Code session's own listeners are one at a time, see above)
TWO = [PY, HUBCLI, 'listen', '--minutes', '2', '--agent', 'gemini', '--session', 'nnnnnnnn-two']
old_l = subprocess.Popen(TWO, env=BASE, stdout=subprocess.PIPE, text=True)
time.sleep(2)
new_l = subprocess.Popen(TWO, env=BASE, stdout=subprocess.PIPE, text=True)
time.sleep(2)
hub(A, 'dm', 'gemini-nnnnnn', 'first ping')
time.sleep(3)
check('two listeners of one agent: a ping ends only the newest', new_l.poll() is not None and old_l.poll() is None,
      (new_l.poll(), old_l.poll()))
hub(A, 'dm', 'gemini-nnnnnn', 'second ping')
time.sleep(3)
check('... and the older one takes the next ping', old_l.poll() is not None and 'second ping' in old_l.stdout.read(),
      old_l.poll())
for p_ in (old_l, new_l):
    if p_.poll() is None:
        p_.kill()

# the Connect tab's switch per app for unattended wakes (config.json wake_unattended)
def connect():
    return json.loads(http('/api/connect')[1])


# the Antigravity adapter says which conversations are in a turn: the ones whose own file changed in the last seconds
agc = os.path.join(TMP, 'agy-conv')
os.makedirs(agc)
open(os.path.join(agc, 'conv-busy-1.db-wal'), 'w').close()
open(os.path.join(agc, 'conv-idle-1.db'), 'w').close()
os.utime(os.path.join(agc, 'conv-idle-1.db'), (time.time() - 600, time.time() - 600))
r = subprocess.run([PY, os.path.join(ROOT, 'adapters', 'antigravity', 'adapter.py'), 'working'], capture_output=True, text=True,
                   env=dict(BASE, ROOSTRY_AGY_CONVERSATIONS=agc), timeout=30,
                   input=json.dumps({'sessions': ['conv-busy-1', 'conv-idle-1', 'conv-none-1', '../conv-busy-1', 7]}))
check('the Antigravity adapter reports the conversation that is writing, not an idle or unknown one',
      json.loads(r.stdout or '{}') == {'ok': True, 'working': ['conv-busy-1']}, r.stdout + r.stderr)
check('... and the hub asks it (adapter.json names the command)', 'working' in json.load(open(os.path.join(
    ROOT, 'adapters', 'antigravity', 'adapter.json'), encoding='utf-8')))
ag = next((a for a in connect().get('adapters', []) if a['harness'] == 'antigravity-client'), {})
check('the Connect data lists the adapters, with the switch off by default and the setup help filled in',
      ag.get('unattended', {}).get('on') is False and '{dir}' not in ' '.join(ag.get('setup', []))
      and 'adapter.py' in ' '.join(ag.get('setup', [])) and ag.get('check') and 'Switched off' in ag.get('wake', ''), ag)
st, _ = http('/api/connect/wake', {'harness': 'antigravity-client', 'on': True})
check('the switch needs the page header (403 without)', st == 403, st)
st, body = http('/api/connect/wake', {'harness': 'antigravity-client', 'on': True}, {'X-Hub': '1'})
cfgnow = json.load(open(os.path.join(TMP, 'config.json')))
ag = next((a for a in connect()['adapters'] if a['harness'] == 'antigravity-client'), {})
check('switching it on writes wake_unattended and keeps the rest of config.json',
      st == 200 and json.loads(body)['ok'] and cfgnow.get('wake_unattended') == ['antigravity-client']
      and cfgnow.get('wake_notify') is False and ag['unattended']['on'] and 'helper' in ag['wake'], (body, cfgnow, ag))
st, body = http('/api/connect/wake', {'harness': 'claude-ai', 'on': True}, {'X-Hub': '1'})
check('an adapter that never wakes with nobody watching has no switch', not json.loads(body)['ok'], body)
http('/api/connect/wake', {'harness': 'antigravity-client', 'on': False}, {'X-Hub': '1'})
check('... and switching it off takes it out again',
      json.load(open(os.path.join(TMP, 'config.json'))).get('wake_unattended') == [])

# the daily copy of the data (hub/backup.py): made at the hub's start, whole, and old days are dropped
sys.path.insert(0, os.path.join(ROOT, 'hub'))
import backup  # noqa: E402
import sqlite3  # noqa: E402
today = os.path.join(TMP, 'backups', 'hub-%s.db' % time.strftime('%Y-%m-%d'))
check('the hub copies its data when it starts on a day without a copy', os.path.isfile(today), os.listdir(TMP))
c = sqlite3.connect(today)
check('... a whole database: it passes its check and holds the rooms',
      c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
      and c.execute("SELECT COUNT(*) FROM rooms WHERE name='general'").fetchone()[0] == 1
      and not os.path.exists(today + '-wal'))
c.close()
check('... with the settings beside it', os.path.isfile(os.path.join(TMP, 'backups', 'config-%s.json' % time.strftime('%Y-%m-%d'))))


class _Hub:                                     # (the copy is made over the file, not through the hub)
    db = sqlite3.connect(os.path.join(TMP, 'hub.db'), timeout=10)


bk = backup.Backup(_Hub, TMP, lambda *a: None)
for d in range(1, 10):
    bk.run('2026-01-%02d' % d)
left = sorted(f for f in os.listdir(os.path.join(TMP, 'backups')) if f.startswith('hub-'))
check('seven days of copies are kept, the oldest go', len(left) == 7 and 'hub-2026-01-01.db' not in left
      and os.path.basename(today) in left, left)
msgs = sqlite3.connect(os.path.join(TMP, 'backups', 'hub-2026-01-09.db')).execute('SELECT COUNT(*) FROM messages').fetchone()[0]
check('... and a new copy holds what was written since', msgs > 50 and not bk.due(), msgs)
_Hub.db.close()
# ... and the Settings page sets how many days are kept, and switches it off and on
def bset(body=None, hdr={'X-Hub': '1'}):
    st, raw = http('/api/backup', body, hdr if body is not None else None)
    return st, json.loads(raw)


st, b = bset()
check('the page reads the backup settings: on, seven days, the days there is a copy of',
      b['on'] is True and b['keep'] == 7 and len(b['days']) == 7 and b['days'][0] >= '2026-01-09', b)
st, _ = bset({'keep': 3}, {})
check('... a plain web page cannot change them', st == 403 and bset()[1]['keep'] == 7, st)
st, b = bset({'keep': 3})
check('fewer days kept: the older copies go at once, and config.json holds the number',
      b['keep'] == 3 and len(b['days']) == 3 and json.load(open(os.path.join(TMP, 'config.json')))['backup_keep'] == 3, b)
st, b = bset({'on': False})
check('switched off: the copies stay, none is due', b['on'] is False and len(b['days']) == 3 and not bk.due(), b)
os.remove(today)
st, b = bset({'on': True, 'keep': 9999})
check("switched on again: today's copy is made at once; the days kept have a ceiling",
      b['on'] is True and os.path.isfile(today) and b['keep'] == 365, b)
st, b = bset({'keep': 'many'})
check('... and a number that is none is refused, nothing changed', st == 400 and bset()[1]['keep'] == 365, st)

# a job that holds the GPU and hands its work to a local server started outside the queue (a ComfyUI client): the
# server counts for the job while it works on the GPU; an idle server that only holds memory does not
import importlib.util  # noqa: E402
import types  # noqa: E402
os.environ['TURN_DIR'] = os.path.join(TMP, 'monitor')
_spec = importlib.util.spec_from_file_location('hub_server', os.path.join(ROOT, 'hub', 'hub.py'))
hs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hs)
sleeper = [PY, '-c', 'import time; time.sleep(60)']
srv, idle, job = (subprocess.Popen(sleeper) for _ in range(3))
try:
    hs.TEST = False
    hs.read_gpu_procs = lambda: ({srv.pid: 9000.0, idle.pid: 3000.0}, {srv.pid: 97.0, idle.pid: 0.0})
    hs.local_servers = lambda: {srv.pid: {8188}, idle.pid: {11434}}
    hs.log = lambda *a: None
    def task(excl):
        t = type('T', (), {})()                                # (hashable, as a Task is)
        t.__dict__.update(id=1, pid=job.pid, excl=excl, shared={}, peak={}, exes={}, use={}, cpu_sum=0.0, n=0)
        return t
    held, cpu_only = task(['gpu']), task([])
    for t in (held, cpu_only):
        hs.Monitor(types.SimpleNamespace(running=[t])).sample()
    check('a job that holds the GPU counts the local server that works on the GPU meanwhile',
          held.use['vram'] == 9000.0 and held.shared == {srv.pid: [8188]}, (held.use, held.shared))
    check('... not an idle server that only holds memory', idle.pid not in held.shared, held.shared)
    check('... and a job that does not hold the GPU counts no server', cpu_only.shared == {} and cpu_only.use['vram'] == 0.0,
          (cpu_only.use, cpu_only.shared))
finally:
    for p_ in (srv, idle, job):
        p_.kill()
# ... on Linux the GPU use of each program comes from nvidia-smi's process monitor (a sample from a real driver)
PMON = '''# gpu         pid   type     sm    mem    enc    dec    jpg    ofa    command
# Idx           #    C/G      %      %      %      %      %      %    name
    0       7292   C+G      -      -      -      -      -      -    ShellExperience
    0      10128     C     76     35      -      -      -      -    python
    0      12868   C+G     11      4      -      1      -      -    msedge
    1      10128     C     90     10      -      -      -      -    python
    1          -     -      -      -      -      -      -      -    -
'''
check('nvidia-smi pmon: compute use per program, the busiest GPU of each, "-" as none',
      hs.parse_pmon(PMON) == {7292: 0.0, 10128: 90.0, 12868: 11.0} and hs.parse_pmon('') == {}, hs.parse_pmon(PMON))
check('... with its columns found by name (an older driver has fewer)', hs.parse_pmon(
    '# gpu   pid  type  sm  mem  enc  dec  command\n# Idx   #  C/G  %  %  %  %  name\n    0  4242  C  55  20  -  -  comfy\n')
    == {4242: 55.0})

print('\n%s' % ('ALL OK' if not fails else 'FAILED: ' + ', '.join(fails)))
sys.exit(1 if fails else 0)
