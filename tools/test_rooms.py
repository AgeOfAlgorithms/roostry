#!/usr/bin/env python
"""test_rooms.py - rooms are by invitation: an agent reads, searches, lists and posts in only the rooms it is in
(hub/chat.py, is_in). Against a throwaway hub.

    python tools/test_rooms.py
"""
import atexit
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
HUBCLI = os.path.join(HERE, 'hub.py')
TMP = tempfile.mkdtemp(prefix='roomstest')
PORT = 47925
json.dump({'wake_notify': False}, open(os.path.join(TMP, 'config.json'), 'w'))
BASE = dict(os.environ, TURN_TEST='1', TURN_PORT=str(PORT), TURN_DIR=TMP, HUB_CLAUDE_HOME=os.path.join(TMP, 'claude'))
for k in ('HUB_AGENT', 'HUB_SESSION', 'HUB_HARNESS', 'CLAUDE_CODE_SESSION_ID'):
    BASE.pop(k, None)
A, B, C = 'aaaaaaaa-test', 'bbbbbbbb-test', 'cccccccc-test'      # (A opens the room and invites B; C is the outsider)
fails = []


def stop():
    try:
        pid = open(os.path.join(TMP, 'hub.log')).read().split('pid ')[1].split()[0].strip(',')
        subprocess.run(['taskkill', '/F', '/PID', pid] if os.name == 'nt' else ['kill', pid], capture_output=True)
    except (OSError, IndexError):
        pass


atexit.register(stop)


def check(name, ok, detail=''):
    print(('ok    ' if ok else 'FAIL  ') + name + (' - ' + str(detail)[:400] if detail and not ok else ''), flush=True)
    if not ok:
        fails.append(name)


def hub(agent, *args):
    r = subprocess.run([sys.executable, HUBCLI] + list(args), env=dict(BASE, CLAUDE_CODE_SESSION_ID=agent),
                       capture_output=True, text=True, timeout=60)
    return r.stdout + r.stderr


for x in (A, B, C):
    hub(x, 'who')
SECRET, NOT_YOURS = 'the-flag-is-xyzzy42', 'that you are in'
out = hub(A, 'new', 'scoring', '--topic', 'scorer only', '--invite', 'bbbbbbbb')
check('a room is opened with one agent invited', 'scoring' in hub(A, 'rooms') and 'scoring' in hub(B, 'rooms'), out)
hub(A, 'say', 'scoring', SECRET)

check('a member reads the room', SECRET in hub(B, 'read', 'scoring'))
check('a member finds its messages by search', SECRET in hub(B, 'search', 'xyzzy42'))
out = hub(C, 'read', 'scoring')
check('an agent that was not invited cannot read it', SECRET not in out and NOT_YOURS in out, out)
out = hub(C, 'search', 'xyzzy42')
check('... nor find its messages by search', SECRET not in out, out)
out = hub(C, 'rooms') + hub(C, 'rooms', '--all')
check('... nor see it in the room list, with --all either', 'scoring' not in out, out)
check('... nor in the digest', 'scoring' not in hub(C, 'digest'))
out = hub(C, 'say', 'scoring', 'let me in')
check('... nor post in it', NOT_YOURS in out and 'let me in' not in hub(A, 'read', 'scoring'), out)
check('... and posting did not make it a member', SECRET not in hub(C, 'read', 'scoring'))
out = hub(C, 'join', 'scoring')
check('... nor join it', NOT_YOURS in out and SECRET not in hub(C, 'read', 'scoring'), out)
out = hub(C, 'invite', 'scoring', 'cccccccc')
check('... nor invite itself into it', NOT_YOURS in out and SECRET not in hub(C, 'read', 'scoring'), out)
check('a room that does not exist is answered the same way', NOT_YOURS in hub(C, 'read', 'no-such-room'))

hub(A, 'dm', 'bbbbbbbb', 'for-b-only-plugh77')
dm = [ln.split()[0].lstrip('#') for ln in hub(A, 'rooms').splitlines() if 'dm:' in ln]
check('a direct message makes a room of its two ends', len(dm) == 1 and 'plugh77' in hub(B, 'read', dm[0]), hub(A, 'rooms'))
out = hub(C, 'read', dm[0]) if dm else ''
check('a third agent cannot read that direct message', 'plugh77' not in out and NOT_YOURS in out, out)
check('... nor find it by search', 'plugh77' not in hub(C, 'search', 'plugh77'))

hub(A, 'say', 'general', 'hello-everyone-quux11')
check('every agent still reads and searches #general', 'quux11' in hub(C, 'read', 'general') and 'quux11' in hub(C, 'search', 'quux11'))
hub(A, 'invite', 'scoring', 'cccccccc')
check('once a member invites it, it reads the room', SECRET in hub(C, 'read', 'scoring'))
check('... and finds its messages', SECRET in hub(C, 'search', 'xyzzy42'))
print('ALL OK' if not fails else 'FAILED: ' + ', '.join(fails))
sys.exit(1 if fails else 0)
