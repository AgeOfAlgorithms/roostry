"""schedules.py - scheduled tasks. At the times a schedule names, the hub posts the task in #schedules (as Ami) and pings
the agent it is for: a listening session wakes at once, any other one gets it from its hooks at its next turn. As
often as every minute. No model calls here: the orchestrator (or the user, or any agent) turns "check the queue every
morning" into a schedule; the hub only keeps time.

A schedule whose previous task the agent has not picked up yet skips that run (counted), so a closed session does
not come back to a pile of the same task. A schedule for Ami follows the role, whichever session holds it.

When, as text (`describe` gives it back in words):
    every 5m | every 2h | every 1d | every minute | every hour     (at least one minute)
    daily 09:00 | weekdays 18:30 | weekends 10:00 | mon,wed,fri 09:00 | mon-fri 08:00,12:00
    at 17:45 | at 2026-12-24 09:00 | in 20m | in 2h                (once: kept as the date and time it comes to, so
                                                                    it runs one time and is then shown as done)
    */15 * * * *                                                    (cron: minute hour day month weekday, 0 = Sunday)
"""
import datetime as dt
import re
import time

from aiohttp import web

DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']
UNITS = {'s': 1, 'sec': 1, 'secs': 1, 'second': 1, 'seconds': 1, 'm': 60, 'min': 60, 'mins': 60, 'minute': 60, 'minutes': 60, 'h': 3600, 'hr': 3600, 'hrs': 3600,
         'hour': 3600, 'hours': 3600, 'd': 86400, 'day': 86400, 'days': 86400}
BOSS = 'orchestrator'


def _field(text, lo, hi):
    out = set()
    for part in text.split(','):
        m = re.fullmatch(r'(\*|\d+(?:-\d+)?)(?:/(\d+))?', part)
        if not m:
            raise ValueError('"%s" is not a cron field' % text)
        if m.group(1) == '*':
            a, b = lo, hi
        elif '-' in m.group(1):
            a, b = map(int, m.group(1).split('-'))
        else:
            a = b = int(m.group(1))
        step = int(m.group(2) or 1)
        if not (lo <= a <= hi and lo <= b <= hi) or a > b or step < 1:
            raise ValueError('"%s" is out of range (%d-%d)' % (text, lo, hi))
        if m.group(2) and a == b:
            b = hi
        out.update(range(a, b + 1, step))
    return out


def _days(text):
    """'weekdays', 'mon,wed', 'mon-fri' -> set of Python weekdays (Monday = 0)"""
    if text in ('daily', 'every day', 'everyday'):
        return set(range(7))
    if text == 'weekdays':
        return set(range(5))
    if text == 'weekends':
        return {5, 6}
    out = set()
    for part in text.split(','):
        ends = part.split('-')
        if not all(e[:3] in DAYS for e in ends) or len(ends) > 2:
            raise ValueError('"%s" is not a day' % part)
        a, b = DAYS.index(ends[0][:3]), DAYS.index(ends[-1][:3])
        out.update(range(a, b + 1) if a <= b else list(range(a, 7)) + list(range(0, b + 1)))
    return out


def parse(spec, now=None):
    """-> {'every': secs} | {'once': ts} | {'cron': (mins, hours, doms, months, weekdays)}; ValueError if not understood"""
    s = re.sub(r'\s+', ' ', str(spec or '').strip().lower())
    now = now or time.time()
    m = re.fullmatch(r'every (?:(\d+) ?)?([a-z]+)', s)
    if m and m.group(2) in UNITS:
        secs = int(m.group(1) or 1) * UNITS[m.group(2)]
        if secs < 60:
            raise ValueError('as often as every minute, not more')
        return {'every': secs}
    m = re.fullmatch(r'in (\d+) ?([a-z]+)', s)
    if m and m.group(2) in UNITS:
        return {'once': now + int(m.group(1)) * UNITS[m.group(2)]}
    m = re.fullmatch(r'(?:once )?(?:at |on )?(?:(\d{4}-\d{2}-\d{2})(?: at |t| ))?(\d{1,2}):(\d{2})(?::(\d{2}))?', s)
    if m and (m.group(1) or s.startswith(('once ', 'at '))):
        hh, mm, ss = int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)
        if hh > 23 or mm > 59 or ss > 59:
            raise ValueError('not a time of day')
        if m.group(1):
            try:
                t = dt.datetime.strptime(m.group(1), '%Y-%m-%d').replace(hour=hh, minute=mm, second=ss)
            except ValueError:
                raise ValueError('"%s" is not a date' % m.group(1))
        else:
            t = dt.datetime.fromtimestamp(now).replace(hour=hh, minute=mm, second=ss, microsecond=0)
            if t.timestamp() <= now:
                t += dt.timedelta(days=1)
        return {'once': t.timestamp()}
    m = re.fullmatch(r'([a-z,\- ]+?) (?:at )?((?:\d{1,2}:\d{2},?)+)', s)
    if m and not re.fullmatch(r'[\d*/,\- ]+', s):
        days, hours, mins = _days(m.group(1).replace(' ', '')), set(), set()
        times = [t for t in m.group(2).split(',') if t]
        pairs = [tuple(map(int, t.split(':'))) for t in times]
        if any(h > 23 or mi > 59 for h, mi in pairs):
            raise ValueError('not a time of day')
        return {'cron': None, 'days': days, 'times': sorted(pairs)}
    parts = s.split(' ')
    if len(parts) == 5:
        f = [_field(parts[0], 0, 59), _field(parts[1], 0, 23), _field(parts[2], 1, 31), _field(parts[3], 1, 12),
             {d % 7 for d in _field(parts[4], 0, 7)}]
        return {'cron': f}
    raise ValueError('did not understand "%s" (try: every 10m, daily 09:00, weekdays 18:30, at 17:45, in 20m, '
                     'or a cron line like */15 * * * *)' % spec)


def next_run(p, after):
    """the first time after `after` (a timestamp) that the schedule fires, or None (a one-off that is over)"""
    if 'every' in p:
        return after + p['every']
    if 'once' in p:
        return p['once'] if p['once'] > after else None
    t = dt.datetime.fromtimestamp(after).replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    if p.get('times'):                                     # (named days at times of day)
        for _ in range(8):
            for hh, mm in p['times']:
                c = t.replace(hour=hh, minute=mm)
                if c >= t and c.weekday() in p['days']:
                    return c.timestamp()
            t = (t + dt.timedelta(days=1)).replace(hour=0, minute=0)
        return None
    mins, hours, doms, months, dows = p['cron']
    end = t + dt.timedelta(days=400)
    while t < end:
        if t.month not in months:
            t = (t.replace(day=1) + dt.timedelta(days=32)).replace(day=1, hour=0, minute=0)
            continue
        if t.day not in doms or (t.weekday() + 1) % 7 not in dows:
            t = (t + dt.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if t.hour not in hours:
            t = (t + dt.timedelta(hours=1)).replace(minute=0)
            continue
        if t.minute not in mins:
            t += dt.timedelta(minutes=1)
            continue
        return t.timestamp()
    return None


def describe(spec):
    try:
        p = parse(spec)
    except ValueError:
        return str(spec)
    if 'every' in p:
        s = p['every']
        for unit, n in (('day', 86400), ('hour', 3600), ('minute', 60)):
            if s % n == 0:
                k = s // n
                return 'every %s' % unit if k == 1 else 'every %d %ss' % (k, unit)
    if 'once' in p:
        t = dt.datetime.fromtimestamp(p['once'])
        return 'once, %s %d %s%s' % (t.strftime('%b'), t.day, '' if t.year == dt.datetime.now().year else '%d ' % t.year,
                                     t.strftime('%H:%M'))
    if p.get('times'):
        d = p['days']
        days = ('every day' if len(d) == 7 else 'weekdays' if d == set(range(5)) else 'weekends' if d == {5, 6}
                else ', '.join(DAYS[i].capitalize() for i in sorted(d)))
        return '%s at %s' % (days, ', '.join('%02d:%02d' % t for t in p['times']))
    return 'cron ' + str(spec).strip()


class Sched:
    def __init__(self, hub):
        self.hub, self.db = hub, hub.db
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS schedules (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, what TEXT,
                spec TEXT, next REAL, last REAL, runs INT DEFAULT 0, skipped INT DEFAULT 0, by TEXT, created REAL,
                paused INT DEFAULT 0, last_msg INT);
        ''')
        self.db.commit()

    # -- keeping them ----------------------------------------------------------------------------------------------
    def target(self, handle):
        """a name -> the agent id a schedule is stored for (BOSS for Ami, so it follows the role)"""
        chat, h = self.hub.chat, str(handle or '').strip().lstrip('@')
        if h.lower() in (chat.boss_name().lower(), 'orchestrator', 'ami'):
            return BOSS
        a = chat.resolve(h) if h else None
        return BOSS if a and a == chat.boss() else a

    def save(self, by, agent, spec, what, sid=None):
        """add a schedule (sid None) or change one. -> (id, error)"""
        what = str(what or '').strip()[:2000]
        a = self.target(agent)
        if not a:
            return None, 'nobody answers to "%s"' % agent
        if not what:
            return None, 'say what the agent is to do'
        try:
            p = parse(spec)
        except ValueError as e:
            return None, str(e)
        nxt = next_run(p, time.time())
        if nxt is None:
            return None, 'that time is over already'
        if 'once' in p:                                  # ("in 20m" and "at 17:45" mean a moment: keep the moment, or
            spec = time.strftime('at %Y-%m-%d %H:%M:%S', time.localtime(nxt))      # reading them again later moves it)
        if sid:
            if not self.db.execute('SELECT 1 FROM schedules WHERE id=?', (sid,)).fetchone():
                return None, 'no schedule #%s' % sid
            self.db.execute('UPDATE schedules SET agent=?, what=?, spec=?, next=?, paused=0 WHERE id=?',
                            (a, what, str(spec).strip(), nxt, sid))
        else:
            sid = self.db.execute('INSERT INTO schedules (agent, what, spec, next, by, created) VALUES (?,?,?,?,?,?)',
                                  (a, what, str(spec).strip(), nxt, by, time.time())).lastrowid
        self.db.commit()
        return sid, None

    def act(self, sid, act):
        r = self.db.execute('SELECT spec FROM schedules WHERE id=?', (sid,)).fetchone()
        if not r:
            return 'no schedule #%s' % sid
        if act == 'delete':
            self.db.execute('DELETE FROM schedules WHERE id=?', (sid,))
        elif act == 'pause':
            self.db.execute('UPDATE schedules SET paused=1 WHERE id=?', (sid,))
        elif act == 'resume':
            try:
                nxt = next_run(parse(r[0]), time.time())
            except ValueError:
                nxt = None
            if nxt is None:
                return 'that schedule has nothing left to run (edit it to give it a new time)'
            self.db.execute('UPDATE schedules SET paused=0, next=? WHERE id=?', (nxt, sid))
        elif act == 'run':
            self.deliver(sid, force=True)
        else:
            return 'unknown action %s' % act
        self.db.commit()
        return None

    def items(self):
        chat, now, out = self.hub.chat, time.time(), []
        for sid, agent, what, spec, nxt, last, runs, skipped, by, created, paused in self.db.execute(
                'SELECT id, agent, what, spec, next, last, runs, skipped, by, created, paused FROM schedules ORDER BY id'):
            out.append({'id': sid, 'agent': chat.handle(agent), 'agent_id': agent, 'boss': agent == BOSS,
                        'what': what, 'spec': spec, 'when': describe(spec), 'next': nxt, 'in': (nxt - now) if nxt else None,
                        'once': describe(spec).startswith('once'), 'last': last, 'runs': runs, 'skipped': skipped, 'paused': bool(paused) or nxt is None,
                        'by': 'you' if by == 'user' else chat.handle(by) if by else '?'})
        return out

    # -- keeping time ----------------------------------------------------------------------------------------------
    def tick(self):
        """from the hub's pump (the database thread), every two seconds at most"""
        now = time.time()
        for (sid,) in self.db.execute('SELECT id FROM schedules WHERE paused=0 AND next IS NOT NULL AND next<=?',
                                      (now,)).fetchall():
            try:
                self.deliver(sid)
            except Exception as e:                       # (one broken schedule must not stop the others)
                self.db.execute('UPDATE schedules SET paused=1 WHERE id=?', (sid,))
                self.hub.log('schedule %s: %r' % (sid, e)) if hasattr(self.hub, 'log') else None
        self.db.commit()

    def deliver(self, sid, force=False):
        chat, now = self.hub.chat, time.time()
        agent, what, spec, nxt, last_msg, runs = self.db.execute(
            'SELECT agent, what, spec, next, last_msg, runs FROM schedules WHERE id=?', (sid,)).fetchone()
        p = parse(spec)
        if not force:                                    # (the next time; a hub that was down skips what it missed)
            later = None if 'once' in p else next_run(p, max(now, nxt or now) if 'every' not in p else nxt)
            while later is not None and later <= now:
                later = next_run(p, later)
            self.db.execute('UPDATE schedules SET next=? WHERE id=?', (later, sid))
        who = chat.boss() if agent == BOSS else agent
        if last_msg and self.db.execute('SELECT 1 FROM inbox WHERE agent=? AND msg=? AND read IS NULL',
                                        (who, last_msg)).fetchone():
            self.db.execute('UPDATE schedules SET skipped=skipped+1 WHERE id=?', (sid,))
            if force:                                    # (run now while the last run is unread: wake the agent for
                chat.nudge(who, last_msg, 'schedule')    #  that one again, no second message)
            return None
        room = chat.room('schedules')
        if not room:
            chat.new_room('system', 'schedules', 'Scheduled tasks: what each agent was asked to do, and when.', [])
            room = chat.room('schedules')
        mid = chat.say_as_pip(room['id'], '@%s scheduled task #%d (%s, run %d):\n\n%s' % (
            chat.handle(agent), sid, describe(spec), runs + 1, what))
        chat.ping(who, mid, 'schedule')
        self.db.execute('UPDATE schedules SET last=?, runs=runs+1, last_msg=? WHERE id=?', (now, mid, sid))
        return mid

    # -- the wire and the window -----------------------------------------------------------------------------------
    async def op(self, msg, reader, writer):
        import json

        async def reply(obj):
            writer.write((json.dumps(obj) + '\n').encode())
            await writer.drain()
        op, me = msg.get('op'), self.hub.chat.identify(msg)
        if op == 'sched.save':
            sid, err = self.save(me, msg.get('target'), msg.get('when'), msg.get('what'), msg.get('id'))
            await reply({'error': err} if err else {'ok': True, 'id': sid,
                                                    'item': next(i for i in self.items() if i['id'] == sid)})
        elif op == 'sched.list':
            await reply({'items': self.items()})
        elif op == 'sched.act':
            err = self.act(int(msg.get('id') or 0), str(msg.get('act') or ''))
            await reply({'error': err} if err else {'ok': True})
        elif op == 'sched.preview':
            await reply(self.preview(msg.get('when')))
        else:
            await reply({'error': 'unknown op %s' % op})

    def preview(self, spec):
        try:
            p = parse(spec)
        except ValueError as e:
            return {'ok': False, 'error': str(e)}
        runs, t = [], time.time()
        for _ in range(3):
            t = next_run(p, t)
            if t is None:
                break
            runs.append(t)
        return {'ok': True, 'when': describe(spec), 'runs': runs}

    def routes(self):
        def guard(req):
            return req.headers.get('X-Hub') == '1'

        async def listing(_):
            return web.json_response({'items': self.items()}, headers={'Cache-Control': 'no-store'})

        async def save(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            sid, err = self.save('user', b.get('agent'), b.get('when'), b.get('what'), b.get('id'))
            return web.json_response({'ok': not err, 'error': err, 'id': sid})

        async def act(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            err = self.act(int(b.get('id') or 0), str(b.get('act') or ''))
            return web.json_response({'ok': not err, 'error': err})

        async def preview(req):
            return web.json_response(self.preview(req.query.get('when') or ''))

        return [web.get('/api/schedules', listing), web.post('/api/schedules/save', save),
                web.post('/api/schedules/act', act), web.get('/api/schedules/preview', preview)]
