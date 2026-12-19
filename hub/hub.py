#!/usr/bin/env python
"""hub.py - the hub: a fair, resource-aware queue for test runs on this PC (phase 1 of hub/PROJECT.md).

    pythonw hub/hub.py --window     the hub and its window (what the "Roostry" shortcut starts)
    python  hub/hub.py              the hub alone (what tools/turn.py starts when none is up; exits when idle)

Clients are tools/turn.py (`run`, `status`, `hello`): a line of JSON per message on 127.0.0.1:47811. The window and
any browser read http://127.0.0.1:47812 (the page, /api/state, /api/cancel).

A task is any command. It asks for an estimate (CPU cores, RAM, VRAM) and for named exclusive resources ("game",
"gpu", anything). Several tasks run at once when their exclusive resources don't clash and their estimates fit in
what the machine has free right now. The hub measures every task while it runs (its process tree, and the game
processes for a "game" task) and learns each task kind's real cost: sessions only give the first guess.

Needs the conda env `hub` (aiohttp, psutil, pywebview). No LLM calls anywhere in here.
Test knobs (environment): TURN_PORT (HTTP is +1), TURN_DIR (data, log, .testlock), TURN_TEST=1 (no game checks, no
kills by name), HUB_FAKE_SYS="cores,ram_mb,vram_mb" (a pretend machine: free = that minus the running estimates).
"""
import asyncio
import csv
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time

import psutil
from aiohttp import web

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chat import Chat, UNCLAIMED, UNCLAIMED_WAITING  # noqa: E402
from folders import Folders  # noqa: E402
from schedules import Sched  # noqa: E402
from orch import Orch  # noqa: E402
from wake import Wake  # noqa: E402
import exeicon  # noqa: E402
import adapters  # noqa: E402
import accounts  # noqa: E402
import network  # noqa: E402
import ami_server  # noqa: E402
import jobs  # noqa: E402
import backup  # noqa: E402

CLAUDE_HOME = os.environ.get('HUB_CLAUDE_HOME') or os.path.join(os.path.expanduser('~'), '.claude')   # (Claude Code's sessions, transcripts, skills)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TEST = os.environ.get('TURN_TEST') == '1'
PORT = int(os.environ.get('TURN_PORT', '47811'))
HTTP = PORT + 1
def _data_dir():
    """where the hub keeps its database and settings: hub/data from source; the user's data folder in a build"""
    if os.environ.get('TURN_DIR'):
        return os.environ['TURN_DIR']
    if not getattr(sys, 'frozen', False):
        return os.path.join(HERE, 'data')
    if os.name == 'nt':
        base, new, old = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'Roostry', 'ReadyRoom'
    else:
        base, new, old = (os.environ.get('XDG_DATA_HOME') or os.path.join(os.path.expanduser('~'), '.local', 'share'),
                          'roostry', 'ready-room')
    path = os.path.join(base, new)
    if not os.path.exists(path) and os.path.isdir(os.path.join(base, old)):   # (a build from before the rename,
        try:                                                                  #  2026-12-03: its data comes along)
            os.rename(os.path.join(base, old), path)
        except OSError:
            return os.path.join(base, old)
    return path


DATA = _data_dir()
os.environ.setdefault('ROOSTRY_HUB_CLI', os.path.join(ROOT, 'tools', 'hub.py'))   # (what adapters run as `hub.py`)
STARTED_AS = adapters.drop_identity()   # (an agent's connector may have started this hub: the hub is nobody's session)
os.makedirs(DATA, exist_ok=True)


def _config():
    try:
        return json.load(open(os.path.join(DATA, 'config.json'), encoding='utf-8'))
    except (OSError, ValueError):
        return {}


# the lock file of old-style test runners that do not go through the hub (`legacy_lock` in data/config.json):
# a fresh one holds game tests back, and a game test's wrapper writes it while it runs
LOCK = (os.path.join(os.environ['TURN_DIR'], '.testlock') if os.environ.get('TURN_DIR')
        else _config().get('legacy_lock') or os.path.join(DATA, '.testlock'))
LOGFILE = os.path.join(DATA, 'hub.log')
FAKE = [float(x) for x in os.environ['HUB_FAKE_SYS'].split(',')] if os.environ.get('HUB_FAKE_SYS') else None
WINDOW = '--window' in sys.argv

USE_WINDOW = 30 * 60      # usage older than this is forgotten (fairness)
CAP_DEFAULT = 10 * 60     # seconds per task
CAP_MAX = 20 * 60
MIN_CHARGE = 30           # a task costs at least this much usage
GRACE = 20                # after "revoke": seconds the wrapper has to kill its command
LOCK_STALE = 30 * 60      # an old-style .testlock older than this is ignored
IDLE_EXIT = 30 * 60       # a hub without a window exits after this long with nobody connected
HOLD = 180                # a task that waited this long for room holds back the ones behind it
MARGIN = {'cpu': 1.0, 'ram': 2000.0, 'vram': 1000.0}          # kept free (cores, MB, MB)
GAME_DEFAULT = {'cpu': 4.0, 'ram': 6000.0, 'vram': 4000.0}    # first guess for a task that holds "game"
OTHER_DEFAULT = {'cpu': 1.0, 'ram': 1000.0, 'vram': 0.0}
GAME_NAMES = ('teardown', 'dontstarve')                        # process name prefixes: the games
NOWIN = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

os.makedirs(DATA, exist_ok=True)
_logf = open(LOGFILE, 'a', buffering=1, encoding='utf-8')


def log(*a):
    line = time.strftime('%Y-%m-%d %H:%M:%S ') + ' '.join(str(x) for x in a)
    _logf.write(line + '\n')
    if sys.stdout:
        try:
            print(line, flush=True)
        except (OSError, ValueError):
            pass


# ------------------------------------------------------------------------------------------------------ measuring

def read_gpu():
    """(total MB, used MB, utilisation %) of the first GPU, or None"""
    try:
        out = subprocess.run(['nvidia-smi', '--query-gpu=memory.total,memory.used,utilization.gpu',
                              '--format=csv,noheader,nounits'], capture_output=True, text=True, creationflags=NOWIN,
                             timeout=6).stdout
        return [float(x) for x in out.strip().splitlines()[0].split(',')]
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def read_gpu_procs():
    """(pid -> dedicated GPU memory in MB, pid -> GPU use in % of its busiest engine), or (None, None).
    Windows: its own counters, nvidia-smi gives no per-process memory there. Linux: nvidia-smi's compute processes,
    and its process monitor (pmon) for the use; an NVIDIA GPU only"""
    if os.name != 'nt':
        try:
            out = subprocess.run(['nvidia-smi', '--query-compute-apps=pid,used_memory', '--format=csv,noheader,nounits'],
                                 capture_output=True, text=True, timeout=6).stdout
            mem = {int(p): float(m) for p, m in (l.split(',') for l in out.strip().splitlines() if ',' in l)}
        except (OSError, ValueError, subprocess.SubprocessError):
            return None, None
        try:
            busy = parse_pmon(subprocess.run(['nvidia-smi', 'pmon', '-c', '1', '-s', 'u'], capture_output=True,
                                             text=True, timeout=6).stdout)
        except (OSError, subprocess.SubprocessError):
            busy = {}
        return mem, busy
    try:
        out = subprocess.run(['typeperf', r'\GPU Process Memory(*)\Dedicated Usage',
                              r'\GPU Engine(*)\Utilization Percentage', '-sc', '1'],
                             capture_output=True, text=True, creationflags=NOWIN, timeout=12).stdout
    except (OSError, subprocess.SubprocessError):
        return None, None
    rows = list(csv.reader(l for l in out.splitlines() if l.startswith('"')))
    if len(rows) < 2:
        return None, None
    mem, busy = {}, {}
    for head, val in zip(rows[0][1:], rows[1][1:]):
        m = re.search(r'pid_(\d+)_', head)
        if m:
            pid = int(m.group(1))
            try:
                if 'GPU Engine' in head:
                    busy[pid] = max(busy.get(pid, 0.0), float(val))
                else:
                    mem[pid] = mem.get(pid, 0.0) + float(val) / 1048576.0
            except ValueError:
                pass
    return mem, busy


def parse_pmon(out):
    """pid -> compute use (sm %) from `nvidia-smi pmon -s u`: a "# gpu pid type sm ..." header, then a line a process
    per GPU ("-": none). Columns found by name: they differ between driver versions"""
    busy, cols = {}, None
    for line in (out or '').splitlines():
        f = line.split()
        if line.startswith('#'):
            if cols is None and 'pid' in f and 'sm' in f:
                cols = (f.index('pid') - 1, f.index('sm') - 1)          # (less the "#")
            continue
        if cols is None or len(f) <= max(cols):
            continue
        try:
            pid = int(f[cols[0]])
        except ValueError:
            continue                                                    # ("-": a GPU with no process)
        try:
            use = float(f[cols[1]])
        except ValueError:
            use = 0.0
        busy[pid] = max(busy.get(pid, 0.0), use)                        # (a process on several GPUs: its busiest)
    return busy


SERVER_BUSY = 20.0        # % GPU: a local server this busy during a job that holds the GPU works for that job


def local_servers():
    """pid -> the local ports it listens on (servers a job may hand its work to: ComfyUI, a model server)"""
    res = {}
    try:
        for c in psutil.net_connections('tcp'):
            if c.status == psutil.CONN_LISTEN and c.pid and c.laddr and c.laddr.ip in ('127.0.0.1', '0.0.0.0', '::1', '::'):
                res.setdefault(c.pid, set()).add(c.laddr.port)
    except (psutil.Error, OSError):
        pass
    return res


class Monitor(threading.Thread):
    """Samples the machine and every running task. Writes hub.sys and task.use / task.peak; touches nothing else."""

    def __init__(self, hub):
        super().__init__(daemon=True)
        self.hub = hub
        self.procs = {}
        self.tick = 0
        self.gpu = None
        self.gpu_procs = None
        self.gpu_busy = None                  # pid -> GPU use % (Windows)
        self.servers = {}                     # pid -> local ports it listens on (read while a job holds the GPU)
        self.exe_of = {}                      # pid -> its program's path ('' when it can't be read)

    def run(self):
        psutil.cpu_percent(None)
        while True:
            try:
                self.sample()
            except Exception as e:                                # (a sampler must never die)
                log('monitor:', repr(e))
            time.sleep(2)

    def proc(self, pid):
        p = self.procs.get(pid)
        if p is None:
            p = self.procs[pid] = psutil.Process(pid)
            p.cpu_percent(None)
        return p

    def sample(self):
        hub = self.hub
        self.tick += 1
        running = list(hub.running)
        cores = psutil.cpu_count() or 1
        vm = psutil.virtual_memory()
        if self.tick % 2 == 1 or self.gpu is None:
            self.gpu = read_gpu() or self.gpu
        games = set()
        if not TEST:
            for p in psutil.process_iter(['name']):
                n = (p.info['name'] or '').lower()
                if n.startswith(GAME_NAMES):
                    games.add(p.pid)
        measured = [t for t in running if t.pid]
        if measured and (self.tick % 3 == 1) and not TEST:
            self.gpu_procs, self.gpu_busy = read_gpu_procs()
            if self.gpu_busy and any('gpu' in t.excl for t in measured):
                self.servers = local_servers()
        elif not measured:
            self.gpu_procs = self.gpu_busy = None
        trees = {}
        for t in measured:
            try:
                root = self.proc(t.pid)
                trees[t] = {t.pid} | {c.pid for c in root.children(recursive=True)}
            except psutil.Error:
                trees[t] = set()
        alive = set()
        for t in measured:
            pids = set(trees[t])
            if 'game' in t.excl:
                pids |= games
            if 'gpu' in t.excl:
                # (a job that holds the GPU and hands its work to a local server started outside the queue - a
                #  ComfyUI client: the server does the work, so it counts for the job while the job runs. Only a
                #  server that works on the GPU during the job: an idle one that just holds memory is not the job's)
                others = set().union(*(trees[o] for o in measured if o is not t))
                for pid, ports in self.servers.items():
                    if (pid not in pids and pid not in others and pid not in t.shared
                            and (self.gpu_busy or {}).get(pid, 0.0) >= SERVER_BUSY):
                        t.shared[pid] = sorted(ports)
                        log('task #%s: counts the local server on port %s (pid %d), busy on the GPU while it runs' % (
                            t.id, ','.join(map(str, sorted(ports))), pid))
                pids |= {pid for pid in t.shared if psutil.pid_exists(pid)}
            cpu = ram = 0.0
            for pid in pids:
                try:
                    p = self.proc(pid)
                    cpu += p.cpu_percent(None) / 100.0
                    ram += p.memory_info().rss / 1048576.0
                    alive.add(pid)
                except psutil.Error:
                    self.procs.pop(pid, None)
            vram = None
            if self.gpu_procs is not None:
                vram = sum(self.gpu_procs.get(pid, 0.0) for pid in pids)
            for pid in pids:                                      # (which program does the work: its icon in the window)
                exe = self.exe_of.get(pid)
                if exe is None:
                    try:
                        exe = self.exe_of[pid] = self.proc(pid).exe() or ''
                    except psutil.Error:
                        exe = self.exe_of[pid] = ''
                if exe:
                    try:
                        mine = (self.gpu_procs or {}).get(pid, 0.0), self.proc(pid).memory_info().rss / 1048576.0
                    except psutil.Error:
                        continue
                    old = t.exes.get(exe, (0.0, 0.0))
                    t.exes[exe] = (max(old[0], mine[0]), max(old[1], mine[1]))
            use = {'cpu': cpu, 'ram': ram, 'vram': vram}
            t.n += 1
            t.cpu_sum += cpu
            for k, v in use.items():
                if v is not None and (t.peak.get(k) is None or v > t.peak[k]):
                    t.peak[k] = v
            t.use = use
        for pid in list(self.procs):
            if pid not in alive:
                del self.procs[pid]
        for pid in list(self.exe_of):
            if pid not in alive:
                del self.exe_of[pid]
        s = {'cores': cores, 'cpu_used': psutil.cpu_percent(None) / 100.0 * cores,
             'ram_total': vm.total / 1048576.0, 'ram_avail': vm.available / 1048576.0,
             'vram_total': self.gpu[0] if self.gpu else 0.0, 'vram_used': self.gpu[1] if self.gpu else 0.0,
             'gpu_util': self.gpu[2] if self.gpu else 0.0,
             'playing': bool(games) and not any('game' in t.excl for t in running), 'fake': False}
        if FAKE:
            s.update(cores=FAKE[0], cpu_used=0.0, ram_total=FAKE[1], ram_avail=FAKE[1], vram_total=FAKE[2],
                     vram_used=0.0, fake=True)
        hub.sys = s


# ---------------------------------------------------------------------------------------------------------- tasks

class Task:
    def __init__(self, hub, msg, writer):
        self.agent = str(msg.get('agent') or '?')
        self.label = str(msg.get('label') or self.agent)[:60]
        self.what = str(msg.get('what') or '')[:160]
        self.game = str(msg.get('game') or 'teardown')[:16]
        ex = msg.get('excl')
        if ex is None:                                             # (an old client: a game test, as before)
            ex = ['game', 'gpu']
        self.excl = sorted({str(e).strip().lower()[:24] for e in ex if str(e).strip() and str(e).lower() != 'none'})
        kind = str(msg.get('kind') or '').strip().lower()
        if not kind:
            head = self.what.split(':')[0].strip().lower() if ':' in self.what else ''
            kind = '%s/%s' % (head or self.label.split('/')[0].lower(), self.game)
        if 'gpu' in self.excl and 'game' not in self.excl:
            kind = kind[:56] + '+gpu'                              # (a job that holds the GPU is its own kind: what it
            #  takes - with a local server's 17 GB counted - is not what a CPU-only job of the same name needs.
            #  2026-12-18: a CPU render waited for 20 GB VRAM learned from image jobs filed under the same name)
        self.kind = kind[:60]
        self.cap = max(1.0, min(float(msg.get('cap') or CAP_DEFAULT), CAP_MAX))
        self.given = {k: (float(msg[k]) if msg.get(k) is not None else None) for k in ('cpu', 'ram', 'vram')}
        self.est, self.est_from = hub.estimate(self)
        self.arrival = time.time()
        self.writer = writer
        self.granted = None
        self.released = False
        self.code = None
        self.how = None
        self.said = None
        self.why = ''
        self.timer = None
        self.pid = None
        self.use = {'cpu': 0.0, 'ram': 0.0, 'vram': None}
        self.peak = {}
        self.cpu_sum = 0.0
        self.n = 0
        self.exes = {}                        # program path -> (peak VRAM, peak RAM) of its processes in this task
        self.shared = {}                      # pid -> ports: a local server this job hands its GPU work to
        self.id = hub.new_id(self)

    def exe(self):
        """the program that did the most work (the most VRAM, then RAM): the task's icon"""
        return max(self.exes, key=lambda e: self.exes[e]) if self.exes else ''


class Hub:
    def __init__(self):
        self.waiting = []
        self.running = []
        self.usage = {}                       # agent -> [(end time, seconds)]
        self.wake = asyncio.Event()
        self.conns = 0
        self.last_active = time.time()
        self.sys = {'cores': psutil.cpu_count() or 1, 'cpu_used': 0.0, 'ram_total': 0.0, 'ram_avail': 0.0,
                    'vram_total': 0.0, 'vram_used': 0.0, 'gpu_util': 0.0, 'playing': False, 'fake': bool(FAKE)}
        self.lock_why = None
        self.names_at, self.names_map = 0, {}
        self.db = sqlite3.connect(os.path.join(DATA, 'hub.db'))
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, label TEXT, what TEXT,
                kind TEXT, game TEXT, excl TEXT, queued REAL, started REAL, ended REAL, cap REAL, how TEXT, code INT,
                est_cpu REAL, est_ram REAL, est_vram REAL, peak_cpu REAL, avg_cpu REAL, peak_ram REAL, peak_vram REAL);
            CREATE TABLE IF NOT EXISTS kinds (kind TEXT PRIMARY KEY, runs INT, cpu TEXT, ram TEXT, vram TEXT,
                secs TEXT, last REAL);
            CREATE TABLE IF NOT EXISTS sessions (agent TEXT PRIMARY KEY, label TEXT, note TEXT, last REAL);
        ''')
        for table in ('tasks', 'kinds'):                           # (added later: the program a task ran)
            if 'exe' not in [r[1] for r in self.db.execute('PRAGMA table_info(%s)' % table)]:
                self.db.execute('ALTER TABLE %s ADD COLUMN exe TEXT' % table)
        self.db.commit()
        self.jobs = jobs.Jobs(self, DATA, PORT, log)                 # (the server queue: commands sent from other PCs)
        self.net = network.Network(DATA, HTTP + 1, log)              # (other devices: https, when an admin switches it on)
        self.accounts = accounts.Accounts(self.db)
        self.accounts.net = self.net                   # (Server mode: people and sign-in; idle in Local mode)
        self.chat = Chat(self, ROOT, DATA)
        self.chat.acting_for = None
        self.accounts.chat = self.chat
        self.chat.server_ami = self.accounts.ami = ami_server.ServerAmi(self.chat, DATA, log)   # (Ami played by the hub, when an admin
        if os.environ.get('ROOSTRY_AMI_FAKE'):                        #  switched it on; the tests: a stand-in for the API)
            self.chat.server_ami.client_for = ami_server.fake_client
        self.chat.waker = Wake(self.chat, ROOT, DATA, HTTP, log)     # (waking agents nobody listens for: wake.py)
        self.folders = Folders(self, ROOT, DATA)
        self.folders.upgrade(log)                                     # (joined folders get hooks added since they joined)
        self.orch = Orch(self, ROOT, DATA, log)
        self.backup = backup.Backup(self, DATA, log)                  # (a copy of the data once a day: backup.py)
        self.sched = Sched(self)

    # -- estimates -------------------------------------------------------------------------------------------
    def kind_row(self, kind):
        r = self.db.execute('SELECT runs, cpu, ram, vram, secs FROM kinds WHERE kind=?', (kind,)).fetchone()
        if not r:
            return None
        return {'runs': r[0], 'cpu': json.loads(r[1]), 'ram': json.loads(r[2]), 'vram': json.loads(r[3]),
                'secs': json.loads(r[4])}

    @staticmethod
    def learned(row):
        """what the last runs of a kind really took, with headroom"""
        out = {}
        if row:
            if row['cpu']:
                out['cpu'] = max(0.5, round(max(row['cpu']) * 2 + 0.49) / 2)
            if row['ram']:
                out['ram'] = max(row['ram']) * 1.15
            if row['vram']:
                out['vram'] = max(row['vram']) * 1.15
        return out

    def estimate(self, t):
        default = GAME_DEFAULT if 'game' in t.excl else OTHER_DEFAULT
        row = self.kind_row(t.kind)
        seen = self.learned(row)
        est, src = {}, {}
        for k in ('cpu', 'ram', 'vram'):
            if row and row['runs'] >= 3 and k in seen:
                est[k], src[k] = seen[k], 'measured'
            elif t.given[k] is not None:
                est[k], src[k] = max(t.given[k], seen.get(k, 0.0)), 'session'
            elif k in seen:
                est[k], src[k] = seen[k], 'measured'
            else:
                est[k], src[k] = default[k], 'default'
        return est, src

    def learn(self, t, secs):
        if t.how != 'done' or secs < 8 or t.n < 2:
            return
        row = self.kind_row(t.kind) or {'runs': 0, 'cpu': [], 'ram': [], 'vram': [], 'secs': []}
        row['cpu'] = (row['cpu'] + [round(t.cpu_sum / t.n, 2)])[-5:]
        row['ram'] = (row['ram'] + [round(t.peak.get('ram') or 0.0)])[-5:]
        if t.peak.get('vram') is not None:
            row['vram'] = (row['vram'] + [round(t.peak['vram'])])[-5:]
        row['secs'] = (row['secs'] + [round(secs)])[-5:]
        self.db.execute('INSERT OR REPLACE INTO kinds (kind, runs, cpu, ram, vram, secs, last, exe) VALUES (?,?,?,?,?,?,?,?)',
                        (t.kind, row['runs'] + 1, json.dumps(row['cpu']), json.dumps(row['ram']),
                         json.dumps(row['vram']), json.dumps(row['secs']), time.time(), t.exe() or self.kind_exe(t.kind)))
        self.db.commit()

    # -- bookkeeping -----------------------------------------------------------------------------------------
    def new_id(self, t):
        cur = self.db.execute('INSERT INTO tasks (agent, label, what, kind, game, excl, queued, cap, how, est_cpu, '
                              'est_ram, est_vram) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                              (t.agent, t.label, t.what, t.kind, t.game, ','.join(t.excl), t.arrival, t.cap, 'waiting',
                               t.est['cpu'], t.est['ram'], t.est['vram']))
        self.db.commit()
        return cur.lastrowid

    def close_row(self, t, how, secs=None):
        exe = t.exe()
        self.db.execute('UPDATE tasks SET started=?, ended=?, how=?, code=?, peak_cpu=?, avg_cpu=?, peak_ram=?, '
                        'peak_vram=?, exe=? WHERE id=?',
                        (t.granted, time.time(), how, t.code, t.peak.get('cpu'),
                         (t.cpu_sum / t.n) if t.n else None, t.peak.get('ram'), t.peak.get('vram'), exe, t.id))
        if exe:                                                     # (older runs of the same kind show it too)
            self.db.execute('UPDATE kinds SET exe=? WHERE kind=?', (exe, t.kind))
        self.db.commit()

    def kind_exe(self, kind):
        r = self.db.execute('SELECT exe FROM kinds WHERE kind=?', (kind,)).fetchone()
        return (r[0] or '') if r else ''

    def known_exe(self, exe):
        """a program some task here ran (the icon route reads no other file)"""
        if any(exe in t.exes for t in self.running):
            return True
        return bool(self.db.execute('SELECT 1 FROM tasks WHERE exe=? UNION SELECT 1 FROM kinds WHERE exe=? LIMIT 1',
                                    (exe, exe)).fetchone())

    def seen(self, agent, label, note=None):
        r = self.db.execute('SELECT note FROM sessions WHERE agent=?', (agent,)).fetchone()
        self.db.execute('INSERT OR REPLACE INTO sessions VALUES (?,?,?,?)',
                        (agent, label, note if note is not None else (r[0] if r else ''), time.time()))
        self.db.commit()

    def used(self, agent):
        now = time.time()
        rows = [r for r in self.usage.get(agent, []) if now - r[0] < USE_WINDOW]
        if rows:
            self.usage[agent] = rows
        else:
            self.usage.pop(agent, None)
        return sum(r[1] for r in rows)

    def order(self):
        return sorted(self.waiting, key=lambda t: (self.used(t.agent), t.arrival))

    def names(self):
        """session id (first 8 characters) -> the agent's name, from Claude Code's own session files"""
        if time.time() - self.names_at > 5:
            out = {}
            for p in glob.glob(os.path.join(CLAUDE_HOME, 'sessions', '*.json')):
                try:
                    d = json.load(open(p, encoding='utf-8'))
                    if d.get('sessionId') and d.get('name'):
                        out[d['sessionId'][:8]] = d['name']
                except (OSError, ValueError):
                    pass
            self.names_at, self.names_map = time.time(), out
        return self.names_map

    def who(self, label, raw=False):
        """(the name shown for a session, the first 8 characters of its id). The name is the one given in the hub
        (chat.rename), else Claude Code's own session name, else the id; raw=True skips the hub's name."""
        _, _, sid = label.partition('/')
        if sid and not raw:
            alias = self.chat.alias_of_sid(sid)
            if alias:
                return alias, sid
        return self.names().get(sid, sid or label), sid

    # -- admission -------------------------------------------------------------------------------------------
    def free(self):
        s = self.sys
        if s['fake']:
            return {k: tot - sum(t.est[k] for t in self.running)
                    for k, tot in (('cpu', s['cores']), ('ram', s['ram_total']), ('vram', s['vram_total']))}
        held = {k: sum(max(0.0, t.est[k] - (t.use.get(k) or 0.0)) for t in self.running)
                for k in ('cpu', 'ram', 'vram')}
        return {'cpu': s['cores'] - s['cpu_used'] - held['cpu'] - MARGIN['cpu'],
                'ram': s['ram_avail'] - held['ram'] - MARGIN['ram'],
                'vram': s['vram_total'] - s['vram_used'] - held['vram'] - MARGIN['vram']}

    def why_not(self, t):
        """(kind, text) of what keeps the task from starting now, or None"""
        heavy = bool({'game', 'gpu'} & set(t.excl)) or t.est['vram'] > 0 or t.est['cpu'] > 1
        if self.sys['playing'] and heavy:
            return 'play', 'a game is running (you are playing)'
        if self.lock_why and {'game', 'gpu'} & set(t.excl):
            return 'lock', self.lock_why
        for e in t.excl:
            for r in self.running:
                if e in r.excl:
                    return 'excl', 'needs "%s" (%s has it)' % (e, self.who(r.label)[0])
        if self.running:
            free = self.free()
            for k, unit, div in (('vram', 'GB VRAM', 1024.0), ('ram', 'GB RAM', 1024.0), ('cpu', 'cores', 1.0)):
                if t.est[k] > 0 and t.est[k] > free[k]:
                    return 'fit', 'needs %.1f %s, %.1f free' % (t.est[k] / div, unit, max(0.0, free[k]) / div)
        return None

    def lock_reason(self):
        """a fresh .testlock that no running task wrote: an old-style runner outside the hub (runs in a thread)"""
        try:
            if os.path.exists(LOCK) and time.time() - os.path.getmtime(LOCK) < LOCK_STALE:
                text = open(LOCK).read().strip()
                m = re.match(r'turn (\d+) ', text)
                if m and any(t.id == int(m.group(1)) for t in self.running):
                    return None
                return 'old-style .testlock: ' + text[:80]
        except OSError:
            pass
        return None

    async def send(self, t, **m):
        try:
            t.writer.write((json.dumps(m) + '\n').encode())
            await t.writer.drain()
        except (OSError, RuntimeError):
            pass

    def failed(self, part, e):
        """a round of the pump that raised: say where, and give back the database (a write it began and did not
        finish would hold the lock for every other program, and this hub's own next round would carry it on)"""
        import traceback
        log('%s failed: %s\n%s' % (getattr(part, '__qualname__', part), repr(e),
                                    ''.join(traceback.format_exception(type(e), e, e.__traceback__)[-6:]).rstrip()))
        try:
            if self.db.in_transaction:
                self.db.rollback()
        except sqlite3.Error:
            pass

    async def pump(self):
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), 2)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            for part in (self.orch.tick, self.sched.tick):
                try:
                    part()
                except Exception as e:                         # (one failed round must not end the hub. It did,
                    self.failed(part, e)                       #  2026-12-15: the pump died inside a write, the agents'
                    #  port closed, the page's did not, and the database stayed locked until the process was killed)
            if self.waiting:
                self.lock_why = await asyncio.to_thread(self.lock_reason)
                held_back, now = None, time.time()
                for t in self.order():
                    if t not in self.waiting:
                        continue
                    why = self.why_not(t)
                    if why is None and held_back is None:
                        self.waiting.remove(t)
                        self.running.append(t)
                        t.granted = now
                        t.why = ''
                        self.db.execute('UPDATE tasks SET started=?, how=? WHERE id=?', (now, 'running', t.id))
                        self.db.commit()
                        log('grant #%d %s (%s) [%s] est %.1f cores %.0f MB %.0f MB vram, waited %.0f s' % (
                            t.id, t.label, t.what, ','.join(t.excl) or '-', t.est['cpu'], t.est['ram'],
                            t.est['vram'], now - t.arrival))
                        await self.send(t, ev='grant', ticket=t.id, cap=t.cap, lock=LOCK if 'game' in t.excl else '')
                        t.timer = asyncio.create_task(self.cap_watch(t))
                        continue
                    if why is None:
                        t.why = 'behind #%d, which has waited long for room' % held_back
                    else:
                        t.why = why[1]
                        if why[0] in ('excl', 'fit') and now - t.arrival > HOLD and held_back is None:
                            held_back = t.id
                for i, t in enumerate(self.order()):
                    if t.said != (i, t.why):
                        t.said = (i, t.why)
                        await self.send(t, ev='queued', pos=i + 1, why=t.why)
            if self.conns or self.running or WINDOW or self.net.site:   # (a hub that other devices reach is a server:
                self.last_active = time.time()                         #  it does not leave because this PC is quiet)
            elif time.time() - self.last_active > IDLE_EXIT:
                log('idle: exit')
                os._exit(0)

    async def end_task(self, t):
        secs = time.time() - t.granted
        self.usage.setdefault(t.agent, []).append((time.time(), max(MIN_CHARGE, secs)))
        if t.timer:
            t.timer.cancel()
        t.how = t.how or ('done' if t.released else 'dropped')
        log('end   #%d %s after %.0f s: %s, peak %.1f cores %.0f MB ram %s MB vram' % (
            t.id, t.label, secs, t.how, t.peak.get('cpu') or 0, t.peak.get('ram') or 0,
            ('%.0f' % t.peak['vram']) if t.peak.get('vram') is not None else '?'))
        if not t.released:
            await asyncio.to_thread(self.clean_up_after, t)
        if t in self.running:
            self.running.remove(t)
        self.close_row(t, t.how)
        self.learn(t, secs)
        self.wake.set()

    @staticmethod
    def clean_up_after(t):
        """a task ended without a release (its wrapper died or overran): free what it may have left behind"""
        try:
            if os.path.exists(LOCK) and ('turn %d ' % t.id) in open(LOCK).read():
                os.remove(LOCK)
        except OSError:
            pass
        if t.pid:
            try:
                root = psutil.Process(t.pid)
                for p in root.children(recursive=True) + [root]:
                    try:
                        p.kill()
                    except psutil.Error:
                        pass
            except psutil.Error:
                pass
        if not TEST and 'game' in t.excl:
            for p in psutil.process_iter(['name']):                # (a game test's game, if it outlived its tree)
                try:
                    if (p.info['name'] or '').lower().startswith('teardown_modtest'):
                        p.kill()
                except psutil.Error:
                    pass

    async def cap_watch(self, t):
        await asyncio.sleep(t.cap)
        log('cap   #%d %s reached %.0f s' % (t.id, t.label, t.cap))
        t.how = 'capped'
        await self.revoke(t)

    async def revoke(self, t):
        await self.send(t, ev='revoke')
        await asyncio.sleep(GRACE)
        t.timer = None
        t.writer.close()                      # the handler sees the end of the stream and ends the task

    async def cancel(self, tid):
        """the user's cancel: a waiting task is refused, a running one is revoked"""
        for t in list(self.waiting):
            if t.id == tid:
                self.waiting.remove(t)
                log('cancel #%d %s (waiting)' % (t.id, t.label))
                t.how = 'cancelled'
                self.close_row(t, 'cancelled')
                await self.send(t, ev='refused', why='cancelled by the user')
                t.writer.close()
                self.wake.set()
                return True
        for t in self.running:
            if t.id == tid and t.how is None:
                log('cancel #%d %s (running)' % (t.id, t.label))
                t.how = 'cancelled'
                asyncio.create_task(self.revoke(t))
                return True
        return False

    # -- views -----------------------------------------------------------------------------------------------
    def view(self, t, now):
        name, sid = self.who(t.label)
        return {'id': t.id, 'agent': name, 'sid': sid, 'label': t.label, 'what': t.what, 'kind': t.kind,
                'game': t.game, 'excl': t.excl, 'queued': t.arrival, 'cap': t.cap, 'est': t.est,
                'est_from': t.est_from, 'waited': (t.granted or now) - t.arrival, 'used': self.used(t.agent),
                'elapsed': (now - t.granted) if t.granted else None, 'use': t.use, 'peak': t.peak, 'why': t.why,
                'shared': sorted({p for ports in t.shared.values() for p in ports}),
                'ending': t.how, 'exe': t.exe() or self.kind_exe(t.kind)}

    def state(self):
        now = time.time()
        hist = []
        kexe = dict(self.db.execute('SELECT kind, exe FROM kinds WHERE exe IS NOT NULL'))
        for r in self.db.execute('SELECT id, label, what, kind, game, queued, started, ended, how, peak_cpu, avg_cpu, '
                                 'peak_ram, peak_vram, exe FROM tasks WHERE ended IS NOT NULL ORDER BY ended DESC LIMIT 80'):
            name, sid = self.who(r[1])
            hist.append({'id': r[0], 'agent': name, 'sid': sid, 'what': r[2], 'kind': r[3], 'game': r[4],
                         'queued': r[5], 'waited': (r[6] - r[5]) if r[6] else None,
                         'secs': (r[7] - r[6]) if r[6] else None, 'ago': now - r[7], 'how': r[8],
                         'cpu': r[10], 'ram': r[11], 'vram': r[12], 'exe': r[13] or kexe.get(r[3], '')})
        sess = []
        for agent, label, note, last in self.db.execute('SELECT agent, label, note, last FROM sessions '
                                                        'WHERE last > ? ORDER BY last DESC', (now - 7 * 86400,)):
            name, sid = self.who(label)
            sess.append({'agent': name, 'sid': sid, 'label': label, 'note': note, 'ago': now - last,
                         'used': self.used(agent), 'open': sid in self.names()})
        kinds = []
        for (kind,) in self.db.execute('SELECT kind FROM kinds ORDER BY last DESC LIMIT 60'):
            row = self.kind_row(kind)
            kinds.append({'kind': kind, 'runs': row['runs'], 'est': self.learned(row),
                          'secs': max(row['secs']) if row['secs'] else None})
        free = self.free()
        return {'now': now, 'settings': self.folders.ui(), 'ui': int(os.path.getmtime(os.path.join(HERE, 'ui.html'))),   # (the page reloads when it changes)
                'sys': dict(self.sys, free=free, lock=self.lock_why),
                'running': [self.view(t, now) for t in self.running],
                'waiting': [self.view(t, now) for t in self.order()],
                'history': hist, 'sessions': sess, 'kinds': kinds}

    # -- the clients' connection -----------------------------------------------------------------------------
    async def handle(self, reader, writer):
        self.conns += 1
        t = None

        async def reply(obj):
            writer.write((json.dumps(obj) + '\n').encode())
            await writer.drain()
        try:
            msg = json.loads(await reader.readline() or b'{}')
            op = msg.get('op')
            if op == 'status':
                await reply(self.state())
            elif op and op.startswith('chat.'):
                await self.chat.op(msg, reader, writer)
            elif op and op.startswith('orch.'):
                await self.orch.op(msg, reader, writer)
            elif op and op.startswith('sched.'):
                await self.sched.op(msg, reader, writer)
            elif op == 'cancel':
                await reply({'ok': await self.cancel(int(msg.get('id') or 0))})
            elif op == 'hello':
                agent = str(msg.get('agent') or '?')
                self.seen(agent, str(msg.get('label') or agent)[:60], str(msg.get('note') or '')[:120])
                n = self.db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]
                log('hello %s (%s)' % (msg.get('label'), msg.get('note')))
                await reply({'registered': n})
            elif op == 'request':
                agent = str(msg.get('agent') or '?')
                mine = [o for o in self.waiting + self.running if o.agent == agent]
                if mine:
                    await reply({'ev': 'refused', 'why': 'this agent already has a ticket (%s: %s)' % (
                        'running' if mine[0] in self.running else 'waiting', mine[0].what)})
                else:
                    t = Task(self, msg, writer)
                    self.seen(t.agent, t.label)
                    self.waiting.append(t)
                    self.wake.set()
                    while True:
                        line = await reader.readline()
                        if not line:
                            break
                        m = json.loads(line)
                        if m.get('op') == 'pid':
                            t.pid = int(m.get('pid') or 0) or None
                        elif m.get('op') == 'release':
                            t.released = True
                            t.code = m.get('code')
                            break
        except (OSError, ValueError):
            pass
        finally:
            self.conns -= 1
            if t:
                if t in self.waiting:
                    self.waiting.remove(t)
                    if t.how is None:
                        self.close_row(t, 'left')
                    self.wake.set()
                if t in self.running:
                    await self.end_task(t)
            try:
                writer.close()
            except OSError:
                pass


# ----------------------------------------------------------------------------------------------------------- http

def make_app(hub):
    async def page(_):
        return web.FileResponse(os.path.join(HERE, 'ui.html'), headers={'Cache-Control': 'no-store'})

    async def icon(_):
        return web.FileResponse(os.path.join(HERE, 'roostry.ico'))

    async def state(req):
        st = hub.state()
        if not (req.get('person') or {}).get('admin', True):         # (what runs on the admin's PC is the admin's to see)
            st.update(running=[], waiting=[], history=[], sessions=[], kinds=[])
        return web.json_response(st, headers={'Cache-Control': 'no-store'})

    async def exe_icon(req):
        exe = req.query.get('exe', '')
        if not exe or not hub.known_exe(exe):
            raise web.HTTPNotFound()
        png = await asyncio.get_running_loop().run_in_executor(None, exeicon.png_of, exe, os.path.join(DATA, 'icons'))
        if not png:
            raise web.HTTPNotFound()
        return web.FileResponse(png, headers={'Cache-Control': 'max-age=86400'})

    async def cancel(req):
        if req.headers.get('X-Hub') != '1':                       # (a plain web page cannot send this header)
            return web.json_response({'ok': False}, status=403)
        body = await req.json()
        return web.json_response({'ok': await hub.cancel(int(body.get('id') or 0))})

    REMOTE_NO = ('chat.wake_listen', 'chat.wake_ack', 'chat.usage')   # (adapters and the plan limits: this PC's own)

    async def agent(req):
        """An agent on another PC (tools/turn.py with a linked server): one message in, the hub's answer lines out,
        the same as on the local socket. What sets it apart: it must carry a valid device key (without one a message
        on the socket is the admin's own agent's), only the chat is open to it, and the agent is marked as remote."""
        try:
            msg = json.loads(await req.read())
        except ValueError:
            msg = None
        op = str(msg.get('op') or '') if isinstance(msg, dict) else ''
        if not op.startswith('chat.') or op in REMOTE_NO:
            return web.json_response({'error': '%s is not available from another PC' % (op or 'that')}, status=400)
        if op == 'chat.claim':                                 # (asking for a code needs nothing: the code is what proves)
            msg.pop('key', None)
        elif op != 'chat.claimed' and not hub.accounts.owner_of_key(msg.get('key')):
            return web.json_response({'unclaimed': True, 'error': UNCLAIMED_WAITING if hub.accounts.claim_waiting(msg.get('key'))
                                      else UNCLAIMED}, status=403)
        msg['remote'], msg['addr'] = True, req.remote or '?'
        r, w = await asyncio.open_connection('127.0.0.1', PORT)
        resp = web.StreamResponse(headers={'Content-Type': 'application/x-ndjson', 'Cache-Control': 'no-store'})
        try:
            w.write((json.dumps(msg) + '\n').encode())
            await w.drain()
            await resp.prepare(req)
            while True:
                try:
                    line = await asyncio.wait_for(r.readline(), 1.0)
                except asyncio.TimeoutError:              # (a listener waits here; when its PC goes away, so does this)
                    if req.transport is None or req.transport.is_closing():
                        break
                    continue
                if not line:
                    break
                await resp.write(line)
        except (OSError, ConnectionError):
            pass
        finally:
            w.close()
        return resp

    def node_of(msg):
        """(owner, machine) of a PC's helper (tools/hub.py node): registered by its person like an agent, as node:<machine>"""
        got = hub.accounts.owner_of_key(msg.get('key')) if isinstance(msg, dict) else None
        name = str(msg.get('agent') or '') if isinstance(msg, dict) else ''
        if not got or got[1] != name or not name.startswith('node:') or not name[5:]:
            return None
        return hub.accounts.participant(got[0]), name[5:]

    async def node(req):
        """A PC's helper holds this open and gets, as lines, the wake requests of its person's agents on that PC: only
        a program on that PC can start a session there. What it may start unattended is that PC's own setting."""
        try:
            msg = json.loads(await req.read())
        except ValueError:
            msg = None
        who = node_of(msg)
        if not who:
            return web.json_response({'unclaimed': True, 'error': UNCLAIMED_WAITING if isinstance(msg, dict) and
                                      hub.accounts.claim_waiting(msg.get('key')) else UNCLAIMED}, status=403)
        resp = web.StreamResponse(headers={'Content-Type': 'application/x-ndjson', 'Cache-Control': 'no-store'})
        await resp.prepare(req)

        async def send(obj):
            await resp.write((json.dumps(obj) + '\n').encode())
        try:
            await hub.chat.waker.serve_node(who[0], who[1], send, lambda: req.transport is None or req.transport.is_closing())
        except (OSError, ConnectionError):
            pass
        return resp

    async def node_ack(req):
        try:
            msg = json.loads(await req.read())
        except ValueError:
            msg = None
        who = node_of(msg)
        if not who:
            return web.json_response({'error': UNCLAIMED}, status=403)
        r = hub.chat.db.execute('SELECT a.owner, a.machine FROM wakes w JOIN agents a ON a.agent=w.agent WHERE w.id=?',
                           (int(msg.get('wake_id') or 0),)).fetchone()
        if not r or ((r[0] or 'user'), r[1]) != who:           # (only for its own person's agents on its own PC)
            return web.json_response({'ok': False}, status=403)
        ok = hub.chat.waker.ack(int(msg.get('wake_id') or 0), bool(msg.get('ok')), str(msg.get('mode') or ''),
                                msg.get('error'), msg.get('open'))
        return web.json_response({'ok': ok})

    @web.middleware
    async def in_use(req, handler):                            # (a page open in a browser is someone using the hub:
        hub.last_active = time.time()                          #  without a window of its own it would exit as idle)
        return await handler(req)

    app = web.Application(client_max_size=110 * 1024 * 1024, middlewares=[in_use, hub.accounts.middleware])
    app.router.add_static('/vendor', os.path.join(HERE, 'vendor'))
    app.add_routes([web.get('/', page), web.get('/favicon.ico', icon), web.get('/api/state', state),
                    web.get('/api/exeicon', exe_icon), web.post('/api/cancel', cancel), web.post('/api/agent', agent), web.post('/api/node', node), web.post('/api/node/ack', node_ack)] + hub.jobs.routes() + hub.accounts.routes(os.path.join(HERE, 'account.html'), lambda: hub.folders.ui().get('theme')) + hub.chat.routes() + hub.folders.routes() + hub.orch.routes() + hub.sched.routes() + hub.backup.routes())
    return app


async def serve():
    """the hub; returns False at once when another one already has the port"""
    hub = Hub()
    try:
        srv = await asyncio.start_server(hub.handle, '127.0.0.1', PORT, reuse_address=False)
    except OSError:
        hub.db.close()
        return False
    runner = web.AppRunner(make_app(hub), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', HTTP, reuse_address=False).start()
    except OSError:                                               # (the page's port is taken: do not sit on the agents'
        srv.close()                                               #  port without a page - two half hubs answer nobody)
        await runner.cleanup()
        hub.db.close()
        raise
    # (tasks that were waiting or running when an earlier hub stopped never ended: close their rows)
    hub.db.execute("UPDATE tasks SET how='lost', ended=? WHERE ended IS NULL", (time.time(),))
    hub.db.commit()
    hub.net.runner = runner
    if hub.net.wanted():                                          # (other devices were switched on: again after a restart)
        why = await hub.net.start()
        if why:
            log('other devices: ' + why)
    Monitor(hub).start()
    log('hub up on port %d (http %d), pid %d%s' % (PORT, HTTP, os.getpid(), ', window' if WINDOW else ''))
    watch = asyncio.create_task(hub.chat.waker.watch_working())    # (kept: a task nobody holds can be collected)
    keep = asyncio.create_task(hub.backup.loop())
    if STARTED_AS:
        log("started from an agent's environment: dropped %s" % ', '.join(STARTED_AS))
    try:
        async with srv:
            await hub.pump()
    except BaseException as e:                                    # (said at once: the cleanup below may take a while)
        if not isinstance(e, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            log('hub stopping after an error: %r' % e)
        raise
    finally:                                                      # (both ports go together, however the hub ends)
        watch.cancel()
        keep.cancel()
        try:                                                      # (the database first: a write left open would lock
            if hub.db.in_transaction:                             #  out the next hub, and the window waiting to be it)
                hub.db.rollback()
        except sqlite3.Error:
            pass
        try:                                                      # (open long polls and streams keep the page's port
            await asyncio.wait_for(runner.cleanup(), 10)          #  bound for as long as they last: not for ever)
        except (asyncio.TimeoutError, Exception) as e:
            log('hub: the page server did not close in time (%r); leaving anyway' % e)
        hub.db.close()


# --------------------------------------------------------------------------------------------------------- window

def http_up():
    import urllib.request
    try:
        urllib.request.urlopen('http://127.0.0.1:%d/api/up' % HTTP, timeout=1).read()
        return True
    except OSError:
        return False


def window():
    import ctypes
    try:                                                          # (its own taskbar button and icon, not Python's)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('Roostry.Hub')
    except (AttributeError, OSError):
        pass

    def taken(port):
        import socket
        try:
            socket.create_connection(('127.0.0.1', port), timeout=0.5).close()
            return True
        except OSError:
            return False

    def host():                                                   # (hosts the hub; if another one runs, views it
        said = None                                               #  and takes over when that one goes away)
        while True:
            if taken(PORT) or taken(HTTP):                        # (another hub has a port: wait, without building a
                time.sleep(2)                                     #  hub of its own each time - that touched the database
                continue                                          #  and started threads three times a second)
            try:
                asyncio.run(serve())
                said = None
            except Exception as e:
                if repr(e) != said:                               # (once, not every few seconds)
                    log('hub stopped:', repr(e))
                said = repr(e)
            time.sleep(1)

    threading.Thread(target=host, daemon=True).start()
    for _ in range(50):
        if http_up():
            break
        time.sleep(0.1)
    if os.name != 'nt':                                          # (Linux: the page in the browser - no GUI toolkit needed)
        import webbrowser
        webbrowser.open('http://127.0.0.1:%d/' % HTTP)
        while True:
            time.sleep(3600)
    import webview
    class Api:                                                    # (what the page can ask the window for)
        def pick_folder(self):
            got = win.create_file_dialog(webview.FOLDER_DIALOG)
            return got[0] if got else None

    win = webview.create_window('Roostry', 'http://127.0.0.1:%d/' % HTTP, width=1180, height=820,
                                min_size=(820, 520), js_api=Api(),
                                background_color={'midnight': '#15171c', 'dark': '#15171c', 'deck': '#161615', 'signal': '#0b1b30',
                                                  'daylight': '#eef0f4', 'light': '#eef0f4', 'pressroom': '#ede6d6',
                                                  'pressroom-dark': '#191816', 'pine': '#f5f2eb', 'pine-dark': '#141a18',
                                                  'brass': '#f5f3ee', 'brass-dark': '#161615'}.get(
                                                      (_config().get('ui') or {}).get('theme'), '#f5f2eb'),
                                text_select=True)                 # (text in the window can be selected and copied)

    def set_icon():
        try:
            u = ctypes.windll.user32
            u.LoadImageW.restype = ctypes.c_void_p
            u.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
            ico = os.path.join(HERE, 'roostry.ico')
            hwnd = win.native.Handle.ToInt64()
            for which, size in ((0, 16), (1, 32)):
                h = u.LoadImageW(None, ico, 1, size, size, 0x10)
                if h:
                    u.SendMessageW(hwnd, 0x80, which, h)
        except Exception as e:
            log('icon:', repr(e))

    win.events.shown += set_icon
    # (private_mode=False: the window remembers its tab and room between starts)
    webview.start(private_mode=False, storage_path=os.path.join(DATA, 'webview'))
    os._exit(0)


if __name__ == '__main__':
    if WINDOW:
        window()
    else:
        try:
            asyncio.run(serve())
        except Exception as e:
            log('hub stopped:', repr(e))
            raise
