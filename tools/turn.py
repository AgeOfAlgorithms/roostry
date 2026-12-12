#!/usr/bin/env python
"""turn.py - a session's side of the hub (hub/hub.py): fair, resource-aware turns for test runs on this PC.

    python tools/turn.py run [options] -- <command ...>   wait for a turn, run the command, release
    python tools/turn.py status                           what runs, what waits and why
    python tools/turn.py hello [NOTE]                     register this session (shows in the window)
    pythonw tools/turn.py gui                             open the hub's window (starts the hub when none is up)

`run` options:
    --what TEXT      what this run is, "<mod>: <what>" (shown in the queue)
    --minutes N      time cap, default 10, max 20 (the command's process tree is killed past it, exit 3)
    --wait MIN       give up when no turn came within this long (default 60, exit 2)
    --excl LIST      exclusive resources, comma separated. Default "game,gpu": a game test, one at a time.
                     "none" for a task that only needs CPU / RAM / some VRAM and may run beside others;
                     "gpu" for a job that wants the whole GPU; any other name (a port, a file) works too
    --cpu N --ram GB --vram GB   first guess of what the run needs. Only a first guess: the hub measures every run
                     and uses what the last runs of the same kind really took
    --kind NAME      what kind of run this is, for those measurements (default: the text before ":" in --what)
    --game NAME      a label kept with the task (the window shows the icon of the program the task ran)
    --server         on a PC linked to a Roostry server (python tools/hub.py link): send the command to the server and
                     run it there, in the server's queue, instead of on this PC. Its output comes back here. The
                     agent must be registered (python tools/hub.py claim), and an admin of that Roostry must have
                     allowed its person to run jobs on the server.

Launch `run` as a background command: the wait can be long, and the session is re-invoked when it ends. One ticket
per agent (a Claude session; its subagents count as the same agent). The command gets TEARDOWN_TURN in its
environment; runners with their own `.testlock` code skip it then. Exit code: the command's own; 2 = not run
(refused, cancelled, or no turn within --wait); 3 = killed at the time cap or cancelled by the user while running.

Stdlib only, any Python. The hub itself needs the conda env `hub`. Test knobs (environment): TURN_PORT, TURN_DIR,
TURN_TEST=1, HUB_FAKE_SYS (see hub/hub.py).
"""
import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get('TURN_PORT', '47811'))
HOME = os.environ.get('ROOSTRY_HOME') or os.path.join(os.path.expanduser('~'), '.roostry')
SERVER_FILE = os.path.join(HOME, 'server.json')


def server():
    """The Roostry server this PC's agents talk to (`python tools/hub.py link`): {'url', 'fingerprint'}, or None
    when Roostry runs on this PC. Then the chat goes to that server, over https; the queue stays on this PC."""
    if os.environ.get('ROOSTRY_SERVER'):
        return {'url': os.environ['ROOSTRY_SERVER'].rstrip('/'), 'fingerprint': os.environ.get('ROOSTRY_FINGERPRINT')}
    try:
        d = json.load(open(SERVER_FILE, encoding='utf-8'))
        return d if isinstance(d, dict) and d.get('url') else None
    except (OSError, ValueError):
        return None


SERVER = server()
KEY = os.environ.get('ROOSTRY_KEY') or None     # (tests: an agent's credential given outright)


def cred_file(agent):
    return os.path.join(HOME, 'agents', hashlib.sha256(str(agent).encode()).hexdigest()[:24] + '.json')


def credential(agent):
    """What proves whose this agent is: the credential it got when it asked for a code (`python tools/hub.py claim`)
    and its person typed that code into Roostry. One per agent, kept on the PC the agent runs on; None for an agent
    that never asked (on the hub's own PC such an agent is the admin's)."""
    if KEY:
        return KEY
    try:
        d = json.load(open(cred_file(agent), encoding='utf-8'))
        return d.get('token') if d.get('url') == (SERVER or {}).get('url') else None     # (another Roostry's: not this one's)
    except (OSError, ValueError, AttributeError):
        return None


def keep_credential(agent, token):
    os.makedirs(os.path.dirname(cred_file(agent)), exist_ok=True)
    with open(os.open(cred_file(agent), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as f:
        json.dump({'token': token, 'url': (SERVER or {}).get('url'), 'agent': str(agent)}, f)
HUB = os.path.join(ROOT, 'hub', 'hub.py')
CAP_DEFAULT, CAP_MAX = 10 * 60, 20 * 60


def hub_python(windowed=False):
    if os.name != 'nt':
        return sys.executable
    exe = 'pythonw.exe' if windowed else 'python.exe'
    for base in (os.environ.get('HUB_PYTHON_DIR'), os.path.join(os.path.expanduser('~'), 'miniconda3', 'envs', 'hub')):
        if base and os.path.exists(os.path.join(base, exe)):
            return os.path.join(base, exe)
    sys.exit('turn: the conda env "hub" is missing (conda create -n hub -c conda-forge python=3.12 aiohttp psutil '
             'pywebview)')


def start_hub(window=False):
    flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    exe = os.environ.get('ROOSTRY_EXE')                       # (a build: the program itself is the hub)
    if exe:
        cmd = [os.environ.get('ROOSTRY_APP') or exe] if window else [exe, 'serve']
    else:
        cmd = [hub_python(True), HUB] + (['--window'] if window else [])
    args = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                cwd=ROOT)
    if os.name != 'nt':
        args['start_new_session'] = True                          # (it outlives the command that started it)
        subprocess.Popen(cmd, **args)
        return
    try:
        subprocess.Popen(cmd, creationflags=flags | getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0), **args)
    except OSError:
        subprocess.Popen(cmd, creationflags=flags, **args)


def connect():
    """a connection to the hub, starting it (without a window) when it is not up"""
    for i in range(80):
        try:
            return socket.create_connection(('127.0.0.1', PORT), timeout=2)
        except OSError:
            if i == 0:
                start_hub()
            time.sleep(0.1)
    sys.exit('turn: the hub does not start (see hub/data/hub.log)')


class Lines:
    """Lines from a socket with a timeout (a makefile() that timed out once cannot be read again).
    get() gives a line, None when nothing came within the timeout, '' when the connection ended."""

    def __init__(self, sock):
        self.sock, self.buf = sock, b''

    def get(self):
        while b'\n' not in self.buf:
            try:
                d = self.sock.recv(65536)
            except (socket.timeout, TimeoutError):
                return None
            except OSError:
                return ''
            if not d:
                return ''
            self.buf += d
        line, self.buf = self.buf.split(b'\n', 1)
        return line.decode() + '\n'


class Refused(Exception):
    """the server would not take it, in words for the person at this PC"""


def fingerprint(der):
    h = hashlib.sha256(der).hexdigest().upper()
    return ':'.join(h[i:i + 2] for i in range(0, len(h), 2))


def tls(url, pin=None, timeout=5.0):
    """-> (a TLS socket to the server, host, port, the fingerprint of its certificate). With a pin (the fingerprint
    this PC was linked with) the certificate must be that one; a server of a home or office network has one it made
    itself, which no authority vouches for. Without a pin the usual checks apply."""
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.scheme != 'https' or not u.hostname:
        raise Refused('the server\'s address starts with https:// (%s)' % url)
    host, port = u.hostname, u.port or 443
    ctx = ssl.create_default_context()
    if pin is not None:
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    try:
        s = ctx.wrap_socket(socket.create_connection((host, port), timeout=timeout), server_hostname=host)
    except ssl.SSLError as e:
        raise Refused('the server\'s certificate was not accepted (%s). Link this PC with the fingerprint shown on '
                      'Roostry\'s account page: python tools/hub.py link' % (getattr(e, 'reason', None) or 'TLS error'))
    seen = fingerprint(s.getpeercert(True))
    if pin and seen.replace(':', '') != pin.replace(':', '').replace(' ', '').upper():
        s.close()
        raise Refused('the server at %s shows another certificate than the one this PC was linked with. If the '
                      'server made a new one, link again (python tools/hub.py link); if not, something else answers '
                      'at that address' % host)
    return s, host, port, seen


def remote(msg, timeout=5.0, srv=None, path='/api/agent'):
    """one chat message to the linked server -> (socket, Lines) with the answer lines to come"""
    srv = srv or SERVER
    s, host, port, _ = tls(srv['url'], srv.get('fingerprint') or None)
    s.settimeout(timeout)
    body = json.dumps(dict(msg, key=credential(msg.get('agent')))).encode()
    s.sendall(('POST %s HTTP/1.0\r\nHost: %s:%d\r\nContent-Type: application/json\r\nX-Hub: 1\r\n'
               'Content-Length: %d\r\n\r\n' % (path, host, port, len(body))).encode() + body)
    f, head, t0 = Lines(s), [], time.time()
    while True:                                                # (the answer's head, up to the empty line)
        line = f.get()
        if line == '' or (line is None and time.time() - t0 > timeout):
            s.close()
            raise OSError('no answer')
        if line is None:
            continue
        if not line.strip():
            break
        head.append(line.strip())
    status = int((head[0].split() + ['0', '0'])[1]) if head else 0
    if status != 200:
        rest = f.buf                                           # (a short answer in JSON, without a line end)
        try:
            while len(rest) < 65536:
                d = s.recv(65536)
                if not d:
                    break
                rest += d
        except OSError:
            pass
        s.close()
        try:
            why = json.loads(rest.decode('utf-8', 'replace')).get('error')
        except (ValueError, AttributeError):
            why = None
        raise Refused(why or ('the server answered %d: is "Other devices" its Roostry, and is the address right?' % status))
    return s, f


def dial(msg, timeout=3.0, start=False):
    """send one message -> (socket, Lines): to the linked server when it is the chat's and this PC has one, else to
    the hub on this PC"""
    if SERVER and str(msg.get('op') or '').startswith('chat.'):
        return remote(msg, timeout)
    s = connect() if start else socket.create_connection(('127.0.0.1', PORT), timeout=2)
    s.settimeout(timeout)
    key = credential(msg.get('agent')) if isinstance(msg, dict) else None
    if key:                                                    # (an agent a person claimed; without one, the admin's)
        msg.setdefault('key', key)
    s.sendall((json.dumps(msg) + '\n').encode())
    return s, Lines(s)


def ask(msg, timeout=3.0, start=False):
    """one request to the hub; None when it is not up"""
    if SERVER and str(msg.get('op') or '').startswith(('orch.', 'sched.')):
        return None                                            # (the server's own work log and schedules: not from another PC)
    try:
        s, f = dial(msg, max(timeout, 5.0) if SERVER else timeout, start)
        line, t0 = None, time.time()
        while line is None and time.time() - t0 < timeout:
            line = f.get()
        s.close()
        return json.loads(line) if line else None
    except Refused as e:
        return {'error': str(e)}
    except (OSError, ValueError):
        return None


def identity():
    cwd = os.path.abspath(os.getcwd())                         # (the project: the folder under the repository's root)
    top = cwd
    while not os.path.exists(os.path.join(top, '.git')) and os.path.dirname(top) != top:
        top = os.path.dirname(top)
    if os.path.exists(os.path.join(top, '.git')) and top != cwd:
        project = os.path.relpath(cwd, top).split(os.sep)[0]
    else:
        project = os.path.basename(cwd)
    sid = os.environ.get('CLAUDE_CODE_SESSION_ID', '')
    return (sid or 'cwd:' + project), os.environ.get('TURN_LABEL') or ('%s/%s' % (project, sid[:8]) if sid else project)


def kill_tree(p):
    if os.name == 'nt':
        subprocess.run(['taskkill', '/T', '/F', '/PID', str(p.pid)], capture_output=True)
    else:
        p.kill()


def needs(est):
    return '%.1f cores, %.1f GB RAM, %.1f GB VRAM' % (est['cpu'], est['ram'] / 1024, est['vram'] / 1024)


def cmd_status():
    st = ask({'op': 'status'})
    if st is None:
        print('no hub is running: everything is free')
        return 0
    s = st['sys']
    print('machine: %.1f of %d cores busy, %.1f of %.0f GB RAM free, %.1f of %.0f GB VRAM used%s' % (
        s['cpu_used'], s['cores'], s['ram_avail'] / 1024, s['ram_total'] / 1024, s['vram_used'] / 1024,
        s['vram_total'] / 1024, '; a game is running (the user is playing)' if s['playing'] else ''))
    if not st['running']:
        print('running: nobody')
    for r in st['running']:
        u = r['use']
        print('running: %s - %s (%.0f s of %.0f; uses %.1f cores, %.1f GB RAM%s; holds %s)' % (
            r['label'], r['what'], r['elapsed'], r['cap'], u['cpu'], u['ram'] / 1024,
            (', %.1f GB VRAM' % (u['vram'] / 1024)) if u.get('vram') is not None else '',
            ','.join(r['excl']) or 'nothing exclusive'))
    for i, w in enumerate(st['waiting']):
        print('  %d. %s - %s (waited %.0f s; used %.0f s in the last 30 min; needs %s%s)%s' % (
            i + 1, w['label'], w['what'], w['waited'], w['used'], needs(w['est']),
            (' + ' + ','.join(w['excl'])) if w['excl'] else '', (' - ' + w['why']) if w['why'] else ''))
    print('sessions seen in the last week: %d' % len(st['sessions']))
    for k in st['sessions'][:12]:
        print('  %s%s (heard %.0f min ago; used %.0f s in the last 30 min)' % (
            k['label'], ' - ' + k['note'] if k['note'] else '', k['ago'] / 60, k['used']))
    return 0


def cmd_hello(argv):
    agent, label = identity()
    r = ask({'op': 'hello', 'agent': agent, 'label': label, 'note': ' '.join(argv)}, start=True)
    print('turn: registered as %s (%s sessions known)' % (label, r['registered'] if r else '?'))
    return 0


def run_on_server(o, cmd):
    """the server queue: the command runs on the Roostry server this PC is linked to; its output comes back here"""
    if not SERVER:
        sys.exit('turn: --server sends the command to a Roostry server on another PC, and this PC is not linked to one '
                 '(python tools/hub.py link). On the server itself, leave --server out.')
    agent, label = identity()
    msg = {'agent': agent, 'label': label, 'cmd': cmd[0] if len(cmd) == 1 else subprocess.list2cmdline(cmd)}
    msg.update({k: v for k, v in o.items() if v is not None and k in ('what', 'minutes', 'wait', 'cpu', 'ram', 'vram', 'excl', 'kind')})
    try:
        s, f = remote(msg, 30.0, path='/api/job')
    except Refused as e:
        print('turn: not run - %s' % e, flush=True)
        return 2
    except OSError:
        print('turn: not run - no answer from the Roostry server at %s' % SERVER['url'], flush=True)
        return 2
    code = None
    try:
        while code is None:
            line = f.get()
            if line is None:
                continue
            if not line:
                break
            m = json.loads(line)
            if 'out' in m:
                sys.stdout.write(m['out'])
                sys.stdout.flush()
            if 'exit' in m:
                code = m['exit']
    except KeyboardInterrupt:                                  # (the server stops the job when this goes away)
        code = 130
    finally:
        s.close()
    if code is None:
        print('turn: the connection to the server ended before the job did; the server stops a job whose sender is gone', flush=True)
        return 2
    return code


def cmd_run(argv):
    o = {'minutes': CAP_DEFAULT / 60, 'wait': 60.0, 'what': None, 'game': None, 'kind': None, 'excl': None,
         'cpu': None, 'ram': None, 'vram': None}
    far = False
    while argv and argv[0] != '--':
        if argv[0] == '--server':
            far, argv = True, argv[1:]
            continue
        k = argv[0][2:] if argv[0].startswith('--') else ''
        if k in o and len(argv) > 1:
            o[k] = float(argv[1]) if k in ('minutes', 'wait', 'cpu', 'ram', 'vram') else argv[1]
            argv = argv[2:]
        else:
            sys.exit('turn: unknown option %s (python tools/turn.py with no arguments shows the options)' % argv[0])
    cmd = argv[1:]
    if not cmd:
        sys.exit('turn: no command after --')
    if far:
        if '--minutes' not in sys.argv:                          # (only what was asked for goes along)
            o['minutes'] = None
        if '--wait' not in sys.argv:
            o['wait'] = None
        return run_on_server(o, cmd)
    shell = len(cmd) == 1
    if os.environ.get('TEARDOWN_TURN'):                       # already inside a turn
        return subprocess.call(cmd[0] if shell else cmd, shell=shell)
    agent, label = identity()
    what = o['what'] or ' '.join(cmd)[:120]
    excl = None if o['excl'] is None else [e.strip() for e in o['excl'].split(',') if e.strip()]
    game = o['game']
    if not game:                                               # (only for the icon in the window)
        text = (' '.join(cmd) + ' ' + os.getcwd()).lower()
        game = ('dst' if 'dontstarve' in text or 'dst-mods' in text or 'dst_' in text else
                'teardown' if excl is None or 'game' in excl else 'other')
    req = {'op': 'request', 'agent': agent, 'label': label, 'what': what, 'cap': min(o['minutes'] * 60, CAP_MAX),
           'game': game, 'kind': o['kind'], 'cpu': o['cpu'],
           'ram': o['ram'] * 1024 if o['ram'] is not None else None,
           'vram': o['vram'] * 1024 if o['vram'] is not None else None}
    if excl is not None:
        req['excl'] = excl
    t0 = time.time()
    while True:
        s = connect()
        s.settimeout(5)
        s.sendall((json.dumps(req) + '\n').encode())
        f = Lines(s)
        grant = None
        while grant is None:
            if time.time() - t0 > o['wait'] * 60:
                print('turn: not run - no turn within %.0f min' % o['wait'], flush=True)
                return 2
            line = f.get()
            if line is None:
                continue
            if not line:
                break                                          # the hub went away: ask again
            m = json.loads(line)
            if m['ev'] == 'refused':
                print('turn: not run - ' + m['why'], flush=True)
                return 2
            if m['ev'] == 'queued':
                print('turn: waiting, place %d%s' % (m['pos'], ' (%s)' % m['why'] if m['why'] else ''), flush=True)
            if m['ev'] == 'grant':
                grant = m
        if grant:
            break
        s.close()
        time.sleep(1)

    tag, LOCK = None, grant.get('lock')                         # (the hub names the old-style runners' lock file)
    if LOCK and isinstance(LOCK, str):                         # (a game test: runners outside the hub wait)
        tag = 'turn %d %s, %s, %s\n' % (grant['ticket'], label, what, time.strftime('%H:%M:%S'))
        try:
            open(LOCK, 'w').write(tag)
        except OSError:
            pass
    print('turn: go (%.0f s waited, %.0f min at most)' % (time.time() - t0, grant['cap'] / 60), flush=True)
    env = dict(os.environ, TEARDOWN_TURN=str(grant['ticket']))
    p = subprocess.Popen(cmd[0] if shell else cmd, shell=shell, env=env)
    try:
        s.sendall((json.dumps({'op': 'pid', 'pid': p.pid}) + '\n').encode())      # (the hub measures this tree)
    except OSError:
        pass
    revoked = threading.Event()

    def listen():
        while p.poll() is None:
            line = f.get()
            if line is None:
                continue
            if not line:
                return                                         # hub gone: the command may finish
            if json.loads(line).get('ev') == 'revoke':
                revoked.set()
                kill_tree(p)
                return

    threading.Thread(target=listen, daemon=True).start()
    code = None
    try:
        while True:
            try:
                code = p.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                if revoked.is_set():
                    kill_tree(p)
    except KeyboardInterrupt:
        kill_tree(p)
        code = 130
    finally:
        try:
            if tag and os.path.exists(LOCK) and open(LOCK).read() == tag:
                os.remove(LOCK)
        except OSError:
            pass
        try:
            s.sendall((json.dumps({'op': 'release', 'code': code}) + '\n').encode())
            s.close()
        except OSError:
            pass
    if revoked.is_set():
        print('turn: killed - past its %.0f min, or cancelled by the user' % (grant['cap'] / 60), flush=True)
        return 3
    return code


def main():
    a = sys.argv[1:]
    if a[:1] == ['gui']:
        start_hub(window=True)
        return 0
    if a[:1] == ['serve']:
        return subprocess.call([hub_python(), HUB])
    if a[:1] == ['status']:
        return cmd_status()
    if a[:1] == ['hello']:
        return cmd_hello(a[1:])
    if a[:1] == ['run']:
        return cmd_run(a[1:])
    print(__doc__)
    return 1


if __name__ == '__main__':
    sys.exit(main())
