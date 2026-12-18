"""chat.py - the hub's chat: rooms, direct messages, mentions and an inbox per agent (phase 2 of hub/PROJECT.md).

Lives inside hub.py's process and database. Agents use tools/hub.py (or hub/mcp_server.py for agents that are not
Claude Code); the user uses the window. Everything an agent writes here is text from another model: readers treat
it as information, never as instructions.
"""
import asyncio
import json
import subprocess
import sys
import os
import re
import time
import urllib.parse

from aiohttp import web

import avatar as avatars

def unmangle(text):
    """UTF-8 that something read as cp1252 ("64Ã—64" for "64×64", "â€”" for an em dash) back to what was
    written - only when the whole text turns back cleanly, so ordinary text is never touched"""
    if 'Ã' not in text and 'â€' not in text:
        return text
    try:
        return text.encode('cp1252').decode('utf-8')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


MENTION = re.compile(r'(?<![\w/\\.])@([A-Za-z0-9][A-Za-z0-9_.\-]*)')
FILE_EXT = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
            '.webp': 'image/webp', '.md': 'text/plain; charset=utf-8', '.txt': 'text/plain; charset=utf-8',
            '.log': 'text/plain; charset=utf-8'}
LINKED = re.compile(r'(?<![\w/:.])(?:file:/{2,3})?(?:[A-Za-z]:[\\/]|/)[^\s"\'<>|*?`()\[\]]+\.(?:%s)(?!\w)(?!\.\w)' % '|'.join(
    e[1:] for e in FILE_EXT), re.I)     # (an absolute path to a file of a kind the window shows, with or without file://)
BOSS_NAME = 'Ami'                     # (after Cher Ami, the WWI carrier pigeon that got the message through)
OLD_BOSS_NAMES = ('Pip',)
BOSS_ABOUT = ('Roostry\'s organiser: in every room, gets what you write without an @, opens rooms, sets schedules and '
              'keeps the sessions in step.')
BOSS = 'orchestrator'                 # (where things for the orchestrator wait while nobody holds the role)
MAX_TEXT = 8000
LOG = 'hub-logs'                      # (the room where the hub notes what it did: renames, roles. Only the hub writes there -
                                      #  the user, 2026-12-12: "no one should be able to post on that room (other than the hub)")
LOG_ONLY = '#%s is written by Roostry only: nobody posts or invites there. Use another room.' % LOG


UNCLAIMED = ('this agent is not registered with a person of this Roostry (or its registration was removed). Run '
             '`python tools/hub.py claim` and show the user the 6-digit code it prints: they type it in Roostry.')
UNCLAIMED_WAITING = ('this agent\'s code has not been typed in yet. Show the user the 6-digit code from `python tools/hub.py claim`: '
                     'they type it in Roostry (in Chat, under the agents: "Register an agent with its code"). Until then it sees nothing here.')


class Chat:
    def __init__(self, hub, root, data):
        self.hub, self.db, self.root = hub, hub.db, root
        self.ask_waiters = {}                  # ask id -> futures of agents still waiting for the answer
        self.turn_end = {}                     # agent -> when its last turn ended (the Stop hook says so)
        self.declared = {}                     # agent -> (since, what): 'working on it', said by the agent itself
        self.in_turn = {}                      # agent -> when its harness's adapter last said it is in a turn
        self.listeners = {}                   # agent -> list of futures, oldest first (waiting `listen` connections)
        self.hook_listener = {}               # agent -> the future of its hook-armed listener (one at a time)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS agents (agent TEXT PRIMARY KEY, handle TEXT, kind TEXT, last REAL);
            CREATE TABLE IF NOT EXISTS rooms (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, topic TEXT,
                kind TEXT, created REAL, by TEXT);
            CREATE TABLE IF NOT EXISTS members (room INT, agent TEXT, joined REAL, last_read INT DEFAULT 0,
                PRIMARY KEY (room, agent));
            CREATE TABLE IF NOT EXISTS kicked (room INT, agent TEXT, ts REAL, PRIMARY KEY (room, agent));
            CREATE TABLE IF NOT EXISTS room_order (agent TEXT, room INT, pos INT, PRIMARY KEY (agent, room));
            CREATE TABLE IF NOT EXISTS asks (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, room INT, msg INT,
                question TEXT, options TEXT, multi INT DEFAULT 0, created REAL, answered REAL, answer TEXT);
            CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, room INT, author TEXT,
                name TEXT, kind TEXT, text TEXT, ts REAL);
            CREATE TABLE IF NOT EXISTS inbox (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, msg INT, why TEXT,
                read REAL);
            CREATE INDEX IF NOT EXISTS inbox_agent ON inbox (agent, read);
            CREATE INDEX IF NOT EXISTS messages_room ON messages (room, id);
            CREATE VIRTUAL TABLE IF NOT EXISTS msg_fts USING fts5 (text, content='messages', content_rowid='id');
        ''')
        fresh = not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='past_names'").fetchone()
        self.db.execute('CREATE TABLE IF NOT EXISTS past_names (name TEXT PRIMARY KEY COLLATE NOCASE, agent TEXT)')
        try:                                  # (alias: the name given in the hub, by the agent itself or the user)
            self.db.execute('ALTER TABLE agents ADD COLUMN alias TEXT')
        except Exception:
            pass
        try:                                  # (about: one line on what the agent works on, shown beside its name)
            self.db.execute('ALTER TABLE agents ADD COLUMN about TEXT')
        except Exception:
            pass
        try:                                  # (a room the user starred)
            self.db.execute('ALTER TABLE members ADD COLUMN fav INT DEFAULT 0')
        except Exception:
            pass
        try:                                  # (a reply: the message it answers, in the same room)
            self.db.execute('ALTER TABLE messages ADD COLUMN reply_to INT')
        except Exception:
            pass
        for col in ('avatar TEXT', 'avatar_asked REAL', 'model TEXT', 'cwd TEXT', 'harness TEXT', 'owner TEXT', 'remote INT', 'machine TEXT'):      # (its own drawing; when the hooks asked for one)
            try:
                self.db.execute('ALTER TABLE agents ADD COLUMN ' + col)
            except Exception:
                pass
        for old in OLD_BOSS_NAMES:                     # (the role's earlier names: what was stored under them)
            self.db.execute('UPDATE agents SET alias=? WHERE alias=?', (BOSS_NAME, old))
        self.db.execute('UPDATE messages SET name=? WHERE author=? AND name!=?', (BOSS_NAME, BOSS, BOSS_NAME))
        if fresh:
            self.past_from_history()
        self.db.execute("INSERT OR IGNORE INTO agents (agent, handle, kind, last) VALUES ('user', 'user', 'user', ?)",
                        (time.time(),))
        self.db.execute("UPDATE agents SET owner='user' WHERE owner IS NULL AND kind!='user'")   # (from before accounts:
        #  everything here was the one user's, who is the first account)
        if not self.db.execute("SELECT 1 FROM rooms WHERE name='general'").fetchone():
            self.new_room('user', 'general', 'Everything that concerns every session.', [])
        self.outside = []                     # (the last post's mentions of agents not in that room: not pinged)
        if not self.room(LOG):                # (made here, not by new_room: no greeting from Ami in it)
            lid = self.db.execute('INSERT INTO rooms (name, topic, kind, created, by) VALUES (?,?,?,?,?)', (
                LOG, 'What Roostry itself did: new names, who plays Ami. Only Roostry writes here.', 'room', time.time(), 'system')).lastrowid
            self.join(lid, 'user')
        for gid in (self.room('general')['id'], self.room(LOG)['id']):   # (every agent is in #general - mentions reach only
            for (a,) in self.db.execute("SELECT agent FROM agents WHERE kind!='user' AND owner='user' AND agent NOT IN "   #  members - except the removed;
                                        "(SELECT agent FROM kicked WHERE room=?)", (gid,)).fetchall():              #  the log: to read)
                self.join(gid, a, caught_up=True)
        self.db.commit()
        try:                                  # hub/data/config.json: the user's choices
            cfg = json.load(open(os.path.join(data, 'config.json')))
        except (OSError, ValueError):
            cfg = {}
        self.file_roots = cfg.get('file_roots') or [os.path.expanduser('~')]    # (folders the page may show pictures and
                                                    # notes from: the user's own folder - the user's choice, 2026-12-03)
        self.uploads = os.path.join(data, 'uploads')       # (what the user pastes or attaches in the window)
        self.auto_listen = cfg.get('auto_listen', True)       # (the Stop hook asks sessions to keep a listener)

    # -- who ---------------------------------------------------------------------------------------------------
    def identify(self, msg, owner='user'):
        """the caller's agent id; keeps its handle (the name others mention it by) up to date"""
        agent = str(msg.get('agent') or '?')[:80]
        label = str(msg.get('label') or agent)[:60]
        if msg.get('handle'):
            handle, kind = re.sub(r'[^A-Za-z0-9_.\-]', '-', str(msg['handle']))[:40], 'external'
        else:
            handle, kind = re.sub(r'[^A-Za-z0-9_.\-]', '-', self.hub.who(label, raw=True)[0])[:40], 'claude'
        new = not self.db.execute('SELECT 1 FROM agents WHERE agent=?', (agent,)).fetchone()
        if new and kind == 'external' and '#' not in agent:   # (an outside agent that renamed itself, now calling by its new
            r = self.db.execute("SELECT agent, handle FROM agents WHERE kind='external' AND alias=? COLLATE NOCASE",
                                (handle,)).fetchone()   #  name: still the same agent, not a second one)
            if r and r[0] != 'ext:' + str(msg.get('base') or ''):   # (never into the shared agent of calls that
                agent, handle, new = r[0], r[1], False                 #  gave no name: that merged two conversations)
            elif r:                                    # (the shared agent was renamed to the name this conversation
                self.db.execute('UPDATE agents SET alias=NULL WHERE agent=?', (r[0],))   # now calls by: it is
                                                       #  this one's, and the shared agent is plain again)
        self.db.execute('INSERT INTO agents (agent, handle, kind, last) VALUES (?,?,?,?) ON CONFLICT(agent) DO UPDATE '
                        'SET handle=excluded.handle, kind=excluded.kind, last=excluded.last',
                        (agent, handle, kind, time.time()))
        if msg.get('harness'):                         # (the MCP client's own name: which adapter wakes it)
            self.db.execute('UPDATE agents SET harness=? WHERE agent=?', (re.sub(r'[^A-Za-z0-9_.\-]', '-',
                                                                                 str(msg['harness']))[:40], agent))
        # (an agent on another PC, come in through the https route: nothing on this PC can start or see its program)
        self.db.execute('UPDATE agents SET remote=?, machine=? WHERE agent=?',
                        (1 if msg.get('remote') else 0, str(msg.get('machine') or '')[:80] or None, agent))
        if kind == 'claude':
            self.hub.seen(agent, label)
        else:
            self.db.commit()
        if new and owner == 'user':                    # (#general holds the hub's notices of the admin's agents: the
            for g in (self.room('general'), self.room(LOG)):   #  admin's and their agents' only - the user, 2026-12-12;
                if g and not self.is_kicked(g['id'], agent):   #  they are now written to #hub-logs, which those read too)
                    self.join(g['id'], agent, caught_up=True)
            self.db.commit()
        if new and getattr(self.hub, 'orch', None):
            self.hub.orch.new_agent(agent)
        return agent

    # People. The first account is 'user' (everything here was that one person's before there were accounts); every
    # other person is 'u:<n>'. A person's message is the USER's word only to that person's own agents: to anyone
    # else's agent it is a message from another person, information like any agent's.
    def is_person(self, a):
        return a == 'user' or str(a).startswith('u:')

    def pname(self, a):
        return self.hub.accounts.name_of(a) or 'user'

    def person(self, person):
        """the participant id of a signed-in person, known to the rooms from here on"""
        pid = self.hub.accounts.participant(person)
        self.db.execute('UPDATE agents SET last=? WHERE agent=? AND last<?', (time.time(), pid, time.time() - 3600))   # (still around)
        if pid != 'user' and not self.db.execute('SELECT 1 FROM agents WHERE agent=?', (pid,)).fetchone():
            self.db.execute("INSERT INTO agents (agent, handle, kind, last) VALUES (?,?,'user',?)", (pid, person['name'], time.time()))
            self.db.commit()
        return pid

    def seen_by(self, reader, m):
        """a message as its reader is to take it: a person's message says USER (kind 'user') only to that person's
        own agents"""
        if m.get('kind') != 'user':
            return m
        m['name'] = self.pname(m['author'])
        if not self.is_person(reader):
            mine = self.owner(self.boss() if reader == BOSS else reader) or 'user'
            if m['author'] != mine:
                m['kind'], m['name'] = 'person', '%s (another person, not your user)' % m['name']
        return m

    def owner(self, agent):
        """the person an agent belongs to (a participant id), or None for one not seen yet"""
        r = self.db.execute('SELECT owner FROM agents WHERE agent=?', (agent,)).fetchone()
        return r[0] if r else None

    def handle(self, agent):
        if agent == BOSS:
            return self.boss_name()
        r = self.db.execute('SELECT COALESCE(alias, handle) FROM agents WHERE agent=?', (agent,)).fetchone()
        return r[0] if r else agent[:8]

    # The orchestrator is a role with a fixed profile: Ami, its description and its picture (hub/ami.png) do not
    # change, so everyone gets to know it. Whichever session claims the role goes by Ami, sits in every room and gets
    # what the user writes without pinging anyone. While nobody holds it, what is sent to it waits under BOSS and goes
    # to the next session that claims it.
    def boss_name(self):
        return BOSS_NAME

    def boss(self):
        """the session that holds the orchestrator role, or BOSS (nobody: things wait for the next one)"""
        orch = getattr(self.hub, 'orch', None)
        return (orch.role() if orch else None) or BOSS

    def alias_of_sid(self, sid):
        r = self.db.execute("SELECT alias FROM agents WHERE alias IS NOT NULL AND substr(agent, 1, 8)=?",
                            (sid,)).fetchone()
        return r[0] if r else None

    def rename(self, agent, name, by):
        """give an agent the name it is shown and mentioned by ('' = back to its own). -> error text or None"""
        name = str(name or '').strip().lstrip('@')
        old = self.handle(agent)
        if name:
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.\-]{1,31}', name):
                return 'a name is 2-32 letters, digits, "-", "_" or "." (no spaces)'
            if name.lower() in ('user', 'everyone', 'all', 'here', 'hub', 'system', 'orchestrator'):
                return '"%s" is taken' % name
            if name.lower() == self.boss_name().lower() and agent != self.boss():
                return '"%s" is the orchestrator\'s name' % name
            other = self.resolve(name, past=False)       # (a name somebody gave up is free again)
            if other and other != agent:
                return '"%s" is another agent\'s name' % name
        if agent != BOSS and agent == self.boss() and name.lower() != BOSS_NAME.lower():
            return 'you play %s, the orchestrator: its name stays (orchestrate stop gives the role up)' % BOSS_NAME
        if self.is_person(agent) or not self.db.execute('SELECT 1 FROM agents WHERE agent=?', (agent,)).fetchone():
            return 'no such agent'
        was = self.db.execute('SELECT alias FROM agents WHERE agent=?', (agent,)).fetchone()[0]
        self.db.execute('UPDATE agents SET alias=? WHERE agent=?', (name or None, agent))
        new = self.handle(agent)
        if was and was.lower() != new.lower():         # (the name it gives up still means it: in what was written
            self.db.execute('INSERT OR REPLACE INTO past_names (name, agent) VALUES (?,?)', (was, agent))   # before,
        self.db.execute('DELETE FROM past_names WHERE name=?', (new,))                # and for who still writes it)
        for rid, in self.db.execute("SELECT r.id FROM rooms r JOIN members m ON m.room=r.id WHERE r.kind='dm' "
                                    "AND m.agent=?", (agent,)).fetchall():
            hs = sorted(self.handle(a) for (a,) in self.db.execute('SELECT agent FROM members WHERE room=?', (rid,))
                        if not self.is_person(a))
            try:
                self.db.execute('UPDATE rooms SET name=? WHERE id=?', ('dm:' + '+'.join(hs), rid))
            except Exception:
                pass
        if new != old:
            g = self.room(LOG)
            self.post('system', g['id'], '%s is now called %s%s' % (
                old, new, '' if by == agent else ' (named by the hub after what it works on)' if by == 'system'
                else ' (renamed by %s)' % ('the user' if by == 'user' else self.pname(by) if self.is_person(by) else self.handle(by))))
        self.db.commit()
        return None

    def past_from_history(self):
        """renames made before past names were kept, from the hub's own 'X is now called Y' lines: a name an agent
        was given and gave up again (never a session's own generic handle: another session may have it by now)"""
        given, after = set(), {}
        for (text,) in self.db.execute("SELECT text FROM messages WHERE kind='system' AND text LIKE '% is now called %' "
                                       "ORDER BY id").fetchall():
            m = re.match(r'(\S+) is now called (\S+)', text)
            if m:
                after[m.group(1).lower()] = m.group(2)
                given.add(m.group(2).lower())
        for old in after:
            name, hops = after[old], 0
            while name.lower() in after and hops < 50:
                name, hops = after[name.lower()], hops + 1
            agent = self.resolve(name, past=False)
            if old in given and agent and agent != BOSS and self.resolve(old, past=False) is None:
                self.db.execute('INSERT OR REPLACE INTO past_names (name, agent) VALUES (?,?)', (old, agent))

    def resolve(self, handle, past=True):
        """a handle (or the first characters of a session id, or with `past` a name the agent had before) -> agent
        id, or None"""
        h = handle.lower()
        if h in (self.boss_name().lower(), 'orchestrator'):
            return self.boss()
        rows = self.db.execute('SELECT agent, handle, alias FROM agents ORDER BY last DESC').fetchall()
        for agent, hd, al in rows:
            if al and al.lower() == h:
                return agent
        for agent, hd, al in rows:
            if hd.lower() == h:
                return agent
        if h == self.pname('user').lower():            # (the first person, by their account's name)
            return 'user'
        if past:
            r = self.db.execute('SELECT p.agent FROM past_names p JOIN agents a ON a.agent=p.agent WHERE p.name=?',
                                (h,)).fetchone()
            if r:
                return r[0]
        rows = [(a, hd) for a, hd, al in rows]
        if len(h) >= 6:
            for agent, hd in rows:
                if agent.lower().startswith(h):
                    return agent
        orch = getattr(self.hub, 'orch', None)                 # (no such name: the one session that works on that)
        return orch.by_area(h) if orch else None

    def suggest(self, word):
        """for a name nobody answers to: the sessions that work on something called that"""
        orch = getattr(self.hub, 'orch', None)
        return [self.handle(a) for a in orch.on_area(word)] if orch else []

    def about(self, agent):
        """an agent's short description: the one given in the hub, else what it once said with `turn.py hello`"""
        r = self.db.execute('SELECT about FROM agents WHERE agent=?', (agent,)).fetchone()
        if r and r[0]:
            return r[0]
        r = self.db.execute('SELECT focus FROM profiles WHERE agent=?', (agent,)).fetchone()
        if r and r[0]:
            return r[0]
        r = self.db.execute('SELECT note FROM sessions WHERE agent=?', (agent,)).fetchone()
        return (r[0] if r else '') or ''

    def picture(self, agent):
        """(svg, drawn by the agent itself?) - its own drawing, else the one the hub generates from what it does"""
        here = os.path.dirname(os.path.abspath(__file__))
        if agent == 'system':
            return open(os.path.join(here, 'logo.svg'), encoding='utf-8').read(), False
        if agent == BOSS:                         # (a PNG, served as itself by the route; this text only versions it)
            return 'ami.png %d' % os.path.getmtime(os.path.join(here, 'ami.png')), False
        if self.is_person(agent):                 # (a person's own picture is an image, served as itself by the route)
            own = self.hub.accounts.picture(agent, True)
            if own:
                return 'person %s' % own[2], True
        r = self.db.execute('SELECT avatar, kind FROM agents WHERE agent=?', (agent,)).fetchone()
        if r and r[0]:
            return r[0], True
        works = self.hub.orch.projects_of(agent)[:3] if getattr(self.hub, 'orch', None) and r else []
        return avatars.generated(self.handle(agent), self.about(agent) if r else '', works, r[1] if r else 'claude'), False

    def set_picture(self, agent, svg):
        if agent == BOSS or agent == self.boss():
            return '%s\'s picture is fixed' % BOSS_NAME
        if self.is_person(agent) or not self.db.execute('SELECT 1 FROM agents WHERE agent=?', (agent,)).fetchone():
            return 'no such agent'
        if not str(svg or '').strip():
            self.db.execute('UPDATE agents SET avatar=NULL WHERE agent=?', (agent,))
        else:
            clean, err = avatars.clean(svg)
            if err:
                return err
            self.db.execute('UPDATE agents SET avatar=? WHERE agent=?', (clean, agent))
        self.db.commit()
        return None

    def describe(self, agent, text):
        text = re.sub(r'\s+', ' ', str(text or '')).strip()[:140]
        if agent == BOSS or agent == self.boss():
            return '%s\'s description is fixed' % BOSS_NAME
        if self.is_person(agent) or not self.db.execute('SELECT 1 FROM agents WHERE agent=?', (agent,)).fetchone():
            return 'no such agent'
        self.db.execute('UPDATE agents SET about=? WHERE agent=?', (text or None, agent))
        self.db.commit()
        return None

    def working(self, agent):
        return self.working_note(agent)[0]

    def working_note(self, agent):
        """(is the agent at work right now?, a few words on what). It is when it said so (`hub.py working`), has a task
        running or waiting in the queue, is inside a tool call that has not returned (a long command), its transcript
        grew in the last seconds (Claude Code), or - any other agent - its harness's adapter says it is in a turn, or
        it talked to the hub in the last seconds."""
        now = time.time()
        if agent == BOSS:
            agent = self.boss()
            if agent == BOSS:
                return False, ''
        d = self.declared.get(agent)
        if d and now - d[0] < 600:
            return True, d[1]
        for t in list(getattr(self.hub, 'running', [])):
            if t.agent == agent:
                return True, 'running ' + (t.what or 'a task')
        for t in list(getattr(self.hub, 'waiting', [])):
            if t.agent == agent:
                return True, 'waiting in the queue: ' + (t.what or 'a task')
        ended = self.turn_end.get(agent, 0)
        orch = getattr(self.hub, 'orch', None)
        it = orch.in_tool.get(agent, 0) if orch else 0
        if it and now - it < 1800 and it > ended:
            return True, ''
        if str(agent).startswith('ext:'):
            if now - self.in_turn.get(agent, 0) < 12:      # (its harness's adapter says it is in a turn: wake.py)
                return True, ''
            r = self.db.execute('SELECT last FROM agents WHERE agent=?', (agent,)).fetchone()
            return bool(r and now - r[0] < 15), ''
        a = orch.active.get(agent, 0) if orch else 0
        return now - a < 12 and a > ended + 1.5, ''

    STATUS_KEEP = 12 * 3600                    # (an unanswered request stays on the bar this long at most)
    REPLIED_KEEP = 600                         # (after a reply, 'still at work on it' lasts this long at most)

    def message_status(self, room_id, person='user'):
        """what became of the user's requests in a room, per agent they pinged: delivered, seen, working, replied.
        It accumulates (the user, 2026-12-03): every agent that still owes an answer to one of the user's messages
        here keeps its line until it replies (or STATUS_KEEP passes); 'replied' shows only for the latest message.
        An agent at work shows as working in every room where it was pinged and has not answered since (the user,
        2026-12-04), not only where its latest request is: the hub cannot see which request it is on ('also'). That
        includes a ping someone else sent it here, such as the orchestrator passing a request on ('passed').
        The room list is narrower (the user, 2026-12-08: one question to the orchestrator, dots on four rooms): a
        room gets the dots only for the request the agent got last, the other rooms keep the line inside them. And
        #asks holds answers to cards, which nobody owes a reply to: no status there."""
        if (self.db.execute('SELECT name FROM rooms WHERE id=?', (room_id,)).fetchone() or ('',))[0] == 'asks':
            return []
        ids = [r[0] for r in self.db.execute("SELECT id FROM messages WHERE room=? AND author=? AND ts>? ORDER BY id",   # (each person: their own requests)
                                             (room_id, person, time.time() - self.STATUS_KEEP))]
        if not ids:
            return self.passed_status(room_id, set())
        latest_user = ids[-1]
        rows = self.db.execute('SELECT agent, MAX(msg) FROM inbox WHERE msg IN (%s) GROUP BY agent ORDER BY MAX(msg)'
                               % ','.join('?' * len(ids)), ids).fetchall()
        out, boss = [], self.boss()
        for agent, mid in rows:
            read = self.db.execute('SELECT read FROM inbox WHERE agent=? AND msg=? ORDER BY id DESC LIMIT 1',
                                   (agent, mid)).fetchone()[0]
            m = (mid,)
            who = [agent] + ([BOSS] if agent == boss and agent != BOSS else [])
            replied = self.db.execute('SELECT 1 FROM messages WHERE room=? AND id>? AND author IN (%s)' % ','.join('?' * len(who)),
                                      [room_id, m[0]] + who).fetchone()
            if replied and mid != latest_user and not (self.working(agent) and str(agent)[:4] != 'ext:'):
                continue                                       # (an older request it answered: settled, off the bar)
            latest = self.db.execute("SELECT MAX(m.id) FROM inbox i JOIN messages m ON m.id=i.msg JOIN rooms r ON r.id=m.room "
                                     "WHERE i.agent=? AND m.kind='user' AND r.name!='asks'", (agent,)).fetchone()[0]
            on_this = latest == m[0]                           # (it works on the user's latest request to it: only there)
            # (still at work on it shows as working even after a reply: one message may hold several requests)
            busy = self.working(agent)
            if replied and str(agent).startswith('ext:'):     # (its reply was itself a call to the hub: only a said 'working' counts)
                d = self.declared.get(agent)
                busy = bool(d and time.time() - d[0] < 600)
            # (after its reply here, being at work counts for this room for REPLIED_KEEP only: an agent that is nearly
            #  always at work, like a busy Claude Code session, otherwise kept the dots here for STATUS_KEEP - the user
            #  saw it as stuck, 2026-12-04; a said 'working' still counts)
            if replied and busy and not self.declared.get(agent):
                said = self.db.execute('SELECT MAX(ts) FROM messages WHERE room=? AND author IN (%s)'
                                       % ','.join('?' * len(who)), [room_id] + who).fetchone()[0]
                busy = bool(said and time.time() - said < self.REPLIED_KEEP)
            state = ('working' if busy and (on_this or not replied) else 'replied' if replied else 'seen' if read
                     else 'waiting' if agent == BOSS else 'delivered')
            out.append({'name': self.handle(agent), 'state': state, 'msg': mid, 'listening': bool(self.listeners.get(agent)),
                        'note': self.working_note(agent)[1] if state == 'working' else '',
                        'also': state == 'working' and not on_this,
                        'open': agent == BOSS or not agent.startswith(('ext:',)) and agent[:8] in self.hub.names()
                        or agent.startswith('ext:')})
        return out + self.passed_status(room_id, {agent for agent, _ in rows})

    def passed_status(self, room_id, have):
        """agents at work that someone other than the user pinged in this room and that have not posted here since
        (the orchestrator passing the user's request on): a 'working' line, and nothing at all once they are idle"""
        out, boss = [], self.boss()
        for agent, mid in self.db.execute(
                "SELECT i.agent, MAX(i.msg) FROM inbox i JOIN messages m ON m.id=i.msg WHERE m.room=? AND m.ts>? AND "
                "m.kind!='user' AND i.why IN ('mention','dm','reply') GROUP BY i.agent ORDER BY MAX(i.msg)",
                (room_id, time.time() - self.STATUS_KEEP)).fetchall():
            if agent in have or self.is_person(agent) or agent in (BOSS, boss) or not self.working(agent):
                continue                               # (not the orchestrator: an agent's reply to it does not make it
            #  owe an answer, and it is nearly always at work - dots for 12 h on every DM it got a reply in; Ami, 19:43)
            if self.db.execute('SELECT 1 FROM messages WHERE room=? AND id>? AND author=?', (room_id, mid, agent)).fetchone():
                continue
            newest = self.db.execute("SELECT MAX(msg) FROM inbox WHERE agent=? AND why IN ('mention','dm','reply')", (agent,)).fetchone()[0]
            out.append({'name': self.handle(agent), 'state': 'working', 'msg': mid, 'listening': bool(self.listeners.get(agent)),
                        'note': self.working_note(agent)[1], 'also': mid != newest, 'passed': True, 'open': True})
        return out

    def boss_about(self):
        return BOSS_ABOUT

    def agents(self):
        now, names, holder = time.time(), self.hub.names(), self.boss()
        folders = getattr(self.hub, 'folders', None)
        waker = getattr(self, 'waker', None)
        out, boss = [], None
        cans, models = {}, {}                  # (asked once per program and per folder, not once per agent: each answer
                                               #  reads files, and the window asks for this list every 1.5 s)
        def can(h):
            if h not in cans:
                cans[h] = waker.can(h)[0] if waker else []
            return cans[h]

        def model_of(folder):
            if folder and folder not in models:
                models[folder] = folders.model_of(folder)
            return models.get(folder)
        latest = {ag: (ok, err, done) for ag, ok, err, done in self.db.execute(   # (each agent's latest wake)
            'SELECT agent, ok, error, done FROM wakes WHERE id IN (SELECT MAX(id) FROM wakes GROUP BY agent)')}
        gone = {ag: done for ag, (ok, err, done) in latest.items()   # (its program said the conversation no longer
                if str(err or '').startswith('gone:')}             #  exists, not spoken since: the user can remove it)
        failed = {ag: (err, done) for ag, (ok, err, done) in latest.items()   # (the latest wake failed for another
                  if not ok and done and err and not str(err).startswith(('gone:', 'no adapter', 'no connected adapter'))}
        #  reason, and the agent has not spoken since: its profile says so)
        for agent, own, alias, kind, last, about, model, cwd, harness, owner, far in self.db.execute(
                'SELECT agent, handle, alias, kind, last, about, model, cwd, harness, owner, remote FROM agents WHERE last > ? '
                'ORDER BY last DESC', (now - 14 * 86400,)):
            svg, drawn = self.picture(agent)
            folder = folders.folder_of(cwd) if folders and cwd else None
            a = {'handle': alias or own, 'own': own, 'named': bool(alias), 'kind': kind, 'id': agent,
                 'pic': '%08x' % (hash(svg) & 0xffffffff), 'drawn': drawn,
                 'note': self.about(agent), 'described': bool(about), 'ago': now - last,
                 'works': self.hub.orch.projects_of(agent)[:3] if getattr(self.hub, 'orch', None) else [],
                 'open': kind != 'claude' or agent[:8] in names,
                 'listening': bool(self.listeners.get(agent)), 'model': model or '', 'working': self.working(agent),
                 'harness': harness or ('claude-code' if kind == 'claude' else ''), 'folder': folder,
                 'wake': can(harness or ('claude-code' if kind == 'claude' else '')), 'folder_model': model_of(folder),
                 'owner': owner, 'owner_name': self.hub.accounts.name_of(owner) if owner else None,
                 'gone': bool(agent in gone and last < (gone[agent] or 0)),
                 'wake_failed': failed[agent][0][:200] if agent in failed and last < failed[agent][1] else ''}
            if kind == 'user':                         # (a person: listed by their account's name)
                a['handle'] = a['own'] = self.pname(agent)
            if far:                                    # (on another PC: its session files are not here to look at, so
                a.update(remote=True, wake=[], folder=None,   # open = listening, or heard from in the last minutes)
                         open=a['listening'] or now - last < 600, node=bool(waker and waker.node_for(agent)))
            if agent == holder:
                boss = a
            else:
                out.append(a)
        svg = self.picture(BOSS)[0]
        b = boss or {}
        out.insert(0, {'handle': self.boss_name(), 'own': b.get('own', ''), 'named': True, 'kind': 'boss', 'id': BOSS,
                       'boss': True, 'held': bool(boss), 'holder': holder if boss else None,
                       'pic': '%08x' % (hash(svg) & 0xffffffff), 'drawn': False, 'note': self.boss_about(),
                       'described': True, 'ago': b.get('ago', 0), 'works': [], 'open': b.get('open', False),
                       'listening': b.get('listening', False), 'model': b.get('model', ''), 'working': b.get('working', False),
                       'folder': b.get('folder'), 'folder_model': b.get('folder_model')})
        return out

    # -- rooms -------------------------------------------------------------------------------------------------
    def room(self, name):
        r = self.db.execute('SELECT id, name, topic, kind FROM rooms WHERE name=? COLLATE NOCASE',
                            (str(name).lstrip('#'),)).fetchone()
        return r and {'id': r[0], 'name': r[1], 'topic': r[2], 'kind': r[3]}

    def is_in(self, agent, room_id):
        """is this agent a member of the room? What an agent may read, search, list, post in or invite into is its
        own rooms and no others (the user's rule, 2026-12-08). An agent gets into a room by an invitation from a
        member or the user, by opening the room, by a direct message, by #general (every agent), or by holding the
        orchestrator role, which has a seat in every room. Not a wall against a process that goes around the hub:
        the page's local route and the database file are open to every process of this OS user."""
        return agent == 'user' or bool(self.db.execute('SELECT 1 FROM members WHERE room=? AND agent=?',
                                                       (room_id, agent)).fetchone())

    def join(self, room_id, agent, caught_up=False):
        top = self.db.execute('SELECT COALESCE(MAX(id), 0) FROM messages WHERE room=?', (room_id,)).fetchone()[0]
        self.db.execute('INSERT OR IGNORE INTO members (room, agent, joined, last_read) VALUES (?,?,?,?)',
                        (room_id, agent, time.time(), top if caught_up else 0))

    def new_room(self, by, name, topic, invite, kind='room'):
        name = re.sub(r'[^a-z0-9_.+:\-]', '-', str(name).lower().lstrip('#'))[:48] or 'room'
        if self.room(name):
            return None, 'a room "%s" exists already' % name
        rid = self.db.execute('INSERT INTO rooms (name, topic, kind, created, by) VALUES (?,?,?,?,?)',
                              (name, str(topic or '')[:300], kind, time.time(), by)).lastrowid
        self.join(rid, 'user')
        self.join(rid, by)
        if kind == 'room' and self.boss() != BOSS:
            self.join(rid, self.boss())
        unknown = []
        for h in invite:
            a = self.resolve(h.lstrip('@'))
            if a:
                self.join(rid, a)
            else:
                unknown.append(h)
        if kind == 'room' and name != 'general':
            boss = self.boss()
            who = ['@' + self.handle(a) for (a,) in self.db.execute('SELECT agent FROM members WHERE room=?', (rid,))
                   if a not in ('system', boss) and not self.is_person(a)]
            opener = 'You' if by == 'user' else self.pname(by) if self.is_person(by) else 'The hub' if by == 'system' else '@' + self.handle(by)
            self.say_as_pip(rid, 'Hi, I\'m @%s. %s opened this room%s.%s Nobody is pinged until someone @mentions them; '
                                 'what the user writes here without an @ comes to me.' % (
                                     self.boss_name(), opener, (' for: ' + topic.rstrip('.')) if topic else '',
                                     (' In here: ' + ', '.join(who) + '.') if who else ''))
        self.db.commit()
        return rid, unknown

    def say_as_pip(self, room_id, text):
        """the hub speaking for Ami (greetings, scheduled tasks): shown as Ami's, pings nobody by itself"""
        mid = self.db.execute('INSERT INTO messages (room, author, name, kind, text, ts) VALUES (?,?,?,?,?,?)',
                              (room_id, BOSS, self.boss_name(), 'agent', str(text)[:MAX_TEXT], time.time())).lastrowid
        self.db.execute('INSERT INTO msg_fts (rowid, text) VALUES (?,?)', (mid, str(text)[:MAX_TEXT]))
        self.db.commit()
        return mid

    def locked(self, room_id):
        """the hub's log: read by its members, written by the hub alone"""
        r = self.db.execute('SELECT name FROM rooms WHERE id=?', (room_id,)).fetchone()
        return bool(r) and r[0] == LOG

    def invite(self, by, room_id, handles):
        """put agents in a room (they are not pinged: someone mentions them when they are needed)"""
        if self.locked(room_id):
            return {'ok': False, 'error': LOG_ONLY, 'added': [], 'unknown': []}
        added, unknown = [], []
        have = {a for (a,) in self.db.execute('SELECT agent FROM members WHERE room=?', (room_id,))}
        for h in handles:
            a = self.resolve(str(h).strip().lstrip('@'))
            if not a:
                unknown.append(h)
            elif a not in have:
                if self.is_kicked(room_id, a):
                    if not self.is_person(by):
                        unknown.append('%s (the user removed it from this room)' % h)
                        continue
                    self.unkick(room_id, a)
                self.join(room_id, a)
                added.append(a)
                have.add(a)
        if added:
            self.post('system', room_id, '%s added %s (not pinged: @mention them to bring them in)' % (
                'the user' if by == 'user' else self.pname(by) if self.is_person(by) else self.handle(by), ', '.join('@' + self.handle(a) for a in added)))
        self.db.commit()
        return {'ok': True, 'invited': [self.handle(a) for a in added], 'unknown': unknown}

    # -- questions for the user: an agent asks in #asks, the user clicks an answer in the window -----------------------
    def ask_room(self, agent, name=None):
        """where a question goes: the room the agent names, else where the discussion is - the room of the last
        ping it got (in the last 3 hours) - else #asks (the user: ask where the discussion originates, 2026-12-03)"""
        if name and str(name).lstrip('#').lower() == 'asks':
            return None                                        # (#asks itself: made by ask() if it is not there yet)
        if name:
            r = self.room(name) or self.room('dm:' + str(name).lstrip('#'))
            if r and not self.is_kicked(r['id'], agent) and self.is_in(agent, r['id']):
                return r
        last = self.db.execute('SELECT m.room FROM inbox i JOIN messages m ON m.id=i.msg JOIN rooms r ON r.id=m.room '
                               "WHERE i.agent=? AND m.ts>? AND r.name NOT IN ('asks', 'schedules') ORDER BY i.id DESC "
                               'LIMIT 1', (agent, time.time() - 3 * 3600)).fetchone()
        if last and not self.is_kicked(last[0], agent):
            r = self.db.execute('SELECT id, name, topic, kind FROM rooms WHERE id=?', (last[0],)).fetchone()
            return {'id': r[0], 'name': r[1], 'topic': r[2], 'kind': r[3]}
        return None

    def ask(self, agent, question, options, multi=False, details='', room=None):
        """-> ask id. The question is posted as the agent's message where the discussion is (ask_room), or in #asks;
        the window shows it as a card."""
        question = str(question or '').strip()[:1000]
        options = [str(o).strip()[:200] for o in (options or []) if str(o).strip()][:12]
        room = self.ask_room(agent, room) or self.room('asks')
        if not room:
            self.new_room('system', 'asks', 'Questions the agents ask you: click an answer, or write your own.', [])
            room = self.room('asks')
        text = question + (('\n\n' + str(details).strip()[:3000]) if str(details or '').strip() else '')
        mid = self.post_quiet(agent, room['id'], text)
        aid = self.db.execute('INSERT INTO asks (agent, room, msg, question, options, multi, created) VALUES (?,?,?,?,?,?,?)',
                              (agent, room['id'], mid, question, json.dumps(options), 1 if multi else 0,
                               time.time())).lastrowid
        self.db.commit()
        return aid

    def post_quiet(self, author, room_id, text):
        """a message that pings nobody (questions and their answers: the answer reaches the asker by itself)"""
        kind = 'user' if self.is_person(author) else 'agent'
        shown = BOSS if not self.is_person(author) and author != BOSS and author == self.boss() else author
        mid = self.db.execute('INSERT INTO messages (room, author, name, kind, text, ts) VALUES (?,?,?,?,?,?)',
                              (room_id, shown, self.pname(author) if self.is_person(author) else self.handle(shown), kind, text,
                               time.time())).lastrowid
        self.db.execute('INSERT INTO msg_fts (rowid, text) VALUES (?,?)', (mid, text))
        if author != 'user':
            self.join(room_id, author)
        self.db.commit()
        return mid

    def withdraw(self, agent, aid, why=''):
        """the asker takes back a question nobody has answered (it no longer matters): the card shows it as withdrawn"""
        r = self.db.execute('SELECT agent, answered FROM asks WHERE id=?', (aid,)).fetchone()
        if not r:
            return 'no such question'
        if r[0] != agent:
            return 'only the agent that asked can withdraw it'
        if r[1]:
            return 'answered already'
        note = 'withdrawn by the asker' + ((': ' + str(why).strip()[:300]) if str(why or '').strip() else '')
        self.db.execute('UPDATE asks SET answered=?, answer=? WHERE id=?', (time.time(), '(' + note + ')', aid))
        for f in self.ask_waiters.pop(aid, set()):
            if not f.done():
                f.set_result('(' + note + ')')
        self.db.commit()
        return None

    def answer(self, aid, answer):
        """the user answered: the agent gets it at once if it still waits, else as a ping"""
        r = self.db.execute('SELECT agent, room, answered FROM asks WHERE id=?', (aid,)).fetchone()
        if not r:
            return 'no such question'
        if r[2]:
            return 'answered already'
        answer = (', '.join(str(a) for a in answer) if isinstance(answer, list) else str(answer or '')).strip()[:2000]
        if not answer:
            return 'empty answer'
        self.db.execute('UPDATE asks SET answered=?, answer=? WHERE id=?', (time.time(), answer, aid))
        mid = self.post_quiet('user', r[1], 'Answer to question #%d: %s' % (aid, answer))
        orch = getattr(self.hub, 'orch', None)
        if orch:
            orch.role_answered(aid, answer)                    # (a request for the orchestrator role: a yes gives it)
        waiting = [f for f in self.ask_waiters.pop(aid, set()) if not f.done()]
        for f in waiting:
            f.set_result(answer)
        if not waiting:
            self.ping(r[0], mid, 'answer')
        self.db.commit()
        return None

    def asks_view(self):
        out = []
        for aid, agent, room, msg, q, opts, multi, created, answered, ans in self.db.execute(
                'SELECT id, agent, room, msg, question, options, multi, created, answered, answer FROM asks '
                'WHERE created > ? ORDER BY id', (time.time() - 14 * 86400,)):
            out.append({'id': aid, 'agent': self.handle(agent), 'room': room, 'msg': msg, 'question': q,
                        'options': json.loads(opts or '[]'), 'multi': bool(multi), 'answered': bool(answered),
                        'answer': ans})
        return out

    LOG_ROOM = LOG
    PROTECTED = ('general', LOG, 'asks', 'schedules', 'orchestrator', 'overlaps')    # (the hub finds these by name)

    def edit_room(self, room_id, name=None, topic=None):
        """the user renames a room or changes its description. -> error text or None"""
        r = self.db.execute('SELECT name, topic, kind FROM rooms WHERE id=?', (room_id,)).fetchone()
        if not r:
            return 'no such room'
        old, kind = r[0], r[2]
        if name is not None:
            name = re.sub(r'[^a-z0-9_.+:\-]', '-', str(name).strip().lower().lstrip('#'))[:48]
            if name and name != old:
                if kind == 'dm' or old in self.PROTECTED or old.startswith('area-'):
                    return '#%s keeps its name (the hub finds it by name); its description can change' % old
                if self.room(name):
                    return 'a room "%s" exists already' % name
                self.db.execute('UPDATE rooms SET name=? WHERE id=?', (name, room_id))
                self.post('system', room_id, 'the user renamed #%s to #%s' % (old, name))
        if topic is not None and str(topic).strip() != (r[1] or ''):
            self.db.execute('UPDATE rooms SET topic=? WHERE id=?', (str(topic).strip()[:300], room_id))
            self.post('system', room_id, 'the user changed the description: %s' % (str(topic).strip()[:300] or '(none)'))
        self.db.commit()
        return None

    def save_upload(self, name, data):
        """a file the user pasted or attached -> its path under data/uploads/<day>/"""
        base, ext = os.path.splitext(os.path.basename(str(name or 'file')))
        base = re.sub(r'[^A-Za-z0-9_.\-]+', '-', base).strip('-.')[:60] or 'file'
        ext = re.sub(r'[^A-Za-z0-9.]', '', ext)[:10].lower()
        day = time.strftime('%Y-%m-%d')
        folder = os.path.join(self.uploads, day)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, '%s-%s%s' % (time.strftime('%H%M%S'), base, ext))
        n = 1
        while os.path.exists(path):
            n += 1
            path = os.path.join(folder, '%s-%s-%d%s' % (time.strftime('%H%M%S'), base, n, ext))
        with open(path, 'wb') as f:
            f.write(data)
        return path

    def inside_roots(self, p):
        """a real path inside the folders the window may show files from (or the uploads)"""
        return any(os.path.commonpath([p, os.path.realpath(r)]) == os.path.realpath(r)
                   for r in self.file_roots + [self.uploads]
                   if os.path.splitdrive(p)[0].lower() == os.path.splitdrive(r)[0].lower())

    def bring_files(self, text):
        """an agent links a picture or note it keeps outside the folders the window may show (Antigravity keeps its
        generated images in ~/.gemini/.../brain/<conversation>/): a copy goes into the uploads and the link points
        at it - only files linked in the message, only the kinds the window shows, nothing else of that folder"""
        def swap(m):
            tok = m.group(0)
            raw = re.sub(r'^file://', '', re.sub(r'^file:///(?=[A-Za-z]:)', '', tok, flags=re.I), flags=re.I)
            raw = urllib.parse.unquote(raw) if raw != tok else raw
            p = os.path.realpath(raw)
            if (os.path.splitext(p)[1].lower() not in FILE_EXT or not os.path.isfile(p) or self.inside_roots(p)
                    or os.path.getsize(p) > 30 * 1024 * 1024):
                return tok
            try:
                return self.save_upload(os.path.basename(p), open(p, 'rb').read()).replace(os.sep, '/')
            except OSError:
                return tok
        return LINKED.sub(swap, text)

    def kick_key(self, agent):
        """the id a removal is kept under: Ami's follows the role, not the session playing it"""
        return BOSS if agent != BOSS and agent == self.boss() else agent

    def is_kicked(self, room_id, agent):
        return bool(self.db.execute('SELECT 1 FROM kicked WHERE room=? AND agent=?',
                                    (room_id, self.kick_key(agent))).fetchone())

    def take_over(self, me, name, shared):
        """a conversation joins by session under a name an older entry of it had (from before sessions): it takes over
        that entry's seats, unread pings, description and picture, and the old entry goes. The shared agent of calls
        without a session only gives the name up."""
        old = self.resolve(name)
        row = old and self.db.execute('SELECT kind FROM agents WHERE agent=?', (old,)).fetchone()
        if not row or row[0] != 'external' or old == me or '#' in old:
            return
        if old == shared:
            self.db.execute('UPDATE agents SET alias=NULL WHERE agent=?', (old,))
            return
        for t in ('members', 'kicked'):
            self.db.execute('UPDATE OR IGNORE %s SET agent=? WHERE agent=?' % t, (me, old))
            self.db.execute('DELETE FROM %s WHERE agent=?' % t, (old,))
        self.db.execute('UPDATE inbox SET agent=? WHERE agent=?', (me, old))
        for col in ('about', 'avatar', 'model'):
            self.db.execute('UPDATE agents SET %s=(SELECT %s FROM agents WHERE agent=?) WHERE agent=? AND '
                            "COALESCE(%s, '')=''" % (col, col, col), (old, me))
        self.db.execute('DELETE FROM agents WHERE agent=?', (old,))
        self.listeners.setdefault(me, []).extend(self.listeners.pop(old, []))
        self.db.commit()

    def delete_agent(self, agent):
        """the user deletes an agent from the list: its entry, its seats in rooms and its unread pings go; what it
        wrote stays in the rooms under its name. A session that talks to the hub again comes back as a new entry."""
        if self.is_person(agent) or agent in ('system', BOSS):
            return 'that one stays'
        if agent == self.boss():
            return 'this session plays %s: give the role up first (hub.py orchestrate stop)' % self.boss_name()
        if not self.db.execute('SELECT 1 FROM agents WHERE agent=?', (agent,)).fetchone():
            return 'no such agent'
        for sql in ('DELETE FROM members WHERE agent=?', 'DELETE FROM inbox WHERE agent=?',
                    'DELETE FROM kicked WHERE agent=?', 'DELETE FROM agents WHERE agent=?'):
            self.db.execute(sql, (self.kick_key(agent) if 'kicked' in sql else agent,))
        for fut in self.listeners.pop(agent, []):
            if not fut.done():
                fut.set_result(False)
        self.db.commit()
        return None

    def kick(self, room_id, agent):
        """the user removes an agent from a room: out of it, its unread pings from it dropped, and it stays out until
        the user invites or mentions it again (it cannot post or join there itself; other agents' mentions skip it)"""
        if self.is_person(agent) or agent == 'system':
            return 'that one stays'
        if not self.db.execute('SELECT 1 FROM rooms WHERE id=?', (room_id,)).fetchone():
            return 'no such room'
        name = self.handle(agent)
        self.db.execute('DELETE FROM members WHERE room=? AND agent=?', (room_id, agent))
        self.db.execute('DELETE FROM inbox WHERE agent=? AND read IS NULL AND msg IN (SELECT id FROM messages '
                        'WHERE room=?)', (agent, room_id))
        self.db.execute('INSERT OR REPLACE INTO kicked VALUES (?,?,?)', (room_id, self.kick_key(agent), time.time()))
        self.post('system', room_id, 'the user removed @%s from this room' % name)
        self.db.commit()
        return None

    def unkick(self, room_id, agent):
        self.db.execute('DELETE FROM kicked WHERE room=? AND agent=?', (room_id, self.kick_key(agent)))

    def delete_room(self, room_id):
        """the user removes a room for good: its messages, pings and membership go with it (never #general)"""
        r = self.db.execute('SELECT name FROM rooms WHERE id=?', (room_id,)).fetchone()
        if not r:
            return 'no such room'
        if r[0] in ('general', LOG):
            return '#%s stays: the hub needs it' % r[0]
        for mid, text in self.db.execute('SELECT id, text FROM messages WHERE room=?', (room_id,)).fetchall():
            self.db.execute("INSERT INTO msg_fts (msg_fts, rowid, text) VALUES ('delete', ?, ?)", (mid, text))
        self.db.execute('DELETE FROM inbox WHERE msg IN (SELECT id FROM messages WHERE room=?)', (room_id,))
        self.db.execute('DELETE FROM messages WHERE room=?', (room_id,))
        self.db.execute('DELETE FROM members WHERE room=?', (room_id,))
        self.db.execute('DELETE FROM kicked WHERE room=?', (room_id,))
        self.db.execute('DELETE FROM rooms WHERE id=?', (room_id,))
        self.db.commit()
        return None

    def dm_room(self, a, b):
        name = 'dm:' + '+'.join(sorted([self.handle(a), self.handle(b)]))
        for (rid,) in self.db.execute("SELECT id FROM rooms WHERE kind='dm'").fetchall():
            mem = {x for (x,) in self.db.execute('SELECT agent FROM members WHERE room=?', (rid,))} - {'user'}
            if mem == {a, b}:
                return rid
        if self.room(name):
            name += '-%d' % int(time.time())
        rid = self.db.execute('INSERT INTO rooms (name, topic, kind, created, by) VALUES (?,?,?,?,?)',
                              (name, '', 'dm', time.time(), a)).lastrowid
        for x in ('user', a, b):
            self.join(rid, x)
        return rid

    def user_dm(self, agent, person='user'):
        """the user's direct-message room with one agent (made the first time): the two of them, no orchestrator"""
        for (rid,) in self.db.execute("SELECT id FROM rooms WHERE kind='dm'").fetchall():
            mem = {x for (x,) in self.db.execute('SELECT agent FROM members WHERE room=?', (rid,))}
            if mem == {person, agent}:
                return rid
        name = 'dm:' + self.handle(agent) + ('' if person == 'user' else '~' + self.pname(person))
        if self.room(name):
            name += '-%d' % int(time.time())
        rid = self.db.execute('INSERT INTO rooms (name, topic, kind, created, by) VALUES (?,?,?,?,?)',
                              (name, '', 'dm', time.time(), person)).lastrowid
        for x in (person, agent):
            self.join(rid, x)
        return rid

    def rooms_for(self, agent, everything=False):
        out = []
        mine = agent if self.is_person(agent) else (self.owner(self.boss() if agent == BOSS else agent) or 'user')
        for rid, name, topic, kind in self.db.execute('SELECT id, name, topic, kind FROM rooms ORDER BY id'):
            mem = self.db.execute('SELECT last_read, fav FROM members WHERE room=? AND agent=?', (rid, agent)).fetchone()
            if not mem and not everything:
                continue
            unread = self.db.execute('SELECT COUNT(*) FROM messages WHERE room=? AND id>? AND author!=?',
                                     (rid, mem[0] if mem else 0, agent)).fetchone()[0]
            last = self.db.execute('SELECT MAX(ts) FROM messages WHERE room=?', (rid,)).fetchone()[0]
            members = ['user' if a == mine else self.pname(a) if self.is_person(a) else self.handle(a)   # ('user': the reader, or the reader's owner)
                       for (a,) in self.db.execute('SELECT agent FROM members WHERE room=?', (rid,))]
            out.append({'id': rid, 'name': name, 'topic': topic, 'kind': kind, 'unread': unread, 'member': bool(mem),
                        'fav': bool(mem and mem[1]), 'locked': name == LOG,
                        'members': members, 'last': last})
        pos = dict(self.db.execute('SELECT room, pos FROM room_order WHERE agent=?', (agent,)).fetchall())
        if pos:                                    # (the order its reader gave them by dragging; new rooms come last)
            out.sort(key=lambda r: (pos.get(r['id'], 1 << 30), r['id']))
        return out

    # -- messages ----------------------------------------------------------------------------------------------
    def ping(self, agent, msg_id, why):
        self.db.execute('INSERT INTO inbox (agent, msg, why) VALUES (?,?,?)', (agent, msg_id, why))
        self.nudge(agent, msg_id, why)

    def nudge(self, agent, msg_id, why):
        """tell an agent about a message already in its inbox: its listener, else its harness adapter"""
        heard = False
        hookf = self.hook_listener.get(agent)
        if hookf and not hookf.done():                 # (a hook-armed listener wakes the session: an older background
            hookf.set_result(True)                     #  `listen` of the same session stays waiting - two would wake
            heard = True                               #  it twice)
        else:
            heard = self.hand(agent)
        if not heard and agent == BOSS and getattr(self, 'server_ami', None):   # (nobody holds the role: the hub's own
            self.server_ami.on_ping()                                           #  Ami, when an admin switched it on)
        if not heard and self.remote(agent) and not (getattr(self, 'waker', None) and self.waker.node_for(agent)):
            return     # (its program is on another PC: the adapters here cannot start it. Unless its person runs
            #  the helper on that PC, it gets the ping when its session is next open)
        if not heard and getattr(self, 'waker', None) and not self.is_person(agent) and self.may_wake(agent, msg_id):
            self.waker.on_ping(agent, msg_id, why)             # (nobody listening: its harness adapter may wake it)

    def side(self, a):
        """the person an author stands for: a person themselves, an agent's owner; None for the hub"""
        if a == 'system':
            return None
        return a if self.is_person(a) else (self.owner(self.boss() if a == BOSS else a) or 'user')

    def remote(self, agent):
        return bool((self.db.execute('SELECT remote FROM agents WHERE agent=?', (agent,)).fetchone() or (0,))[0])

    def may_wake(self, agent, msg_id):
        """may this message start a closed agent? Only its owner's word does, or that of the owner's own agents, or the
        hub's (a schedule). A ping from another person, or from another person's agent, waits in its inbox until it
        is next open: starting a program on someone's PC is that person's to decide."""
        m = self.db.execute('SELECT author FROM messages WHERE id=?', (msg_id,)).fetchone()
        if m and m[0] == BOSS and getattr(self, 'acting_for', None):      # (the hub's own Ami, passing on a person's
            return self.acting_for == self.side(agent)                    #  request: with that person's means, no more)
        return not m or self.side(m[0]) in (None, self.side(agent))

    def hand(self, agent):
        """give the pings to the newest waiting listener of an agent only; the older ones stay waiting and take over
        when it goes. (An Antigravity conversation loaded in several hosts keeps one listener per host, and every
        listener that ends makes its host resume the conversation: one turn of the user's quota each.)"""
        waiting = self.listeners.get(agent) or []
        for fut in reversed(waiting):
            if not fut.done():
                fut.set_result(True)
                waiting.remove(fut)
                return True
        return False

    def post(self, author, room_id, text, reply_to=None):
        """-> (message id, handles pinged, handles nobody answers to). reply_to: the message this one answers (only
        one in the same room); its author, when an agent, is pinged as if @mentioned"""
        text = str(text)[:MAX_TEXT]
        try:
            orig = self.db.execute('SELECT id, author, kind FROM messages WHERE id=? AND room=?',
                                   (int(reply_to), room_id)).fetchone() if reply_to else None
        except (TypeError, ValueError):
            orig = None
        if author != 'system' and self.locked(room_id):        # (whatever the way in: nobody but the hub writes in its log)
            return None, [], []
        if not self.is_person(author) and author != 'system':
            text = self.bring_files(text)
        kind = 'system' if author == 'system' else ('user' if self.is_person(author) else 'agent')
        shown = BOSS if not self.is_person(author) and author not in ('system', BOSS) and author == self.boss() else author
        name = 'hub' if author == 'system' else self.pname(author) if self.is_person(author) else self.handle(shown)
        mid = self.db.execute('INSERT INTO messages (room, author, name, kind, text, ts, reply_to) VALUES (?,?,?,?,?,?,?)',
                              (room_id, shown, name, kind, text, time.time(), orig[0] if orig else None)).lastrowid
        self.db.execute('INSERT INTO msg_fts (rowid, text) VALUES (?,?)', (mid, text))
        if author != 'system':
            self.declared.pop(author, None)            # (its reply ends 'working on it')
            self.join(room_id, author)
            self.db.execute('UPDATE members SET last_read=? WHERE room=? AND agent=?', (mid, room_id, author))
        rkind = self.db.execute('SELECT kind FROM rooms WHERE id=?', (room_id,)).fetchone()[0]
        members = [a for (a,) in self.db.execute('SELECT agent FROM members WHERE room=?', (room_id,))]
        pinged, unknown, targets, outside = [], [], {}, []
        if rkind == 'dm' and author != 'system':
            for a in members:
                if a != author and not self.is_person(a):
                    targets[a] = 'dm'
        for h in MENTION.findall(text) if author != 'system' else []:
            if h.lower() in ('everyone', 'all', 'here'):
                for a in members:
                    if a != author:
                        targets.setdefault(a, 'everyone')          # (members only: a removed agent is not one)
                continue
            a = self.resolve(h)
            if a is None and h.rstrip('._-') and h.rstrip('._-') != h:      # ("... ask @Ami." - the full stop
                h = h.rstrip('._-')                                         #  ends the sentence, not the name)
                a = self.resolve(h)
            if a is None:
                unknown.append(h)
            elif a != author:                                # (only who is in the room or conversation is pinged:
                vacant = a == BOSS and rkind != 'dm'         #  invite the others first. A vacant orchestrator role
                if (a not in members and not vacant) or self.is_kicked(room_id, a):   # sits in every room)
                    if self.handle(a) not in outside:
                        outside.append(self.handle(a))
                    continue
                targets[a] = 'mention' if targets.get(a) != 'dm' else 'dm'
        if orig and orig[2] == 'agent' and author != 'system':   # (a reply to an agent pings it, like an @)
            a = self.boss() if orig[1] == BOSS else orig[1]
            vacant = a == BOSS and rkind != 'dm'
            if a not in (author, shown) and (a in members or vacant) and not self.is_kicked(room_id, a):
                targets.setdefault(a, 'reply')
        self.outside = outside
        if (self.is_person(author) and rkind != 'dm' and not targets and not outside
                and not self.is_kicked(room_id, self.boss())):
            targets[self.boss()] = 'default'
        for a, why in targets.items():
            self.ping(a, mid, why)
            pinged.append(self.handle(a))
        self.db.commit()
        return mid, pinged, unknown

    def take_role(self, me, old):
        """a session claimed the orchestrator role: it gets the role's name, a seat in every room, and what was
        waiting for the role (unread pings of nobody and of the session that held it before)"""
        name = self.boss_name()
        self.db.execute('UPDATE agents SET alias=NULL WHERE alias=? COLLATE NOCASE AND agent!=?', (name, me))
        self.db.execute('UPDATE agents SET alias=? WHERE agent=?', (name, me))
        for (rid,) in self.db.execute("SELECT id FROM rooms WHERE kind='room' AND id NOT IN "
                                      "(SELECT room FROM kicked WHERE agent=?)", (BOSS,)).fetchall():
            self.join(rid, me, caught_up=True)
        moved = self.db.execute("UPDATE inbox SET agent=? WHERE read IS NULL AND (agent=? OR (agent=? AND why IN "
                                "('default', 'event')))", (me, BOSS, old or BOSS)).rowcount
        self.db.commit()
        if moved:
            self.hand(me)
        return name

    def drop_role(self, me):
        self.db.execute('UPDATE agents SET alias=NULL WHERE agent=? AND alias=? COLLATE NOCASE', (me, self.boss_name()))
        self.db.commit()

    def name_now(self, author, kind, stored):
        """the name a message's author goes by today (a message keeps the one it was posted under only when its
        author is gone)"""
        if kind != 'agent':
            return stored
        if author == BOSS:
            return self.boss_name()
        r = self.db.execute('SELECT COALESCE(alias, handle) FROM agents WHERE agent=?', (author,)).fetchone()
        return r[0] if r else stored

    def text_now(self, text):
        """a message's text with the @mentions of names given up since written as those agents are called today"""
        if '@' not in text:
            return text
        past = {n.lower(): a for n, a in self.db.execute('SELECT name, agent FROM past_names')}
        if not past:
            return text

        def swap(m):
            h = m.group(1)
            for k in (h, h.rstrip('._-')):                     # ("... ask @old." - the full stop is not the name)
                a = past.get(k.lower())
                if a and self.resolve(k, past=False) is None:
                    return '@' + self.handle(a) + h[len(k):]
            return m.group(0)
        return MENTION.sub(swap, text)

    def view(self, row):
        out = {'id': row[0], 'room': row[1], 'author': row[2], 'name': self.name_now(row[2], row[4], row[3]),
               'kind': row[4], 'text': self.text_now(row[5]), 'ts': row[6]}
        if len(row) > 7 and row[7]:
            out['reply_to'], out['quote'] = row[7], self.quote(row[7])
        return out

    QUOTE = 160

    def quote(self, mid):
        """the message a reply answers, short: its author and the start of its text (None: deleted since)"""
        r = self.db.execute('SELECT id, author, name, kind, text FROM messages WHERE id=?', (mid,)).fetchone()
        if not r:
            return None
        t = ' '.join(re.sub(r'\[([^\]\n]*)\]\([^)\n]+\)', r'\1', self.text_now(r[4])).split())   # (a link: its label)
        return {'id': r[0], 'name': self.name_now(r[1], r[3], r[2]), 'kind': r[3],
                'text': t if len(t) <= self.QUOTE else t[:self.QUOTE - 1].rstrip() + '\u2026'}

    def read(self, agent, room_id, n=30, after=None, mark=True):
        if after is not None:
            rows = self.db.execute('SELECT id, room, author, name, kind, text, ts, reply_to FROM messages WHERE room=? AND id>? '
                                   'ORDER BY id LIMIT ?', (room_id, after, n)).fetchall()
        else:
            rows = self.db.execute('SELECT id, room, author, name, kind, text, ts, reply_to FROM messages WHERE room=? '
                                   'ORDER BY id DESC LIMIT ?', (room_id, n)).fetchall()[::-1]
        if mark and rows:
            self.db.execute('UPDATE members SET last_read=MAX(last_read, ?) WHERE room=? AND agent=?',
                            (rows[-1][0], room_id, agent))
            self.db.execute('UPDATE inbox SET read=? WHERE agent=? AND read IS NULL AND msg IN '
                            '(SELECT id FROM messages WHERE room=? AND id<=?)', (time.time(), agent, room_id, rows[-1][0]))
            self.db.commit()
        return [self.seen_by(agent, self.view(r)) for r in rows]

    def inbox(self, agent):
        out = []
        for iid, why, mid, rid, author, name, kind, text, ts, rname, rkind, rto in self.db.execute(
                'SELECT i.id, i.why, m.id, m.room, m.author, m.name, m.kind, m.text, m.ts, r.name, r.kind, m.reply_to FROM inbox i '
                'JOIN messages m ON m.id=i.msg JOIN rooms r ON r.id=m.room WHERE i.agent=? AND i.read IS NULL '
                'ORDER BY i.id', (agent,)):
            it = {'inbox': iid, 'why': why, 'room': rname, 'room_kind': rkind, 'id': mid, 'author': author,
                  'name': self.name_now(author, kind, name), 'kind': kind, 'text': self.text_now(text), 'ts': ts}
            if rto:
                it['reply_to'], it['quote'] = rto, self.quote(rto)
            out.append(self.seen_by(agent, it))
        return out

    def mark_inbox(self, items):
        self.db.executemany('UPDATE inbox SET read=? WHERE id=?', [(time.time(), i['inbox']) for i in items])
        self.db.commit()

    def search(self, q, n=20, agent='user'):
        """messages with these words, newest first: for an agent only from the rooms it is in"""
        own = '' if agent == 'user' else 'AND m.room IN (SELECT room FROM members WHERE agent=?) '
        try:
            rows = self.db.execute('SELECT m.id, m.room, m.author, m.name, m.kind, m.text, m.ts, r.name FROM msg_fts f '
                                   'JOIN messages m ON m.id=f.rowid JOIN rooms r ON r.id=m.room WHERE msg_fts MATCH ? '
                                   + own + 'ORDER BY m.id DESC LIMIT ?',
                                   ('"' + str(q).replace('"', '""') + '"',) + (() if agent == 'user' else (agent,)) + (n,)
                                   ).fetchall()
        except Exception:
            return []
        return [dict(self.seen_by(agent, self.view(r[:7])), room_name=r[7]) for r in rows]

    # -- the agents' connection (one JSON line in, one out; `listen` waits) ----------------------------------------
    async def op(self, msg, reader, writer):
        async def reply(obj):
            writer.write((json.dumps(obj) + '\n').encode())
            await writer.drain()
        op = msg.get('op')
        key, owner = msg.pop('key', None), 'user'              # (no credential: an agent on the hub's own PC, the admin's)
        acc, caller = self.hub.accounts, str(msg.get('agent') or '?')[:80]
        if op == 'chat.claim':                                 # (an agent asks for a code its person types in the window)
            try:
                code, token = acc.claim_start(caller, {
                    'label': str(msg.get('label') or '')[:60], 'handle': str(msg.get('handle') or '')[:40],
                    'harness': str(msg.get('harness') or ('' if msg.get('handle') else 'claude-code'))[:40],
                    'folder': str(msg.get('folder') or '')[:200], 'machine': str(msg.get('machine') or '')[:80]},
                    str(msg.get('addr') or 'this PC')[:80])
            except Exception as e:                             # (accounts.Refused: too many codes waiting)
                return await reply({'error': str(e)})
            return await reply({'code': code, 'token': token, 'minutes': 10})
        if op == 'chat.claimed':                               # (has its person typed the code yet?)
            got = acc.owner_of_key(key)
            return await reply({'claimed': bool(got and got[1] == caller), 'waiting': acc.claim_waiting(key),
                                'owner': got[0]['name'] if got and got[1] == caller else None})
        if key is not None:                                    # (the credential it got when its person claimed it)
            got = acc.owner_of_key(key)
            if not got:
                return await reply({'unclaimed': True, 'error': UNCLAIMED_WAITING if acc.claim_waiting(key) else UNCLAIMED})
            if got[1] != caller:
                return await reply({'error': 'that registration is another agent\'s: each agent registers itself, once '
                                             '(python tools/hub.py claim)'})
            owner = acc.participant(got[0])
        NOT_OWNER = {'error': 'that agent is registered as another person\'s: an agent belongs to the person whose '
                              'device key it first came with'}
        if op not in ('chat.wake_listen', 'chat.wake_ack') and (self.owner(str(msg.get('agent') or '?')[:80]) or owner) != owner:
            return await reply(NOT_OWNER)
        me = None if op in ('chat.wake_listen', 'chat.wake_ack') else self.identify(msg, owner)   # (an adapter's bridge is
                                                                                           #  no agent: not listed)
        if me and me != BOSS:
            if (self.owner(me) or owner) != owner:
                return await reply(NOT_OWNER)
            if not self.owner(me):
                self.db.execute('UPDATE agents SET owner=? WHERE agent=?', (owner, me))
                self.db.commit()
        if msg.get('handle'):                                  # (an outside agent's text: undo UTF-8 read as cp1252)
            for k in ('text', 'question', 'details', 'note'):
                if isinstance(msg.get(k), str):
                    msg[k] = unmangle(msg[k])

        def need_room(create_dm=False):
            """the room named, if the caller is in it. A room it is not in is answered like one that does not exist,
            so a refusal does not say that the room is there"""
            r = self.room(msg.get('room') or '')
            return r if r and self.is_in(me, r['id']) else None
        NOT_YOURS = ('no room "%s" that you are in: rooms are by invitation (a member of the room or the user adds '
                     'you)' % msg.get('room'))
        gone = self.room(msg.get('room') or '') if op in ('chat.say', 'chat.read', 'chat.join', 'chat.invite') else None
        if gone and self.is_kicked(gone['id'], me):            # (it was in the room, so it knows the room is there)
            NOT_YOURS = 'the user removed you from #%s' % gone['name']
        if op == 'chat.say':
            r = need_room()
            if not r:
                return await reply({'error': '%s. Your rooms: %s' % (
                    NOT_YOURS, ', '.join(x['name'] for x in self.rooms_for(me) if x['kind'] == 'room'))})
            if self.locked(r['id']):
                return await reply({'error': LOG_ONLY})
            mid, pinged, unknown = self.post(me, r['id'], msg.get('text') or '', msg.get('reply_to'))
            lost = bool(msg.get('reply_to') and mid and not self.db.execute('SELECT reply_to FROM messages WHERE id=?',
                                                                          (mid,)).fetchone()[0])
            await reply({'ok': True, 'id': mid, 'pinged': pinged, 'unknown': unknown, 'outside': self.outside,
                         'no_reply_to': msg.get('reply_to') if lost else None,
                         'maybe': {u: self.suggest(u) for u in unknown if self.suggest(u)}})
        elif op == 'chat.invite':                              # (only a member invites: else anyone invites itself)
            r = need_room()
            if not r:
                return await reply({'error': NOT_YOURS})
            await reply(self.invite(me, r['id'], msg.get('invite') or []))
        elif op == 'chat.dm':
            to = self.resolve(str(msg.get('to') or '').lstrip('@'))
            if not to:
                maybe = self.suggest(str(msg.get('to') or '').lstrip('@'))
                return await reply({'error': 'nobody answers to "%s"%s' % (msg.get('to'), (
                    '; sessions that work on it: ' + ', '.join('@' + m for m in maybe)) if maybe else '')})
            mid, pinged, _ = self.post(me, self.dm_room(me, to), msg.get('text') or '', msg.get('reply_to'))
            await reply({'ok': True, 'id': mid, 'pinged': pinged, 'unknown': []})
        elif op == 'chat.read':
            r = need_room()
            if not r:
                return await reply({'error': NOT_YOURS})
            await reply({'room': r, 'messages': self.read(me, r['id'], int(msg.get('n') or 30))})
        elif op == 'chat.rooms':                               # (its own rooms; 'all' used to list every room)
            await reply({'rooms': self.rooms_for(me)})
        elif op == 'chat.state':                              # (the hooks: tools/hub_hook.py)
            items = self.inbox(me)
            row = self.db.execute('SELECT alias, about, avatar, avatar_asked FROM agents WHERE agent=?', (me,)).fetchone()
            role = me == self.boss()                   # (the orchestrator's name, description and picture are fixed:
            #  the session playing it is not asked for any - the hub refuses them, and the Stop hook kept asking)
            ask = bool(not role and not row[2] and not row[3] and msg.get('take') and msg.get('stop'))   # (once, at the first turn's end)
            if ask:
                self.db.execute('UPDATE agents SET avatar_asked=? WHERE agent=?', (time.time(), me))
                self.db.commit()
            named = bool(row[0])
            await reply({'handle': self.handle(me), 'named': named, 'described': role or bool(row[1]), 'unread': len(items),
                         'draw': ask, 'about': self.about(me),
                         'items': items if msg.get('take') else [], 'listening': bool(self.listeners.get(me)),
                         'auto_listen': self.auto_listen,
                         'notices': self.hub.orch.unseen_notices(me) if msg.get('take') else []})
            if msg.get('take'):
                self.mark_inbox(items)
            if msg.get('stop'):
                self.turn_end[me] = time.time()
        elif op == 'chat.avatar':
            err = self.set_picture(me, msg.get('svg') or '')
            await reply({'error': err} if err else {'ok': True, 'name': self.handle(me), 'own': bool(msg.get('svg'))})
        elif op == 'chat.name':
            if msg.get('merge_old') and msg.get('name') and '#' in me:
                self.take_over(me, str(msg['name']), 'ext:' + str(msg.get('base') or ''))
            if msg.get('model'):
                self.db.execute('UPDATE agents SET model=? WHERE agent=?', (str(msg['model'])[:60], me))
                self.db.commit()
            err = self.rename(me, msg.get('name') or '', me) if msg.get('name') is not None else None
            if not err and msg.get('about') is not None:
                err = self.describe(me, msg['about'])
            await reply({'error': err} if err else {'ok': True, 'name': self.handle(me), 'about': self.about(me)})
        elif op == 'chat.usage':                               # (each harness's plan limits, for `hub usage`)
            await reply({'usage': await self.waker.usage(0 if msg.get('fresh') else 300, None)})
        elif op == 'chat.who':
            await reply({'me': self.handle(me), 'agents': self.agents()})
        elif op == 'chat.new':
            rid, unknown = self.new_room(me, msg.get('name') or '', msg.get('topic') or '', msg.get('invite') or [])
            await reply({'error': unknown} if rid is None else {'ok': True, 'unknown': unknown})
        elif op == 'chat.join':                                # (no way in by itself: only a room it is in already)
            r = need_room()
            if not r:
                return await reply({'error': NOT_YOURS})
            await reply({'ok': True})
        elif op == 'chat.leave':
            r = need_room()
            if r:
                self.db.execute('DELETE FROM members WHERE room=? AND agent=?', (r['id'], me))
                self.db.commit()
            await reply({'ok': bool(r)})
        elif op == 'chat.search':
            await reply({'messages': self.search(msg.get('q') or '', agent=me)})
        elif op == 'chat.inbox':
            items = self.inbox(me)
            await reply({'items': items})
            if not msg.get('peek'):
                self.mark_inbox(items)
        elif op == 'chat.ask':
            if not str(msg.get('question') or '').strip():
                return await reply({'error': 'ask what?'})
            aid = self.ask(me, msg['question'], msg.get('options') or [], bool(msg.get('multi')), msg.get('details') or '',
                           msg.get('room'))
            wait = max(0.0, min(590.0, float(msg.get('wait') or 0)))
            if wait:
                fut = asyncio.get_running_loop().create_future()
                self.ask_waiters.setdefault(aid, set()).add(fut)
                gone = asyncio.ensure_future(reader.read(1))
                done, _ = await asyncio.wait({fut, gone}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                self.ask_waiters.get(aid, set()).discard(fut)
                gone.cancel()
                if fut.done():
                    return await reply({'ok': True, 'id': aid, 'answer': fut.result()})
                if gone in done:
                    return
            await reply({'ok': True, 'id': aid, 'pending': True})
        elif op == 'chat.working':                            # (an agent says it is at work, or done: any harness)
            if msg.get('done'):
                self.declared.pop(me, None)
            else:
                self.declared[me] = (time.time(), re.sub(r'\s+', ' ', str(msg.get('note') or '')).strip()[:80])
            await reply({'ok': True})
        elif op == 'chat.withdraw':
            err = self.withdraw(me, int(msg.get('id') or 0), msg.get('why') or '')
            await reply({'error': err} if err else {'ok': True})
        elif op == 'chat.answer_of':
            r = self.db.execute('SELECT question, answered, answer FROM asks WHERE id=?', (int(msg.get('id') or 0),)).fetchone()
            await reply({'error': 'no such question'} if not r else
                        {'ok': True, 'question': r[0], 'answered': bool(r[1]), 'answer': r[2]})
        elif op == 'chat.wake_listen':                          # (a pull adapter: wake requests for its harness)
            harness = re.sub(r'[^A-Za-z0-9_.\-]', '-', str(msg.get('harness') or ''))[:40]
            if not harness:
                return await reply({'error': 'wake-listen needs --harness'})
            gone = asyncio.ensure_future(reader.read(1))
            via = 'helper pid %s' % int(msg['helper_pid']) if str(msg.get('helper_pid') or '').isdigit() else ''
            await self.waker.serve_listener(harness, [str(c) for c in msg.get('can') or []], reply, gone, via)
        elif op == 'chat.wake_ack':
            ok = self.waker.ack(msg.get('wake_id') or 0, msg.get('ok'), str(msg.get('mode') or ''), msg.get('error'),
                                msg.get('open'))
            await reply({'ok': True} if ok else {'error': 'no wake request %s is waiting for an answer' % msg.get('wake_id')})
        elif op == 'chat.listen':
            items = self.inbox(me)
            if not items:
                fut = asyncio.get_running_loop().create_future()
                if msg.get('hook'):                           # (a harness hook arms a listener at every turn end: the
                    old = self.hook_listener.get(me)          #  newest one takes over, so one ping wakes once)
                    if old and not old.done():
                        old.set_result('superseded')
                    self.hook_listener[me] = fut
                elif not me.startswith('ext:'):               # (a session's own background listener: one of it. Started
                    for old in list(self.listeners.get(me, [])):   # again and again they piled up, 52 in one session;
                        if old is not self.hook_listener.get(me) and not old.done():   # an MCP conversation keeps one
                            old.set_result('superseded')      #  per host on purpose: see hand)
                self.listeners.setdefault(me, []).append(fut)
                gone = asyncio.ensure_future(reader.read(1))
                await asyncio.wait({fut, gone}, return_when=asyncio.FIRST_COMPLETED)
                if fut in self.listeners.get(me, []):
                    self.listeners[me].remove(fut)
                if self.hook_listener.get(me) is fut:
                    self.hook_listener.pop(me, None)
                if not fut.done():
                    return                                    # (the listener went away)
                gone.cancel()
                if fut.result() == 'superseded':
                    await reply({'items': [], 'superseded': True})
                    return
                await asyncio.sleep(0.3)                      # (several pings of one message arrive together)
                items = self.inbox(me)
            await reply({'items': items})
            self.mark_inbox(items)
        else:
            await reply({'error': 'unknown op %s' % op})

    # -- the window ------------------------------------------------------------------------------------------------
    def routes(self):
        def guard(req):
            return req.headers.get('X-Hub') == '1'            # (a plain web page cannot send this header)

        def who(req):                                         # (the signed-in person, as a participant in rooms)
            return self.person(req['person']) if req.get('person') else 'user'

        async def poll(req):
            q, me = req.query, who(req)
            rooms = self.rooms_for(me, me == 'user')
            for r in rooms:                                    # (an agent at work on the request it got last, here)
                r['working'] = any(x['state'] == 'working' and not x.get('also') for x in self.message_status(r['id'], me))
            out = {'rooms': rooms, 'agents': self.agents(), 'messages': [],
                   'boss': {'name': self.boss_name(), 'held': self.boss() != BOSS},
                   'asks': self.asks_view() if me == 'user' else [],
                   'me': {'id': me, 'name': self.pname(me), 'admin': bool((req.get('person') or {}).get('admin', True))}}
            if q.get('room') and self.is_in(me, int(q['room'])):
                rid = int(q['room'])
                out['status'] = self.message_status(rid, me)
                ami = getattr(self, 'server_ami', None)        # (Ami played by the hub: at work on this room, or stopped)
                if ami and ami.cfg().get('on'):
                    name = (self.db.execute('SELECT name FROM rooms WHERE id=?', (rid,)).fetchone() or ('',))[0]
                    out['ami'] = {'busy': ami.at_work(name), 'error': (ami.error or ami.ready()) if out['me']['admin'] else ''}
                after = int(q.get('after') or 0)
                out['messages'] = self.read(me, rid, 200, after if after else None, mark=q.get('seen') == '1')
            return web.json_response(out, headers={'Cache-Control': 'no-store'})

        async def send(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            if not str(b.get('text') or '').strip():
                return web.json_response({'ok': False})
            if not self.is_in(who(req), int(b['room'])):       # (a room this person is not in is not there for them)
                return web.json_response({'ok': False, 'error': 'no such room'}, status=404)
            if self.locked(int(b['room'])):
                return web.json_response({'ok': False, 'error': LOG_ONLY}, status=403)
            mid, pinged, unknown = self.post(who(req), int(b['room']), b['text'], b.get('reply_to'))
            return web.json_response({'ok': True, 'id': mid, 'pinged': pinged, 'unknown': unknown, 'outside': self.outside})

        async def around(req):
            """a message and the few before and after it (a reply's original, when the window has not loaded it)"""
            try:
                mid = int(req.query.get('id') or 0)
            except ValueError:
                mid = 0
            r = self.db.execute('SELECT room FROM messages WHERE id=?', (mid,)).fetchone()
            if not r or not self.is_in(who(req), r[0]):        # (a room this person is not in is not there for them)
                return web.json_response({'ok': False, 'error': 'no such message'}, status=404)
            cols = 'SELECT id, room, author, name, kind, text, ts, reply_to FROM messages WHERE room=? AND '
            rows = (self.db.execute(cols + 'id<? ORDER BY id DESC LIMIT 6', (r[0], mid)).fetchall()[::-1]
                    + self.db.execute(cols + 'id>=? ORDER BY id LIMIT 7', (r[0], mid)).fetchall())
            name = self.db.execute('SELECT name FROM rooms WHERE id=?', (r[0],)).fetchone()[0]
            return web.json_response({'ok': True, 'id': mid, 'room': r[0], 'room_name': name,
                                      'messages': [dict(self.view(x), room_name=name) for x in rows]})

        async def new(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            rid, unknown = self.new_room(who(req), b.get('name') or '', b.get('topic') or '', b.get('invite') or [])
            return web.json_response({'ok': rid is not None, 'id': rid, 'unknown': unknown})

        async def rename(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            agent = self.resolve(str(b.get('handle') or ''))
            if agent and agent == self.boss():
                return web.json_response({'ok': False, 'error': '%s\'s profile is fixed' % BOSS_NAME})
            err = 'no such agent' if not agent else (self.rename(agent, b.get('name') or '', who(req))
                                                    if b.get('name') is not None else None)
            if not err and b.get('about') is not None:
                err = self.describe(agent, b['about'])
            return web.json_response({'ok': not err, 'error': err})

        async def invite(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            if not self.is_in(who(req), int(b['room'])):
                return web.json_response({'ok': False, 'error': 'no such room'}, status=404)
            return web.json_response(self.invite(who(req), int(b['room']), b.get('invite') or []))

        async def room_edit(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            err = self.edit_room(int(b.get('room') or 0), b.get('name'), b.get('topic'))
            return web.json_response({'ok': not err, 'error': err})

        async def upload(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            data = await req.read()
            if len(data) > 100 * 1024 * 1024:
                return web.json_response({'ok': False, 'error': 'larger than 100 MB: give its path instead'})
            path = self.save_upload(req.query.get('name') or 'file', data)
            return web.json_response({'ok': True, 'path': path.replace(os.sep, '/')})

        async def stat(req):                               # (a path written in a message: is it a file, a folder, how big)
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            p = req.query.get('path') or ''
            if not os.path.isabs(p):
                p = os.path.join(self.root, p)
            if os.path.isdir(p):
                return web.json_response({'ok': True, 'dir': True})
            if os.path.isfile(p):
                return web.json_response({'ok': True, 'dir': False, 'size': os.path.getsize(p)})
            return web.json_response({'ok': False})

        async def reveal(req):                             # (show a file or folder in Explorer: the user's own click)
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            p = os.path.normpath(str((await req.json()).get('path') or ''))
            if not os.path.isabs(p):
                p = os.path.join(self.root, p)
            if not os.path.exists(p):
                return web.json_response({'ok': False, 'error': 'not found: ' + p})
            if os.name == 'nt':
                subprocess.Popen(['explorer.exe', p] if os.path.isdir(p) else ['explorer.exe', '/select,', p])
            else:
                subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', p if os.path.isdir(p) else os.path.dirname(p)])
            return web.json_response({'ok': True})

        async def answer(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            err = self.answer(int(b.get('id') or 0), b.get('answer'))
            return web.json_response({'ok': not err, 'error': err})

        async def kick(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            agent = self.resolve(str(b.get('handle') or '').lstrip('@'))
            err = self.kick(int(b['room']), agent) if agent else 'nobody answers to that name'
            return web.json_response({'ok': not err, 'error': err})

        async def quick(req):                                   # (the user's quick message from an agent's profile)
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            agent = str(b.get('id') or '')
            agent = self.boss() if agent == BOSS else agent
            text = str(b.get('text') or '').strip()
            if b.get('open') and not text:                        # (just open the conversation: nothing is sent)
                if agent in ('user', 'system', BOSS) or not self.db.execute(
                        'SELECT 1 FROM agents WHERE agent=?', (agent,)).fetchone():
                    return web.json_response({'ok': False, 'error': 'nobody to write to'})
                rid = self.user_dm(agent, who(req))
                self.db.commit()
                return web.json_response({'ok': True, 'room': rid})
            if not text or agent in ('user', 'system', BOSS) or not self.db.execute(
                    'SELECT 1 FROM agents WHERE agent=?', (agent,)).fetchone():
                return web.json_response({'ok': False, 'error': 'nobody to send it to' if text else 'nothing to send'})
            rid = self.user_dm(agent, who(req))
            mid, pinged, _ = self.post(who(req), rid, text)
            return web.json_response({'ok': True, 'room': rid, 'id': mid, 'pinged': pinged})

        async def agent_delete(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            err = self.delete_agent(str(b.get('id') or ''))
            return web.json_response({'ok': not err, 'error': err})

        async def fav(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            self.join(int(b['room']), who(req))
            self.db.execute("UPDATE members SET fav=? WHERE room=? AND agent=?", (1 if b.get('fav') else 0, int(b['room']), who(req)))
            self.db.commit()
            return web.json_response({'ok': True})

        async def order(req):                                   # (the user dragged rooms into another order)
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            try:
                ids = [int(x) for x in (b.get('rooms') or [])][:2000]
            except (TypeError, ValueError):
                return web.json_response({'ok': False, 'error': 'rooms: a list of room ids'})
            self.db.execute("DELETE FROM room_order WHERE agent=?", (who(req),))
            self.db.executemany('INSERT OR REPLACE INTO room_order (agent, room, pos) VALUES (?,?,?)',
                                [(who(req), rid, i) for i, rid in enumerate(ids)])
            self.db.commit()
            return web.json_response({'ok': True})

        async def delete(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            err = self.delete_room(int((await req.json())['room']))
            return web.json_response({'ok': not err, 'error': err})

        async def picture(req):
            if (req.query.get('a') or '') == BOSS:
                return web.FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ami.png'), headers={
                    'Cache-Control': 'max-age=86400' if req.query.get('v') else 'no-store'})
            own = self.hub.accounts.picture(req.query.get('a') or '') if self.is_person(req.query.get('a') or '') else None
            if own:                                            # (a person's own picture: bytes the hub checked to be an image)
                return web.Response(body=own[0], content_type=own[1], headers={
                    'Cache-Control': 'max-age=86400' if req.query.get('v') else 'no-store',
                    'Content-Security-Policy': "default-src 'none'", 'X-Content-Type-Options': 'nosniff'})
            svg = self.picture(req.query.get('a') or '')[0]
            return web.Response(text=svg, content_type='image/svg+xml', headers={
                'Cache-Control': 'max-age=86400' if req.query.get('v') else 'no-store',
                'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'", 'X-Content-Type-Options': 'nosniff'})

        async def picture_ask(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            agent = self.resolve(str((await req.json()).get('handle') or ''))
            if not agent:
                return web.json_response({'ok': False})
            g = self.room('general')
            ext = (self.db.execute('SELECT kind FROM agents WHERE agent=?', (agent,)).fetchone() or ('',))[0] == 'external'
            how = ('then give it to the hub_avatar tool (its description has the rules)' if ext else
                   'then `python tools/hub.py avatar <file.svg>` (`hub.py avatar --help` has the rules)')
            mid = self.post('system', g['id'], 'the user asks %s to draw a new profile picture: a small SVG that shows what it '
                            'is and does, %s' % (self.handle(agent), how))[0]
            self.ping(agent, mid, 'mention')
            self.db.commit()
            return web.json_response({'ok': True, 'listening': bool(self.listeners.get(agent))})

        async def picture_reset(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            agent = self.resolve(str((await req.json()).get('handle') or ''))
            return web.json_response({'ok': bool(agent) and self.set_picture(agent, '') is None})

        async def find(req):
            return web.json_response({'messages': self.search(req.query.get('q') or '', 40, who(req))})

        async def file(req):
            if req.headers.get('Sec-Fetch-Site') not in (None, 'same-origin', 'none'):
                return web.Response(status=403)
            p = req.query.get('path') or ''
            if not os.path.isabs(p):
                p = os.path.join(self.root, p)
            p = os.path.realpath(p)
            ext = os.path.splitext(p)[1].lower()
            up = os.path.realpath(self.uploads)                # (the folders are the admin's PC: other people see
            mine = (req.get('person') or {}).get('admin', True) or p.startswith(up + os.sep)   # what was attached)
            if ext not in FILE_EXT or not mine or not self.inside_roots(p) or not os.path.isfile(p):
                return web.Response(status=404, text='not shown: outside the allowed folders, or not an image / .md')
            if os.path.getsize(p) > 30 * 1024 * 1024:
                return web.Response(status=413, text='too large')
            return web.FileResponse(p, headers={'Content-Type': FILE_EXT[ext], 'Cache-Control': 'no-store',
                                                'X-Content-Type-Options': 'nosniff'})

        async def usage(req):                                   # (each harness: how much of its plan's limits is used)
            ami = getattr(self, 'server_ami', None)             # (and what Ami on the server spent at its API, per person)
            if req.query.get('api'):                            # (that part alone: it does not wait for the harnesses)
                return web.json_response({'api': ami.usage(self.pname) if ami else None})
            return web.json_response({'usage': await self.waker.usage(0 if req.query.get('fresh') else 300,
                                                                       req.query.get('harness') or None),
                                      'api': ami.usage(self.pname) if ami else None})

        async def wakes(req):                                   # (the last wake requests and what came of them)
            rows = self.db.execute('SELECT id, agent, harness, reason, created, done, ok, mode, error, via FROM wakes '
                                   'ORDER BY id DESC LIMIT 50').fetchall()
            return web.json_response({'wakes': [{'id': r[0], 'name': self.handle(r[1]), 'harness': r[2], 'reason': r[3],
                                                 'created': r[4], 'done': r[5], 'ok': r[6], 'mode': r[7], 'error': r[8],
                                                 'via': r[9]}
                                                for r in rows]})

        return [web.get('/api/usage', usage), web.get('/api/wakes', wakes), web.get('/api/chat', poll), web.post('/api/chat/send', send), web.get('/api/chat/around', around), web.post('/api/chat/new', new), web.post('/api/chat/rename', rename), web.post('/api/chat/invite', invite), web.get('/api/avatar', picture), web.post('/api/avatar/ask', picture_ask),
                web.post('/api/avatar/reset', picture_reset), web.post('/api/chat/fav', fav), web.post('/api/chat/order', order),
                web.post('/api/chat/delete', delete), web.post('/api/chat/kick', kick),
                web.post('/api/chat/agent/delete', agent_delete), web.post('/api/chat/quick', quick),
                web.post('/api/chat/answer', answer), web.post('/api/chat/room', room_edit),
                web.post('/api/upload', upload), web.get('/api/stat', stat), web.post('/api/reveal', reveal),
                web.get('/api/chat/search', find), web.get('/file', file)]
