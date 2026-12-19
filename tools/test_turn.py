#!/usr/bin/env python
"""test_turn.py - the hub's queue rules, against a throwaway hub on a test port with a pretend machine (8 cores,
16 GB RAM, 8 GB VRAM; no game, no kills by name).

    python tools/test_turn.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TURN = os.path.join(HERE, 'turn.py')
TMP = tempfile.mkdtemp(prefix='turntest')
OUT = os.path.join(TMP, 'order.txt')
BASE = dict(os.environ, TURN_TEST='1', TURN_PORT='47955', TURN_DIR=TMP, HUB_FAKE_SYS='8,16000,8000')
BASE.pop('TEARDOWN_TURN', None)
PY = sys.executable
fails = []


def check(name, ok, detail=''):
    print(('ok    ' if ok else 'FAIL  ') + name + (' - ' + str(detail) if detail and not ok else ''), flush=True)
    if not ok:
        fails.append(name)


def job(agent, secs, mark=None, minutes=None, opts=()):
    """Start `turn.py run` as the agent: a command that appends "<mark>" when it starts and "<mark>." when it ends."""
    m = mark or agent
    code = ("import time;f=r'%s';open(f,'a').write('%s\\n');time.sleep(%s);open(f,'a').write('%s.\\n')"
            % (OUT, m, secs, m))
    args = ([PY, TURN, 'run'] + (['--minutes', str(minutes)] if minutes else []) + list(opts)
            + ['--', PY, '-c', code])
    return subprocess.Popen(args, env=dict(BASE, CLAUDE_CODE_SESSION_ID=agent), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def events():
    return open(OUT).read().split() if os.path.exists(OUT) else []


def order():
    return [e for e in events() if not e.endswith('.')]


def reset():
    if os.path.exists(OUT):
        os.remove(OUT)


def status():
    return subprocess.run([PY, TURN, 'status'], env=BASE, capture_output=True, text=True).stdout


job('warmup', 0).wait(60)                 # (starts the hub)
reset()

# 1. game tests (the default): one at a time, first come first served between agents with no history
a = job('A', 2); time.sleep(0.8)
b = job('B', 1); time.sleep(0.3)
c = job('C', 1)
codes = [p.wait(60) for p in (a, b, c)]
check('three game tests run one after another in arrival order', events() == ['A', 'A.', 'B', 'B.', 'C', 'C.'],
      events())
check('all exit 0', codes == [0, 0, 0], codes)

# 2. one ticket per agent
reset()
a = job('A', 3); time.sleep(0.8)
a2 = job('A', 1, mark='A2')
out = a2.communicate(timeout=30)[0]
check('a second request of the same agent is refused', a2.returncode == 2 and 'already has a ticket' in out, out)
a.wait(60)
check('the refused command never ran', order() == ['A'], order())

# 3. the agent that used less goes first, whoever came first (A has used turns above; D none)
reset()
c = job('C', 3); time.sleep(0.8)
a = job('A', 1); time.sleep(0.5)
d = job('D', 1)
[p.wait(60) for p in (c, a, d)]
check('the waiter with less recent use goes first', order() == ['C', 'D', 'A'], order())

# 4. the time cap kills the command
reset()
e = job('E', 60, minutes=0.05)
t0 = time.time()
out = e.communicate(timeout=60)[0]
check('a command past its cap is killed (exit 3)', e.returncode == 3 and time.time() - t0 < 20, (e.returncode, out))

# 5. a wrapper that dies frees the turn, and the hub kills the command it left behind
reset()
f = job('F', 60); time.sleep(1.5)
g = job('G', 1); time.sleep(0.5)
subprocess.run(['taskkill', '/F', '/PID', str(f.pid)], capture_output=True) if os.name == 'nt' else f.kill()
check('the next agent runs after the holder died', g.wait(30) == 0 and order() == ['F', 'G'], order())
left = subprocess.run(['wmic', 'process', 'where', "CommandLine like '%time.sleep(60)%' and name like 'python%'",
                       'get', 'ProcessId'], capture_output=True, text=True).stdout
check('the dead wrapper\'s command was killed', not any(x.strip().isdigit() for x in left.split()), left)

# 6. an old-style .testlock holds game tests back; the wrapper writes one while a game test runs
reset()
lock = os.path.join(TMP, '.testlock')
open(lock, 'w').write('old runner\n')
h = job('H', 2); time.sleep(2.5)
check('no game test while an old-style .testlock exists', order() == [], order())
free = job('I', 0, opts=['--excl', 'none'])
check('a task that needs no game still runs then', free.wait(20) == 0 and order() == ['I'], order())
os.remove(lock)
t0 = time.time()
while 'H' not in order() and time.time() - t0 < 15:
    time.sleep(0.2)
time.sleep(0.5)
held = os.path.exists(lock) and open(lock).read().startswith('turn ')
check('the game test starts once it is gone and writes .testlock itself', 'H' in order() and held, (order(), held))
check('that command exits 0', h.wait(30) == 0)
check('.testlock is removed when the turn ends', not os.path.exists(lock))

# 7. tasks without exclusive resources run at the same time when they fit (pretend machine: 16 GB RAM)
reset()
p = job('P', 3, opts=['--excl', 'none', '--cpu', '2', '--ram', '2'])
q = job('Q', 3, opts=['--excl', 'none', '--cpu', '2', '--ram', '2'])
[x.wait(60) for x in (p, q)]
ev = events()
check('two small tasks overlap', ev.index('P.') > ev.index('Q') and ev.index('Q.') > ev.index('P'), ev)

# 8. ... and wait when they don't: 10 GB + 10 GB does not fit in 16, 10 + 2 does
reset()
r = job('R', 4, opts=['--excl', 'none', '--ram', '10']); time.sleep(1.0)
s = job('S', 1, opts=['--excl', 'none', '--ram', '10']); time.sleep(0.3)
t = job('T', 1, opts=['--excl', 'none', '--ram', '2'])
time.sleep(1.5)
st = status()
[x.wait(60) for x in (r, s, t)]
ev = events()
check('the task that does not fit waits for room', ev.index('S') > ev.index('R.'), ev)
check('the small one behind it runs meanwhile', ev.index('T') < ev.index('R.'), ev)
check('status says why it waits', 'GB RAM' in st and 'free' in st, st)

# 9. a named exclusive resource: two tasks that hold "port8000" never overlap, a third beside them does
reset()
u = job('U', 2, opts=['--excl', 'port8000']); time.sleep(0.8)
v = job('V', 1, opts=['--excl', 'port8000'])
w = job('W', 1, opts=['--excl', 'none'])
[x.wait(60) for x in (u, v, w)]
ev = events()
check('tasks sharing an exclusive resource take turns', ev.index('V') > ev.index('U.'), ev)
check('a task that does not need it runs beside them', ev.index('W') < ev.index('U.'), ev)

# 10. the hub measures a run and remembers what its kind took
reset()
code = "import time;x=bytearray(300*1024*1024);time.sleep(9)"
k = subprocess.Popen([PY, TURN, 'run', '--excl', 'none', '--kind', 'probe', '--', PY, '-c', code],
                     env=dict(BASE, CLAUDE_CODE_SESSION_ID='K'), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
k.wait(60)
sys.path.insert(0, HERE)
os.environ.update(TURN_PORT='47955')
import turn  # noqa: E402
turn.PORT = 47955
st = turn.ask({'op': 'status'})
kinds = {x['kind']: x for x in st['kinds']}
check('a measured kind is remembered with its RAM', 'probe' in kinds and kinds['probe']['est'].get('ram', 0) > 300,
      kinds.get('probe'))
g = subprocess.run([PY, TURN, 'run', '--excl', 'gpu', '--kind', 'probe', '--', PY, '-c', 'import time;time.sleep(9)'],
                   env=dict(BASE, CLAUDE_CODE_SESSION_ID='K'), capture_output=True, timeout=60)
kinds = {x['kind']: x for x in turn.ask({'op': 'status'})['kinds']}
check('a job that holds the GPU is filed as its own kind, apart from a CPU-only job of the same name',
      'probe+gpu' in kinds and kinds['probe+gpu']['est'].get('ram', 999) < 100 and kinds['probe']['est'].get('ram', 0) > 300, kinds)
import json as _json, urllib.request as _ur, urllib.parse as _up  # noqa: E401,E402
hist = _json.loads(_ur.urlopen('http://127.0.0.1:47956/api/state', timeout=5).read())['history']
exe = next((x.get('exe') for x in hist if x['kind'] == 'probe'), '')
check('the task remembers the program that did the work', os.path.basename(exe).lower().startswith('python'), exe)
if os.name == 'nt':
    png = _ur.urlopen('http://127.0.0.1:47956/api/exeicon?exe=' + _up.quote(exe), timeout=30).read()
    check('the window gets that program\'s icon', png[:4] == b'\x89PNG', png[:16])
try:
    _ur.urlopen('http://127.0.0.1:47956/api/exeicon?exe=' + _up.quote(r'C:\Windows\notepad.exe'), timeout=10)
    check('no icon for a program no task ran', False)
except Exception as e:
    check('no icon for a program no task ran', '404' in str(e), e)
check('status answers', 'running: nobody' in status())

# stop the test hub
log = open(os.path.join(TMP, 'hub.log')).read()
pid = log.split('pid ')[1].split()[0].strip(',')
subprocess.run(['taskkill', '/F', '/PID', pid], capture_output=True)
print('\n%s' % ('ALL OK' if not fails else 'FAILED: ' + ', '.join(fails)))
sys.exit(1 if fails else 0)
