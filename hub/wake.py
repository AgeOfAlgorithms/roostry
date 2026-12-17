"""wake.py - waking an agent that a ping finds with nobody listening. The core knows nothing about harnesses.

When a ping (a direct message, a mention, @everyone, a message to the orchestrator) lands for an agent with no listener
connected, the core writes one wake request and hands it to that agent's harness adapter:

    {wake_id, agent, name, harness, session, conversation, cwd, room, sender, reason, preview, msg_ids, created,
     last_seen}

`harness` is only the label the agent's identity carries ('claude-code' for the Claude Code hooks, the MCP client's
own name for the others). Adapters live outside the core, one folder each (adapters.py finds them; the contract is
adapters/ADAPTERS.md):

  push  the core runs the manifest's `run` command with the request as JSON on stdin and reads its last line:
        {"ok": bool, "mode": ..., "error": ..., "open": "<link that opens the session with the message filled in>"}.
  pull  a bridge the harness itself has to launch connects with `hub.py wake-listen --harness <name> --can a,b`, gets
        the requests as JSON lines and answers each with `hub.py wake-ack`.

`can`: arm (keeps a listener armed: wakes are rare), wake_open, wake_closed, open_prefilled.

Fallback, for every harness: no adapter, a failure, or no answer within ACK_SECS gives a desktop notification
("@x has mail in #room"); with an `open` link from the adapter the notification offers it. The message is delivered at
the agent's next turn as always. Guardrails: only pings make wakes, at most one per agent per COOLDOWN, none while the
agent shows as working.
"""
import asyncio
import json
import os
import subprocess
import time
import urllib.parse

import adapters

DELAY = 3.0             # (a listener that is just re-arming - after a hub restart, a hook between turns - gets this long)
ACK_SECS = 10.0
COOLDOWN = 300.0
WORK_EVERY = 5.0        # (how often adapters with a `working` command are asked which sessions are in a turn)
WORK_SEEN = 7 * 86400   # (only agents heard from this recently are asked about)
WAKE_WHY = ('dm', 'mention', 'reply', 'everyone', 'default', 'schedule')   # (schedule: a scheduled task's run - it
#  never reached an agent that was not listening before, 2026-12-04)
APP_ID = 'Roostry.Hub'
PS_APP_ID = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'


class Wake:
    def __init__(self, chat, root, data, http_port, log=print):
        self.chat, self.db, self.log = chat, chat.db, log
        self.dirs = adapters.roots(root, data)
        self.http_port = http_port
        self.pending = {}                    # agent -> wake id still inside its DELAY (later pings join it)
        self.last = {}                       # agent -> when it was last woken (the cooldown)
        self.subs = {}                       # harness -> list of (queue, can) of connected pull adapters
        self.acks = {}                       # wake id -> future of the pull adapter's answer
        self.nodes = {}                      # (owner, machine) -> queues of that person's PC helpers (hub.py node)
        self.toasts, self.toast_at = [], 0.0
        try:
            cfg = json.load(open(os.path.join(data, 'config.json')))
        except (OSError, ValueError):
            cfg = {}
        self.notify_on = cfg.get('wake_notify', True)
        self.cfg_path = os.path.join(data, 'config.json')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS wakes (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, harness TEXT,
                room INT, sender TEXT, reason TEXT, msg_ids TEXT, created REAL, done REAL, ok INT, mode TEXT,
                error TEXT);
        ''')
        if 'via' not in [r[1] for r in self.db.execute('PRAGMA table_info(wakes)')]:
            self.db.execute('ALTER TABLE wakes ADD COLUMN via TEXT')      # (which pull helper took it)
        self.db.commit()

    # -- making requests -------------------------------------------------------------------------------------------
    def on_ping(self, agent, msg_id, why):
        """Chat.ping found nobody listening"""
        if why not in WAKE_WHY or agent in ('user', 'system') or agent.startswith('orchestrator'):
            return
        if agent in self.pending:                                    # (the same wake: one more message)
            wid = self.pending[agent]
            r = self.db.execute('SELECT msg_ids FROM wakes WHERE id=?', (wid,)).fetchone()
            if r:
                self.db.execute('UPDATE wakes SET msg_ids=? WHERE id=?', (json.dumps(json.loads(r[0]) + [msg_id]), wid))
            return
        if time.time() - self.last.get(agent, 0) < COOLDOWN or self.chat.working(agent):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        m = self.db.execute('SELECT room, author FROM messages WHERE id=?', (msg_id,)).fetchone()
        if not m:
            return
        wid = self.db.execute('INSERT INTO wakes (agent, harness, room, sender, reason, msg_ids, created) VALUES '
                              '(?,?,?,?,?,?,?)', (agent, self.harness(agent), m[0], m[1], why, json.dumps([msg_id]),
                                                  time.time())).lastrowid
        self.pending[agent] = wid
        self.last[agent] = time.time()
        loop.call_later(DELAY, lambda: asyncio.ensure_future(self.dispatch(wid)))

    def harness(self, agent):
        r = self.db.execute('SELECT harness, kind FROM agents WHERE agent=?', (agent,)).fetchone()
        if r and r[0]:
            return r[0]
        return 'claude-code' if r and r[1] == 'claude' else ''

    def request(self, wid):
        agent, harness, room, sender, reason, msg_ids, created = self.db.execute(
            'SELECT agent, harness, room, sender, reason, msg_ids, created FROM wakes WHERE id=?', (wid,)).fetchone()
        ids = json.loads(msg_ids)
        rows = self.db.execute('SELECT m.text, r.name FROM messages m JOIN rooms r ON r.id=m.room WHERE m.id IN (%s) '
                               'ORDER BY m.id' % ','.join('?' * len(ids)), ids).fetchall()
        a = self.db.execute('SELECT last, cwd FROM agents WHERE agent=?', (agent,)).fetchone() or (None, None)
        session = agent.split('#', 1)[1] if '#' in agent else ('' if agent.startswith('ext:') else agent)
        return {'wake_id': wid, 'agent': agent, 'name': self.chat.handle(agent), 'harness': harness, 'session': session,
                'conversation': session, 'cwd': a[1] or '', 'room': rows[-1][1] if rows else '',
                'sender': self.chat.handle(sender) if sender not in ('user', 'system') else sender, 'reason': reason,
                'preview': (rows[-1][0] if rows else '')[:300], 'msg_ids': ids, 'created': created, 'last_seen': a[0]}

    # -- handing them out ------------------------------------------------------------------------------------------
    async def dispatch(self, wid):
        r = self.db.execute('SELECT agent FROM wakes WHERE id=?', (wid,)).fetchone()
        if not r:
            return
        agent = r[0]
        self.pending.pop(agent, None)
        unread = self.db.execute('SELECT 1 FROM inbox WHERE agent=? AND read IS NULL LIMIT 1', (agent,)).fetchone()
        if not unread or any(not f.done() for f in self.chat.listeners.get(agent, ())):
            return self.finish(wid, True, 'not_needed')                # (it read them, or a listener came back)
        req = self.request(wid)
        res = await self.to_adapter(req)
        ok, mode = bool(res.get('ok')), str(res.get('mode') or '')
        self.finish(wid, ok, mode or ('failed' if not ok else ''), res.get('error'))
        # open_session: the adapter found the session's window open and left the wake to the session's own listener.
        # But this request exists because no listener is connected (checked above), so unless the session is in the
        # middle of a turn (its hooks hand the message over) nothing would tell anyone: the user is told at least
        stuck = mode == 'open_session' and not self.chat.working(agent)
        if stuck:
            req['hint'] = 'Its window is open, but it is not listening: write to it there to wake it.'
            self.log('wake #%d: the session is open but has no listener, and is not at work: notifying' % wid)
        if self.chat.remote(agent):                                    # (its PC's helper tells the person there)
            return
        if not ok or stuck or mode in ('open_prefilled', 'open', ''):
            self.notify(req, {'link': res['open'], 'label': res.get('open_label'), 'hint': res.get('open_hint')}
                        if ok and res.get('open') else None)

    def node_for(self, agent):
        """the queue of the helper running on the PC a remote agent is on, started there by the agent's own person
        (`python tools/hub.py node`), or None: only that PC can start its sessions"""
        r = self.db.execute('SELECT owner, machine FROM agents WHERE agent=?', (agent,)).fetchone()
        qs = self.nodes.get((r[0] or 'user', r[1])) if r and r[1] else None
        return qs[-1] if qs else None

    async def serve_node(self, owner, machine, send, gone):
        """a PC's helper is connected: it gets the wake requests of its person's agents on that PC"""
        q = asyncio.Queue()
        self.nodes.setdefault((owner, machine), []).append(q)
        self.log('wake: the helper on %s is connected' % machine)
        try:
            await send({'ok': True, 'machine': machine})
            while not gone():
                try:
                    await send({'wake': await asyncio.wait_for(q.get(), 1.0)})
                except asyncio.TimeoutError:
                    pass
        finally:
            self.nodes[(owner, machine)].remove(q)
            self.log('wake: the helper on %s went away' % machine)

    async def to_node(self, req, q):
        fut = asyncio.get_running_loop().create_future()
        self.acks[req['wake_id']] = fut
        self.db.execute('UPDATE wakes SET via=? WHERE id=?', ('node', req['wake_id']))
        q.put_nowait(req)
        try:                                                           # (it runs the adapter there: twice the usual wait)
            return await asyncio.wait_for(fut, ACK_SECS * 3)
        except asyncio.TimeoutError:
            return {'ok': False, 'error': 'no answer from the helper on its PC within %ds' % (ACK_SECS * 3)}
        finally:
            self.acks.pop(req['wake_id'], None)

    async def to_adapter(self, req):
        if self.chat.remote(req['agent']):                             # (its program is on another PC: that PC's helper)
            q = self.node_for(req['agent'])
            return await self.to_node(req, q) if q else {'ok': False, 'error': 'its PC is not connected'}
        spec = adapters.find(self.dirs, req['harness'])
        if spec and not adapters.allowed(spec, self.cfg()):
            return {'ok': False, 'error': 'waking %s sessions unattended is not allowed (config: wake_unattended)'
                    % spec['harness']}
        subs = list(self.subs.get(req['harness'], [])) or (list(self.subs.get(spec['harness'], [])) if spec else [])
        if subs:                                                       # (pull: a connected bridge)
            fut = asyncio.get_running_loop().create_future()
            self.acks[req['wake_id']] = fut
            q, can, via = subs[-1]                                     # (the newest bridge only: two would both deliver)
            self.db.execute('UPDATE wakes SET via=? WHERE id=?', (via, req['wake_id']))
            q.put_nowait(req)
            try:
                return await asyncio.wait_for(fut, ACK_SECS)
            except asyncio.TimeoutError:
                return {'ok': False, 'error': 'no answer from the %s adapter within %ds' % (req['harness'], ACK_SECS)}
            finally:
                self.acks.pop(req['wake_id'], None)
        spec = adapters.find(self.dirs, req['harness'])
        cmd = adapters.command(spec, 'run') if spec else []
        if not cmd:
            return {'ok': False, 'error': ('no connected adapter for %r' if spec else 'no adapter for %r') % req['harness']}
        try:
            env = adapters.clean_env(ROOSTRY_UNATTENDED='1' if adapters.yes(spec, self.cfg()) else '0')
            p = await asyncio.create_subprocess_exec(*cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                     stderr=subprocess.PIPE, cwd=spec['_dir'], env=env,
                                                     **({'creationflags': 0x08000000} if os.name == 'nt' else {}))
            out, err = await asyncio.wait_for(p.communicate(json.dumps(req).encode()), ACK_SECS * 2)
            lines = [x for x in out.decode('utf-8', 'replace').splitlines() if x.strip()]
            return json.loads(lines[-1]) if lines else {'ok': False, 'error': err.decode('utf-8', 'replace')[-300:]}
        except Exception as e:
            return {'ok': False, 'error': 'adapter %s: %s' % (req['harness'], e)}

    async def watch_working(self):
        """adapters with a `working` command are asked every WORK_EVERY which of their sessions are in a turn right
        now: an agent that is not Claude Code shows as working only while it talks to the hub, and a turn that runs
        its own tools for minutes does not (seen with dsh, 2026-12-08)"""
        while True:
            await asyncio.sleep(WORK_EVERY)
            try:
                await self.ask_working()
            except Exception as e:
                self.log('working: %s' % e)

    async def ask_working(self):
        specs = [s for s in adapters.load(self.dirs) if s.get('working')]
        if not specs:
            return
        rows = self.db.execute("SELECT agent, harness FROM agents WHERE agent LIKE 'ext:%' AND harness != '' AND "
                               "last > ?", (time.time() - WORK_SEEN,)).fetchall()
        for spec in specs:
            mine = {a.split('#', 1)[1]: a for a, h in rows if '#' in a and adapters.answers(spec, h)}
            if not mine:
                continue
            p = await asyncio.create_subprocess_exec(*adapters.command(spec, 'working'), stdin=subprocess.PIPE,
                                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=spec['_dir'],
                                                     **({'creationflags': 0x08000000} if os.name == 'nt' else {}))
            try:
                out, _ = await asyncio.wait_for(p.communicate(json.dumps({'sessions': sorted(mine)}).encode()), WORK_EVERY)
            except asyncio.TimeoutError:
                p.kill()
                continue
            lines = [x for x in out.decode('utf-8', 'replace').splitlines() if x.strip()]
            got = json.loads(lines[-1]) if lines else {}
            for s in (got.get('working') or []) if got.get('ok') else []:
                if s in mine:
                    self.chat.in_turn[mine[s]] = time.time()

    async def usage(self, max_age=300, harness=None):
        """the adapters' usage reports (kept for 5 minutes: some run the harness's own usage command, which takes
        seconds); harness: run just that one now (the Plan limits button) and keep it with the rest"""
        loop, now = asyncio.get_running_loop(), time.time()
        if harness:
            fresh = await loop.run_in_executor(None, adapters.usage, self.dirs, harness)
            if getattr(self, '_usage', None):
                self._usage = (self._usage[0], [x for x in self._usage[1] if x['harness'] != harness] + fresh)
            return fresh
        if not getattr(self, '_usage', None) or now - self._usage[0] > max_age:
            self._usage = (now, await loop.run_in_executor(None, adapters.usage, self.dirs))
        return self._usage[1]

    def cfg(self):
        try:
            return json.load(open(self.cfg_path, encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def usable(self, harness):
        """the adapter for a harness, if it may be used (an unattended one only with the user's yes)"""
        spec = adapters.find(self.dirs, harness)
        return spec if spec and adapters.allowed(spec, self.cfg()) else None

    def can(self, harness):
        """what waking an agent of this harness can do (the window shows it): a connected pull adapter's own word,
        else the manifest's; [] = notification only"""
        spec = adapters.find(self.dirs, harness)
        if spec and not adapters.allowed(spec, self.cfg()):
            return [], False
        subs = self.subs.get(harness) or []
        if not subs and spec:
            subs = self.subs.get(spec['harness']) or []
        if subs:
            return sorted({c for _, cn, _v in subs for c in cn}), True
        return adapters.can(spec, self.cfg()) if spec and spec.get('kind', 'push') == 'push' else [], False

    def finish(self, wid, ok, mode, error=None):
        self.db.execute('UPDATE wakes SET done=?, ok=?, mode=?, error=? WHERE id=?',
                        (time.time(), int(bool(ok)), mode, (str(error)[:300] if error else None), wid))
        self.db.commit()
        self.log('wake #%d: %s%s' % (wid, mode or ('ok' if ok else 'failed'), (' (%s)' % error) if error else ''))

    # -- the pull adapters' side (hub.py wake-listen / wake-ack) ----------------------------------------------------
    async def serve_listener(self, harness, can, send, gone, via=''):
        """a pull adapter is connected: send it the requests for its harness until it goes away (via: which helper
        it is, recorded on each wake it takes)"""
        q = asyncio.Queue()
        entry = (q, tuple(can), via)
        self.subs.setdefault(harness, []).append(entry)
        try:
            await send({'ok': True, 'harness': harness})
            while not gone.done():
                get = asyncio.ensure_future(q.get())
                await asyncio.wait({get, gone}, return_when=asyncio.FIRST_COMPLETED)
                if not get.done():
                    get.cancel()
                    break
                await send({'wake': get.result()})
        finally:
            self.subs.get(harness, []).remove(entry)

    def ack(self, wid, ok, mode, error=None, open_link=None):
        fut = self.acks.get(int(wid))
        if not fut or fut.done():
            return False
        fut.set_result({'ok': bool(ok), 'mode': mode, 'error': error, 'open': open_link})
        return True

    # -- the fallback: a desktop notification -------------------------------------------------------------------------
    def notify(self, req, open_link=None):
        if not self.notify_on:
            return
        self.toasts.append((req, open_link))
        if len(self.toasts) == 1:                    # (several at once: one notification)
            asyncio.get_running_loop().call_later(2.0, self.flush)

    def flush(self):
        items, self.toasts = self.toasts, []
        if not items:
            return
        req, link = items[0]
        names = []
        for r, _ in items:
            if r['name'] not in names:
                names.append(r['name'])
        if len(names) == 1:
            title = '@%s has mail in #%s' % (names[0], req['room'])
            body = '%s: %s' % (req['sender'], req['preview'][:140])
        else:
            title = '%d sessions have mail' % len(names)
            body = ', '.join('@' + n for n in names[:6])
        page = 'http://127.0.0.1:%d/#chat/%s' % (self.http_port, urllib.parse.quote(req['room']))
        link = link if len(names) == 1 else None
        if link and link.get('hint'):
            body = body + '\n' + link['hint']
        elif len(names) == 1 and req.get('hint'):
            body = body + '\n' + req['hint']
        try:
            show_toast(title, body, page, link)
        except Exception as e:
            self.log('wake: no notification (%s)' % e)


def _x(s):
    return (str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;'))


def show_toast(title, body, page, open_link=None):
    """a desktop notification; a click opens the room in the browser, a button opens the session (open_link: {link,
    label, hint} from the adapter's answer; the hint is already in the body)"""
    if os.name != 'nt':
        subprocess.Popen(['notify-send', '-a', 'Roostry', title, body], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return
    actions = ('<actions><action content="%s" activationType="protocol" arguments="%s"/>'
               '<action content="Open Roostry" activationType="protocol" arguments="%s"/></actions>'
               % (_x(open_link.get('label') or 'Open the session'), _x(open_link['link']), _x(page))) if open_link else ''
    lines = ''.join('<text>%s</text>' % _x(t) for t in body.split('\n')[:2])
    xml = ('<toast activationType="protocol" launch="%s"><visual><binding template="ToastGeneric"><text>%s</text>'
           '%s</binding></visual>%s</toast>' % (_x(page), _x(title), lines, actions))
    app = APP_ID if os.path.exists(os.path.join(os.environ.get('APPDATA', ''), 'Microsoft', 'Windows', 'Start Menu',
                                                'Programs', 'Roostry.lnk')) else PS_APP_ID
    ps = ('[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] '
          '| Out-Null; [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType=WindowsRuntime] | Out-Null; '
          '$x = New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml($env:ROOSTRY_TOAST); '
          '[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:ROOSTRY_APPID).Show('
          '[Windows.UI.Notifications.ToastNotification]::new($x))')
    subprocess.Popen(['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
                     env=dict(os.environ, ROOSTRY_TOAST=xml, ROOSTRY_APPID=app), creationflags=0x08000000,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
