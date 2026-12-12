"""jobs.py - the server queue: a command sent from another PC, run on this one.

The queue (hub.py) is a gate: an agent waits for its turn and runs its command itself, on the PC it is on. That is
each PC's local queue. This is the other thing the user asked for (2026-12-12: "I have other pcs that I could connect
with, and I want a server queue too"): an agent on a linked PC sends a command here, and this PC runs it - through
the same queue, so it waits its turn among this PC's own runs, is measured, capped and shown like them.

Rules it runs under:
  - Running a command here is the power to do anything this PC's OS user can. So it is not every account's: an
    admin's agents may, and the people an admin allows one by one on the account page. Nobody else.
  - It needs the credential of an agent its person has claimed, like everything from another PC (POST /api/job on
    the https listener).
  - Each job runs in its person's own folder, <data>/jobs/<name>, is logged with who sent it, and shows in the queue
    as that person's.
  - When the sender goes away, the job is stopped.
"""
import asyncio
import json
import os
import re
import subprocess
import sys

from aiohttp import web

HERE = os.path.dirname(os.path.abspath(__file__))
TURN = os.path.join(os.path.dirname(HERE), 'tools', 'turn.py')
MAX_CMD = 8000


def python():
    """a console python beside the hub's own (the window runs under pythonw, which has no output)"""
    exe = os.path.join(os.path.dirname(sys.executable), 'python.exe' if os.name == 'nt' else os.path.basename(sys.executable))
    return exe if os.path.exists(exe) else sys.executable


def kill_tree(pid):
    if os.name == 'nt':
        subprocess.run(['taskkill', '/T', '/F', '/PID', str(pid)], capture_output=True, creationflags=0x08000000)
    else:
        try:
            os.killpg(pid, 9)
        except OSError:
            pass


class Jobs:
    def __init__(self, hub, data, port, log):
        self.hub, self.data, self.port, self.log = hub, data, port, log

    def may(self, person):
        return bool(person and (person['admin'] or person.get('may_run')))

    def routes(self):
        async def run(req):
            try:
                msg = json.loads(await req.read())
            except ValueError:
                msg = None
            got = self.hub.accounts.owner_of_key(msg.get('key')) if isinstance(msg, dict) else None
            if not got or got[1] != str(msg.get('agent') or '?')[:80]:
                return web.json_response({'error': 'this agent is not registered with a person of this Roostry: run '
                                                   '`python tools/hub.py claim` and show the user the code'}, status=403)
            person = got[0]
            if not self.may(person):
                return web.json_response({'error': 'your account may not run jobs on the server: an admin of this Roostry '
                                                   'allows that per person, on the account page'}, status=403)
            if os.environ.get('ROOSTRY_EXE'):
                return web.json_response({'error': 'the packaged Roostry cannot run server jobs yet: run it from source'}, status=400)
            cmd = msg.get('cmd')
            if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > MAX_CMD:
                return web.json_response({'error': 'no command (or one longer than %d characters)' % MAX_CMD}, status=400)
            name = person['name']
            what = 'for %s: %s' % (name, re.sub(r'\s+', ' ', str(msg.get('what') or cmd))[:100])
            args = [python(), TURN, 'run', '--what', what]
            for k in ('minutes', 'wait', 'cpu', 'ram', 'vram'):
                if isinstance(msg.get(k), (int, float)):
                    args += ['--' + k, str(float(msg[k]))]
            for k in ('excl', 'kind'):
                if isinstance(msg.get(k), str) and re.fullmatch(r'[A-Za-z0-9_.,\-]{1,80}', msg[k]):
                    args += ['--' + k, msg[k]]
            folder = os.path.join(self.data, 'jobs', name)
            os.makedirs(folder, exist_ok=True)
            env = {k: v for k, v in os.environ.items()
                   if k not in ('TEARDOWN_TURN', 'ROOSTRY_SERVER', 'ROOSTRY_KEY', 'ROOSTRY_FINGERPRINT', 'HUB_AGENT', 'HUB_SESSION')}
            env.update(TURN_PORT=str(self.port), TURN_LABEL='%s (from another PC)' % name, PYTHONUNBUFFERED='1',
                       ROOSTRY_HOME=os.path.join(self.data, 'jobs', '.none'),      # (never a link of this PC's own)
                       CLAUDE_CODE_SESSION_ID='job-%s-%s' % (name, re.sub(r'[^A-Za-z0-9]', '', str(msg.get('agent') or ''))[:12]))
            self.log('server job for %s: %s' % (name, cmd[:300]))
            flags = dict(creationflags=0x08000000 | 0x00000200) if os.name == 'nt' else dict(start_new_session=True)
            p = await asyncio.create_subprocess_exec(*args, '--', cmd, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **flags)
            resp = web.StreamResponse(headers={'Content-Type': 'application/x-ndjson', 'Cache-Control': 'no-store'})
            code = None
            try:
                await resp.prepare(req)
                while True:
                    try:
                        line = await asyncio.wait_for(p.stdout.readline(), 1.0)
                    except asyncio.TimeoutError:           # (waiting for its turn, or quiet: is the sender still there?)
                        if req.transport is None or req.transport.is_closing():
                            break
                        continue
                    if not line:
                        code = await p.wait()
                        break
                    await resp.write((json.dumps({'out': line.decode('utf-8', 'replace')}) + '\n').encode())
                if code is not None:
                    await resp.write((json.dumps({'exit': code}) + '\n').encode())
            except (OSError, ConnectionError):
                pass
            finally:
                if p.returncode is None:                   # (the sender went away: its job does not run on without it)
                    await asyncio.get_running_loop().run_in_executor(None, kill_tree, p.pid)
                    self.log('server job for %s stopped: the sender went away' % name)
            return resp

        return [web.post('/api/job', run)]
