"""orch.py - what the orchestrator needs, kept by the hub in plain code (phase 4 of hub/PROJECT.md). No model calls.

The centre is a graph of connections that builds itself from what sessions do, whatever the project is:

    session --read / used / wrote--> file        from each open Claude Code session's transcript, tailed live
    session --skill--> skill                     the Skill calls in the same transcript
    session --pinged--> session                  from the chat (the inbox table)

kept as an edge table (`edges`) in the hub's SQLite file. From it, with no knowledge of any project:

- what a session works on: the areas (folders) it writes and reads most
- who is connected to whom: a file one session writes and another reads connects the two; summed per area
- overlaps: two sessions writing the same file within a day - both are told, once (the notice is in #hub-logs)
- change notices: `hub.py changed <path, area or name> "<what>"` goes to the sessions that read those files; a
  session that is closed, or not there yet, is shown the notice when it next talks to the hub

The skills index and the orchestrator role are here too.
The orchestrator itself is a Claude Code session (hub/ORCHESTRATOR.md is its brief); this file decides nothing.
"""
import glob
import json
import os
import re
import threading
import time

from aiohttp import web

CLAUDE_HOME = os.environ.get('HUB_CLAUDE_HOME') or os.path.join(os.path.expanduser('~'), '.claude')   # (Claude Code's sessions, transcripts, skills)

WORD = re.compile(r'[a-z0-9]{3,}')
PATHISH = re.compile(r'''(?:[A-Za-z]:[\\/]|\.{0,2}[\\/])?[\w.\-()\\/ ]*[\w\-()]\.(?:py|lua|md|json|xml|html|js|ts|tsx|rs|toml|ya?ml|txt|ps1|sh|css|ini|cfg|vox|c|h|cpp|go|java|cs)\b''')
SKIP_PARTS = ('/appdata/local/temp/', '/tmp/', '/.claude/', '/node_modules/', '/.git/', '/__pycache__/', '/scratchpad/')
SHARED_NAMES = {'claude.md', 'project.md', 'memory.md', '.gitignore', 'readme.md', 'devlog.md'}     # (everyone edits these)
LINK = re.compile(r'\[[^\]\n]+\]\(([^)\n]+)\)')
ABSFILE = re.compile(r'''(?<![\w(])[A-Za-z]:[\\/][^\s"'<>|*?`)]+\.(?:png|jpe?g|gif|webp|md|txt|log)''', re.I)
WINDOW = 30 * 86400
FIRST_TAIL = 3_000_000


def norm(path, cwd=None):
    """an absolute path with forward slashes, or None for what is nobody's business (temp files, .claude, ...)"""
    try:
        p = str(path).strip().strip('"\'')
        if not p or len(p) > 400 or '\n' in p:
            return None
        if not os.path.isabs(p):
            if not cwd:
                return None
            p = os.path.join(cwd, p)
        p = os.path.normpath(p).replace('\\', '/')
        if len(p) > 1 and p[1] == ':':
            p = p[0].upper() + p[1:]
        low = p.lower() + '/'
        if any(s in low for s in SKIP_PARTS):
            return None
        return p
    except (ValueError, TypeError):
        return None


MODEL = re.compile(rb'"model":"([^"]{1,80})"')


class Orch:
    def __init__(self, hub, root, data, log):
        self.hub, self.db, self.root, self.data, self.log = hub, hub.db, root, data, log
        self.skills = []
        self.pending = []                     # (agent, rel, dst, ts) found by the tailer, stored by tick()
        self.pos = {}                         # session id -> (transcript path, offset)
        self.models, self.cwds, self.stored = {}, {}, {}   # session id -> its model / folder, as its transcript says
        self.active = {}                      # session id -> when its transcript last grew (it is working)
        self.in_tool = {}                     # session id -> since when a tool call of it has not returned (a long command)
        self.cache = (0, None)
        self.exists = {}
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS edges (src TEXT, rel TEXT, dst TEXT, n INT, first REAL, last REAL,
                PRIMARY KEY (src, rel, dst));
            CREATE INDEX IF NOT EXISTS edges_dst ON edges (dst);
            CREATE TABLE IF NOT EXISTS tail (agent TEXT PRIMARY KEY, path TEXT, pos INT);
            CREATE TABLE IF NOT EXISTS profiles (agent TEXT PRIMARY KEY, focus TEXT, touches TEXT, updated REAL,
                folders TEXT, skills TEXT, scanned REAL);
            CREATE TABLE IF NOT EXISTS notices (id INTEGER PRIMARY KEY AUTOINCREMENT, ns TEXT, text TEXT, by TEXT,
                ts REAL, projects TEXT, room TEXT);
            CREATE TABLE IF NOT EXISTS notice_seen (notice INT, agent TEXT, PRIMARY KEY (notice, agent));
            CREATE TABLE IF NOT EXISTS overlaps (key TEXT PRIMARY KEY, ts REAL);
            CREATE TABLE IF NOT EXISTS roles (role TEXT PRIMARY KEY, agent TEXT, since REAL);
            CREATE TABLE IF NOT EXISTS role_asks (ask INTEGER PRIMARY KEY, agent TEXT, created REAL, done REAL, ok INT);
        ''')
        try:
            self.db.execute('ALTER TABLE notices ADD COLUMN agents TEXT')
        except Exception:
            pass
        for agent, path, pos in self.db.execute('SELECT agent, path, pos FROM tail'):
            self.pos[agent] = (path, pos)
        self.db.commit()
        skills_dir = os.path.join(CLAUDE_HOME, 'skills')    # (the window may show SKILL.md files)
        self.extra_roots = [skills_dir]
        if skills_dir not in self.hub.chat.file_roots:
            self.hub.chat.file_roots = list(self.hub.chat.file_roots) + [skills_dir]
        threading.Thread(target=self.tail_loop, daemon=True).start()
        threading.Thread(target=self.slow_loop, daemon=True).start()

    # -- watching what sessions do (threads: files only; results are handed to tick()) ----------------------------
    def cfg(self):
        return self.hub.folders.cfg() if getattr(self.hub, 'folders', None) else {}

    def roots(self):
        return [self.root] + [f for f in self.cfg().get('folders', []) if os.path.normcase(f) != os.path.normcase(self.root)]

    def short(self, folder):
        """folders whose subfolders are projects in their own right (this one, and `primary` in data/config.json):
        their areas go by the subfolder's name alone"""
        prim = self.cfg().get('primary') or ''
        return os.path.normcase(os.path.normpath(folder)) in (os.path.normcase(os.path.normpath(self.root)),
                                                             os.path.normcase(os.path.normpath(prim)) if prim else '')

    def area(self, path):
        """the part of the user's work a file belongs to: a project folder of this repo, or <folder>/<subfolder>"""
        low = path.lower()
        for r in self.roots():
            rn = os.path.normpath(r).replace('\\', '/')
            if low.startswith(rn.lower() + '/'):
                parts = path[len(rn) + 1:].split('/')
                first = parts[0] if len(parts) > 1 else '(top)'
                return first if self.short(r) else os.path.basename(rn) + '/' + first
        parts = path.split('/')
        if 'Projects' in parts and parts.index('Projects') + 1 < len(parts) - 1:
            return parts[parts.index('Projects') + 1]
        return parts[-2] if len(parts) > 1 else path

    def is_file(self, p):
        v = self.exists.get(p)
        if v is None:
            if len(self.exists) > 20000:
                self.exists.clear()
            v = self.exists[p] = os.path.isfile(p)
        return v

    def events_of(self, entry):
        """the (rel, target) pairs of one transcript line"""
        msg = entry.get('message') or {}
        if entry.get('type') != 'assistant' or not isinstance(msg.get('content'), list):
            return []
        cwd, out = entry.get('cwd'), []
        for it in msg['content']:
            if not isinstance(it, dict) or it.get('type') != 'tool_use':
                continue
            name, inp = it.get('name'), it.get('input') or {}
            if name in ('Read', 'NotebookRead'):
                p = norm(inp.get('file_path') or inp.get('notebook_path'), cwd)
                if p:
                    out.append(('read', 'file:' + p))
            elif name in ('Edit', 'Write', 'NotebookEdit', 'MultiEdit'):
                p = norm(inp.get('file_path') or inp.get('notebook_path'), cwd)
                if p:
                    out.append(('wrote', 'file:' + p))
            elif name == 'Skill' and inp.get('skill'):
                out.append(('skill', 'skill:' + str(inp['skill'])[:60]))
            elif name in ('Bash', 'PowerShell'):
                seen = set()
                for m in PATHISH.finditer(str(inp.get('command') or '')[:4000]):
                    tok = m.group(0).strip()
                    if tok.startswith('/c/') or tok.startswith('/C/'):
                        tok = 'C:' + tok[2:]
                    p = norm(tok, cwd)
                    if p and p not in seen and self.is_file(p):
                        seen.add(p)
                        out.append(('used', 'file:' + p))
        return out

    def open_sessions(self):
        out = {}
        for f in glob.glob(os.path.join(CLAUDE_HOME, 'sessions', '*.json')):
            try:
                d = json.load(open(f, encoding='utf-8'))
                if d.get('sessionId'):
                    out[d['sessionId']] = d.get('cwd') or ''
            except (OSError, ValueError):
                pass
        return out

    def tail_once(self):
        opened = self.open_sessions()
        self.cwds.update(opened)
        for sid in opened:
            path, pos = self.pos.get(sid, (None, None))
            if not path or not os.path.exists(path):
                hits = glob.glob(os.path.join(CLAUDE_HOME, 'projects', '*', sid + '.jsonl'))
                if not hits:
                    continue
                path, pos = max(hits, key=os.path.getmtime), None
            size = os.path.getsize(path)
            fresh = pos is None
            if fresh:
                pos = max(0, size - FIRST_TAIL)
            if size < pos:
                pos = 0
            if size == pos:
                self.pos[sid] = (path, pos)
                continue
            if not fresh:
                self.active[sid] = time.time()
            with open(path, 'rb') as fh:
                fh.seek(pos)
                chunk = fh.read(min(size - pos, 8_000_000))
            end = chunk.rfind(b'\n')
            if end < 0:
                continue
            lines = chunk[:end].split(b'\n')
            if fresh and pos:
                lines = lines[1:]                                  # (the first one is cut)
            for raw in lines:
                if b'"tool_result"' in raw:                          # (a tool call returned)
                    self.in_tool.pop(sid, None)
                elif b'"type":"assistant"' in raw and b'"tool_use"' in raw and not fresh:
                    self.in_tool[sid] = time.time()
                if b'"type":"assistant"' in raw:                     # (the model it runs on: the latest answer's)
                    m = MODEL.search(raw)
                    if m and not m.group(1).startswith(b'<'):
                        self.models[sid] = m.group(1).decode('utf-8', 'replace')[:60]
                if b'"tool_use"' not in raw:
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                try:
                    ts = time.mktime(time.strptime(entry.get('timestamp', '')[:19], '%Y-%m-%dT%H:%M:%S')) - time.timezone
                except ValueError:
                    ts = time.time()
                for rel, dst in self.events_of(entry):
                    self.pending.append((sid, rel, dst, ts))
            self.pos[sid] = (path, pos + end + 1)

    def backfill_models(self):
        """the model and folder of Claude Code sessions the tailer has not seen (closed ones), from their transcript"""
        for (sid,) in self.db.execute("SELECT agent FROM agents WHERE kind='claude' AND (model IS NULL OR model='')").fetchall():
            if sid in self.models:
                continue
            hits = glob.glob(os.path.join(CLAUDE_HOME, 'projects', '*', sid + '.jsonl'))
            if not hits:
                continue
            path = max(hits, key=os.path.getmtime)
            with open(path, 'rb') as fh:
                fh.seek(max(0, os.path.getsize(path) - 400_000))
                tail = fh.read()
            models = [m for m in MODEL.findall(tail) if not m.startswith(b'<')]
            if models:
                self.models[sid] = models[-1].decode('utf-8', 'replace')[:60]
                cwds = re.findall(rb'"cwd":"((?:[^"\\]|\\.)*)"', tail)
                if cwds and sid not in self.cwds:
                    try:
                        self.cwds[sid] = json.loads(b'"' + cwds[-1] + b'"')
                    except ValueError:
                        pass

    def tail_loop(self):
        time.sleep(1)
        while True:
            try:
                self.tail_once()
            except Exception as e:
                self.log('orch tail:', repr(e))
            time.sleep(2)                     # (often enough to show 'working' while a session works)

    def slow_loop(self):
        while True:
            try:
                self.skills = self.scan_skills()
            except Exception as e:
                self.log('orch scan:', repr(e))
            time.sleep(300)

    def tick(self):
        """called from the hub's pump (the database thread): store what the tailer found, look for overlaps"""
        if time.time() - getattr(self, 'named_at', 0) > 30:
            self.named_at = time.time()
            try:
                self.auto_name()
            except Exception as e:
                self.log('orch auto_name:', repr(e))
        if not getattr(self, 'backfilled', False):            # (closed sessions: once, from their transcript's end)
            self.backfilled = True
            try:
                self.backfill_models()
            except Exception as e:
                self.log('orch backfill:', repr(e))
        for sid, model in list(self.models.items()):
            cur = (model, self.cwds.get(sid) or '')
            if self.stored.get(sid) != cur:
                self.stored[sid] = cur
                self.db.execute('UPDATE agents SET model=?, cwd=COALESCE(NULLIF(?, \'\'), cwd) WHERE agent=?',
                                (cur[0], cur[1], sid))
                self.db.commit()
        if not self.pending:
            return
        events, self.pending = self.pending, []
        wrote = set()
        for agent, rel, dst, ts in events:
            self.db.execute('INSERT INTO edges VALUES (?,?,?,1,?,?) ON CONFLICT(src, rel, dst) DO UPDATE SET '
                            'n=n+1, last=MAX(last, excluded.last)', ('session:' + agent, rel, dst, ts, ts))
            if rel == 'wrote' and time.time() - ts < 3600:
                wrote.add((agent, dst))
        for sid, (path, pos) in list(self.pos.items()):
            self.db.execute('INSERT OR REPLACE INTO tail VALUES (?,?,?)', (sid, path, pos))
        self.db.commit()
        self.cache = (0, None)
        for agent, dst in wrote:
            self.check_overlap(agent, dst)

    def check_overlap(self, agent, dst):
        """two sessions wrote the same file within a day: tell both, once a day per file and pair"""
        if dst.rsplit('/', 1)[-1].lower() in SHARED_NAMES:
            return
        now, chat = time.time(), self.hub.chat
        for (src,) in self.db.execute("SELECT src FROM edges WHERE dst=? AND rel='wrote' AND src!=? AND last>?",
                                      (dst, 'session:' + agent, now - 86400)).fetchall():
            other = src[8:]
            key = '|'.join(sorted([agent, other])) + '|' + dst
            r = self.db.execute('SELECT ts FROM overlaps WHERE key=?', (key,)).fetchone()
            if r and now - r[0] < 86400:
                continue
            self.db.execute('INSERT OR REPLACE INTO overlaps VALUES (?,?)', (key, now))
            room = chat.room(chat.LOG_ROOM)            # (the hub's log, with its other notices - the user, 2026-12-12; it was a
                                                       #  room of its own, #overlaps. The two sessions and Ami are pinged as before)
            known = [a for a in (agent, other) if self.db.execute('SELECT 1 FROM agents WHERE agent=?', (a,)).fetchone()]
            mid = chat.post('system', room['id'], '%s and %s both edited %s within a day. Check you are not undoing '
                            'each other\'s work.' % (self.name(agent), self.name(other), dst[5:]))[0]
            for a in known:
                chat.ping(a, mid, 'notice')
            boss = self.role()
            if boss and boss not in known:
                chat.ping(boss, mid, 'event')
            self.db.commit()

    def scan_skills(self):
        out = []
        for base in (os.path.join(CLAUDE_HOME, 'skills'),
                     os.path.join(self.root, '.claude', 'skills')):
            for f in glob.glob(os.path.join(base, '*', 'SKILL.md')):
                try:
                    head = open(f, encoding='utf-8', errors='replace').read(6000)
                except OSError:
                    continue
                name = re.search(r'^name:\s*(.+)$', head, re.M)
                desc = re.search(r'^description:\s*(.+(?:\n[ \t]+.+)*)', head, re.M)
                out.append({'name': (name.group(1).strip() if name else os.path.basename(os.path.dirname(f))),
                            'description': re.sub(r'\s+', ' ', desc.group(1)).strip()[:600] if desc else '',
                            'path': f})
        return out

    # -- reading the graph -----------------------------------------------------------------------------------------
    def name(self, agent):
        r = self.db.execute('SELECT COALESCE(alias, handle) FROM agents WHERE agent=?', (agent,)).fetchone()
        return r[0] if r else self.hub.names().get(agent[:8], agent[:8])

    def graph(self):
        """everything derived from the edges, cached for a few seconds"""
        if time.time() - self.cache[0] < 8 and self.cache[1]:
            return self.cache[1]
        now = time.time()
        files, sess_area, skills = {}, {}, {}
        for src, rel, dst, n, last in self.db.execute('SELECT src, rel, dst, n, last FROM edges WHERE last > ?',
                                                      (now - WINDOW,)):
            agent = src[8:]
            if rel == 'skill':
                skills.setdefault(agent, {})[dst[6:]] = n
                continue
            path = dst[5:]
            f = files.setdefault(path, {'w': {}, 'r': {}})
            if rel == 'wrote':
                f['w'][agent] = (n, last)
            else:
                f['r'][agent] = f['r'].get(agent, 0) + n
            sa = sess_area.setdefault(agent, {}).setdefault(self.area(path), [0, 0])
            sa[0 if rel == 'wrote' else 1] += n
        works = {}                            # agent -> [(area, share)]: where it works most (writes count triple)
        for agent, areas in sess_area.items():
            total = sum(w * 3 + r for w, r in areas.values()) or 1
            works[agent] = [(a, round((w * 3 + r) / total, 2)) for a, (w, r) in
                            sorted(areas.items(), key=lambda x: -(x[1][0] * 3 + x[1][1]))[:4] if (w * 3 + r) / total >= 0.2]
        conns, pairs, overlaps = {}, {}, []
        for path, f in files.items():
            readers = {a for a in f['r'] if a not in f['w']}
            if f['w'] and readers:            # (someone writes it, someone else reads it)
                d = conns.setdefault(self.area(path), {'writers': {}, 'readers': {}, 'files': {}})
                for a, (n, _) in f['w'].items():
                    d['writers'][a] = d['writers'].get(a, 0) + n
                for a in readers:
                    d['readers'][a] = d['readers'].get(a, 0) + f['r'][a]
                    for w in f['w']:
                        pairs[(a, w)] = pairs.get((a, w), 0) + 1
                d['files'][path] = sum(f['r'][a] for a in readers)
            recent = [a for a, (_, last) in f['w'].items() if now - last < 86400]
            if len(recent) > 1 and path.rsplit('/', 1)[-1].lower() not in SHARED_NAMES:
                overlaps.append({'file': path, 'agents': recent})
        g = {'files': files, 'sess_area': sess_area, 'works': works, 'conns': conns, 'pairs': pairs,
             'overlaps': overlaps, 'skills': skills}
        self.cache = (time.time(), g)
        return g

    def profile(self, agent):
        r = self.db.execute('SELECT focus, touches FROM profiles WHERE agent=?', (agent,)).fetchone()
        return {'focus': (r[0] if r else '') or '', 'touches': json.loads(r[1]) if r and r[1] else []}

    def projects_of(self, agent):
        """the areas a session works on: what it writes and reads, plus what it said itself"""
        out = [a for a, _ in self.graph()['works'].get(agent, [])]
        for t in self.profile(agent)['touches']:
            if t not in out:
                out.append(t)
        if not out:
            r = self.db.execute('SELECT label FROM sessions WHERE agent=?', (agent,)).fetchone()
            folder = r[0].split('/')[0] if r else ''
            if folder and folder != os.path.basename(self.root):
                out.append(folder)
        return out

    def on_area(self, word):
        """connected sessions whose main work is the area called that (most of what they read and write), open first"""
        w, names, out = str(word).lower(), self.hub.names(), []
        for (agent,) in self.db.execute("SELECT agent FROM agents WHERE kind='claude'"):
            works = self.graph()['works'].get(agent, [])
            if works and works[0][0].lower().split('/')[-1] == w and works[0][1] >= 0.5:
                out.append(agent)
        return sorted(out, key=lambda a: a[:8] not in names)

    def by_area(self, word):
        """the one open session that works on that area, when nobody is called that"""
        names = self.hub.names()
        hits = [a for a in self.on_area(word) if a[:8] in names or os.environ.get('TURN_TEST') == '1']
        return hits[0] if len(hits) == 1 else None

    def auto_name(self):
        """a session that never named itself gets the name of what it mostly works on (it or the user can change it)"""
        chat, names = self.hub.chat, self.hub.names()
        for (agent,) in self.db.execute("SELECT agent FROM agents WHERE kind='claude' AND alias IS NULL").fetchall():
            works = self.graph()['works'].get(agent, [])
            if agent[:8] not in names or not works or works[0][1] < 0.6:
                continue
            name = re.sub(r'[^A-Za-z0-9_.\-]', '-', works[0][0].split('/')[-1]).strip('-.')
            if len(name) < 2 or name.startswith('(') or name.lower() in ('tools', 'top'):
                continue
            taken = chat.resolve(name)
            if taken and taken != agent and self.db.execute('SELECT alias FROM agents WHERE agent=?', (taken,)).fetchone()[0]:
                continue                                           # (someone is really called that)
            if chat.rename(agent, name, 'system') is None:
                self.log('named %s -> %s (works on %s %d%%)' % (agent[:8], name, works[0][0], works[0][1] * 100))

    def set_focus(self, agent, text, touches):
        self.db.execute('INSERT INTO profiles (agent, focus, touches, updated) VALUES (?,?,?,?) ON CONFLICT(agent) DO '
                        'UPDATE SET focus=excluded.focus, touches=excluded.touches, updated=excluded.updated',
                        (agent, str(text)[:300], json.dumps([str(t).strip()[:60] for t in touches if str(t).strip()][:20]),
                         time.time()))
        self.db.commit()
        self.cache = (0, None)

    def cfg(self):
        try:
            return json.load(open(os.path.join(self.data, 'config.json'), encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def set_cfg(self, key, value):
        c = self.cfg()
        c[key] = value
        json.dump(c, open(os.path.join(self.data, 'config.json'), 'w', encoding='utf-8'), indent=2)

    ROLE_YES, ROLE_NO = 'Yes, give it the role', 'No'

    def ask_role(self, me):
        """an agent asks for the orchestrator role: a question card for the user, and nothing else. The role sits in
        every room, so taking it always needs the user's yes in the window (the user's choice, 2026-12-08) - also when
        nobody holds it. One open request per agent."""
        chat = self.hub.chat
        r = self.db.execute('SELECT r.ask FROM role_asks r JOIN asks a ON a.id=r.ask WHERE r.agent=? AND r.done IS NULL '
                            'AND a.answered IS NULL AND r.created>?', (me, time.time() - 86400)).fetchone()
        aid = r[0] if r else None
        if aid is None:
            holder = self.role()
            aid = chat.ask(me, '@%s asks for the orchestrator role. Give it the role?' % chat.handle(me),
                           [self.ROLE_YES, self.ROLE_NO], room='asks', details=(
                               'It calls itself "%s": an agent gives itself its name, so check that this is the one you '
                               'expect.\nIts session: %s\nThe role is held by: %s\nThe orchestrator sits in every room and can '
                               'read all of them. Only your yes gives the role; a no, or no answer, leaves it where it is.'
                               % (chat.handle(me), me, ('@%s (session %s)' % (chat.boss_name(), holder)) if holder
                                  else 'nobody')))
            self.db.execute('INSERT INTO role_asks (ask, agent, created) VALUES (?,?,?)', (aid, me, time.time()))
            self.db.commit()
            self.log('role: asked for by @%s (session %s), question #%d; held by %s' % (chat.handle(me), me, aid,
                                                                                     holder or 'nobody'))
        return {'ok': True, 'pending': True, 'ask': aid, 'text': (
            'The orchestrator role needs the user\'s yes: question #%d waits in the user\'s window (#asks). You do not '
            'have the role. The answer comes to you as a ping; after a yes, run this again for the brief and the '
            'digest.' % aid)}

    def role_answered(self, aid, answer):
        """the user answered a question card (Chat.answer): if it was a request for the role, a yes gives it"""
        r = self.db.execute('SELECT agent FROM role_asks WHERE ask=? AND done IS NULL', (aid,)).fetchone()
        if not r:
            return
        me, ok = r[0], str(answer).strip() == self.ROLE_YES     # (anything but the yes button is a no)
        self.db.execute('UPDATE role_asks SET done=?, ok=? WHERE ask=?', (time.time(), 1 if ok else 0, aid))
        chat = self.hub.chat
        self.log('role: the user said %s to @%s (session %s), question #%d' % ('yes' if ok else 'no', chat.handle(me), me, aid))
        if ok:
            self.give_role(me)
        self.db.commit()

    def give_role(self, me):
        chat = self.hub.chat
        old = self.role()
        self.db.execute('INSERT OR REPLACE INTO roles VALUES (?,?,?)', ('orchestrator', me, time.time()))
        r = chat.room('orchestrator')
        if not r:
            chat.new_room('system', 'orchestrator', 'What the hub tells the orchestrator; the user can write to it '
                          'here.', [])
            r = chat.room('orchestrator')
        chat.join(r['id'], me)
        was = chat.handle(me)
        name = chat.take_role(me, old)
        if old != me:
            chat.post('system', chat.room(chat.LOG_ROOM)['id'], '%s is the orchestrator now and goes by @%s: it sits in '
                      'every room, and what the user writes without pinging anyone goes to it' % (was, name))
        self.db.commit()

    def role(self, role='orchestrator'):
        r = self.db.execute('SELECT agent FROM roles WHERE role=?', (role,)).fetchone()
        return r[0] if r else None

    def touchers(self, prefix=None, area=None):
        """sessions that read or wrote files under a path, or in an area, with how often"""
        g, out = self.graph(), {}
        low = prefix.lower().rstrip('/') if prefix else None
        for path, f in g['files'].items():
            if low is not None:
                pl = path.lower()
                if not (pl == low or pl.startswith(low + '/')):
                    continue
            elif self.area(path).lower() != area.lower():
                continue
            for a, n in f['r'].items():
                out[a] = out.get(a, 0) + n
            for a, (n, _) in f['w'].items():
                out[a] = out.get(a, 0) + n
        return out

    # -- change notices --------------------------------------------------------------------------------------------
    def changed(self, me, target, text, path=None):
        chat, g = self.hub.chat, self.graph()
        target = str(target).strip()
        areas = {a.lower(): a for d in (g['conns'], *g['sess_area'].values()) for a in d}
        who, label, source = {}, target, None
        p = norm(path) if path else None
        if p:                                                      # a file or folder: whoever touches it
            who, source = self.touchers(prefix=p), 'path'
            label = self.area(p + '/x') if os.path.isdir(p) else self.area(p)
        elif target.lower() in areas:                              # an area: whoever touches its files
            label = areas[target.lower()]
            who, source = self.touchers(area=label), 'area'
        who.pop(me, None)
        who.pop('user', None)
        names = self.hub.names()
        test = os.environ.get('TURN_TEST') == '1'
        connected = {a for (a,) in self.db.execute('SELECT agent FROM agents')}
        now_ping = [a for a in who if a in connected and (test or a[:8] in names or a.startswith('ext:'))]
        later = [a for a in who if a not in now_ping]
        room = 'area-' + re.sub(r'[^a-z0-9_.\-]', '-', label.lower())
        r = chat.room(room)
        if not r:
            chat.new_room('system', room, 'Changes to %s - for the sessions that use it' % label, [])
            r = chat.room(room)
        for a in [me] + now_ping:
            chat.join(r['id'], a)
        mid = chat.post(me, r['id'], '[change] %s: %s' % (p or label, str(text)[:2000]))[0]
        for a in now_ping:
            chat.ping(a, mid, 'notice')
        boss = self.role()
        if boss and boss not in now_ping and boss != me:
            chat.join(r['id'], boss)
            chat.ping(boss, mid, 'event')
        nid = self.db.execute('INSERT INTO notices (ns, text, by, ts, projects, room, agents) VALUES (?,?,?,?,?,?,?)',
                              (label, str(text)[:2000], me, time.time(), json.dumps([label]), room,
                               json.dumps(later))).lastrowid
        for a in now_ping + [me]:
            self.db.execute('INSERT OR IGNORE INTO notice_seen VALUES (?,?)', (nid, a))
        self.db.commit()
        return {'room': room, 'known': bool(source), 'source': source, 'label': label,
                'notified': [chat.handle(a) for a in now_ping], 'later': [self.name(a) for a in later]}

    def unseen_notices(self, agent, mark=True):
        """notices this session was not there for: it used those files, or it works on that area now"""
        mine = {x.lower() for x in self.projects_of(agent)}
        out = []
        for nid, ns, text, by, ts, projects, room, agents in self.db.execute(
                'SELECT id, ns, text, by, ts, projects, room, agents FROM notices WHERE ts > ? AND id NOT IN '
                '(SELECT notice FROM notice_seen WHERE agent=?) ORDER BY id', (time.time() - WINDOW, agent)):
            hit = agent in json.loads(agents or '[]') or bool(mine & {x.lower() for x in json.loads(projects or '[]')})
            if by != agent and hit:
                out.append({'ns': ns, 'text': text, 'by': self.name(by), 'ts': ts, 'room': room})
            if mark and (hit or mine):
                self.db.execute('INSERT OR IGNORE INTO notice_seen VALUES (?,?)', (nid, agent))
        if mark:
            self.db.commit()
        return out

    # -- skills ------------------------------------------------------------------------------------------------------
    def find_skills(self, q, n=8):
        words = set(WORD.findall(str(q).lower()))
        if not words:
            return [{'name': s['name'], 'description': s['description'][:160]} for s in self.skills]
        scored = []
        for s in self.skills:
            name, text = set(WORD.findall(s['name'].lower())), set(WORD.findall(s['description'].lower()))
            score = 3 * len(words & name) + len(words & text)
            if score:
                scored.append((score, s))
        return [{'name': s['name'], 'description': s['description'][:300], 'path': s['path']}
                for _, s in sorted(scored, key=lambda x: -x[0])[:n]]

    # -- the picture ---------------------------------------------------------------------------------------------------
    def overview(self):
        chat, now, names, g = self.hub.chat, time.time(), self.hub.names(), self.graph()
        boss = self.role()
        rows, seen = [], set()
        for agent, own, alias, kind, last in self.db.execute(
                'SELECT agent, handle, alias, kind, last FROM agents WHERE agent != ? AND last > ? ORDER BY last DESC',
                ('user', now - 7 * 86400)):
            rows.append((agent, alias or own, kind, last, True))
            seen.add(agent)
        opened = self.open_sessions()
        for agent in g['works']:                                   # (sessions seen working that never spoke to the hub)
            if agent not in seen and agent in opened:
                rows.append((agent, self.name(agent), 'claude', now, False))
        sessions, ids = [], {}
        for agent, handle, kind, last, connected in rows:
            p = self.profile(agent)
            note = self.db.execute('SELECT note FROM sessions WHERE agent=?', (agent,)).fetchone()
            sk = g['skills'].get(agent, {})
            sid = agent[:8] if kind == 'claude' else agent
            ids[agent] = sid
            sessions.append({'id': sid, 'handle': handle, 'kind': kind, 'connected': connected,
                             'open': kind != 'claude' or agent[:8] in names, 'listening': bool(chat.listeners.get(agent)),
                             'ago': now - last, 'focus': chat.about(agent) or p['focus'] or (note[0] if note else ''),
                             'projects': self.projects_of(agent), 'works': g['works'].get(agent, []),
                             'skills': [k for k, _ in sorted(sk.items(), key=lambda x: -x[1])[:6]], 'skilln': sk,
                             'role': 'orchestrator' if agent == boss else '', 'used': self.hub.used(agent)})
        conns = []
        for area, d in sorted(g['conns'].items(), key=lambda x: -sum(x[1]['readers'].values())):
            conns.append({'area': area,
                          'writers': [self.name(a) for a in sorted(d['writers'], key=lambda a: -d['writers'][a])],
                          'readers': [{'name': self.name(a), 'n': n} for a, n in
                                      sorted(d['readers'].items(), key=lambda x: -x[1])],
                          'nfiles': len(d['files']),
                          'files': [f for f, _ in sorted(d['files'].items(), key=lambda x: -x[1])[:8]]})
        links = []
        for agent, areas in g['sess_area'].items():
            if agent not in ids:
                continue
            for a, (w, r) in sorted(areas.items(), key=lambda x: -(x[1][0] * 3 + x[1][1]))[:6]:
                links.append({'s': ids[agent], 'a': a, 'w': w, 'r': r})
        talks = [{'from': self.name(a), 'to': self.name(b), 'n': n, 'fs': ids.get(a, a), 'ts': ids.get(b, b)}
                 for a, b, n in self.db.execute(
                     "SELECT m.author, i.agent, COUNT(*) FROM inbox i JOIN messages m ON m.id=i.msg "
                     "WHERE m.author != 'system' AND i.agent != 'system' GROUP BY m.author, i.agent ORDER BY 3 DESC LIMIT 60")]
        notices = [{'ns': ns, 'text': text, 'by': self.name(by), 'ago': now - ts, 'room': room,
                    'later': [self.name(a) for a in json.loads(ag or '[]')]} for ns, text, by, ts, room, ag in
                   self.db.execute('SELECT ns, text, by, ts, room, agents FROM notices ORDER BY id DESC LIMIT 20')]
        nedges = self.db.execute('SELECT COUNT(*) FROM edges').fetchone()[0]
        return {'sessions': sessions, 'conns': conns, 'links': links, 'talks': talks, 'people': self.people(),
                'notices': notices, 'overlaps': [{'file': o['file'], 'agents': [self.name(a) for a in o['agents']]}
                                                 for o in g['overlaps']],
                'orchestrator': chat.handle(boss) if boss else None, 'skills': len(self.skills), 'edges': nedges,
                'files': len(g['files'])}

    def digest(self, agent='user'):
        o, st = self.overview(), self.hub.state()
        L = ['SESSIONS (what each works on, from what it reads and writes)']
        for s in sorted(o['sessions'], key=lambda s: (not s['open'], s['ago'])):
            L.append('  @%s [%s%s%s]%s works on: %s%s%s' % (
                s['handle'], 'listening' if s['listening'] else 'open' if s['open'] else 'closed',
                ', ' + s['kind'] if s['kind'] != 'claude' else '', '' if s['connected'] else ', not connected to the hub',
                ' (orchestrator)' if s['role'] else '',
                ', '.join('%s %d%%' % (a, sh * 100) for a, sh in s['works']) or ', '.join(s['projects']) or 'unknown yet',
                ('  - ' + s['focus']) if s['focus'] else '',
                ('  skills used: ' + ', '.join(s['skills'])) if s['skills'] else ''))
        L.append('CONNECTIONS SEEN (a file one session writes and another reads; %d files, %d edges in the graph)'
                 % (o['files'], o['edges']))
        for d in o['conns'][:25]:
            L.append('  %s: written by %s; read by %s  (%d files, e.g. %s)' % (
                d['area'], ', '.join(d['writers']), ', '.join('%s x%d' % (r['name'], r['n']) for r in d['readers']),
                d['nfiles'], ', '.join(f.rsplit('/', 1)[-1] for f in d['files'][:3])))
        if o['overlaps']:
            L.append('OVERLAPS (the same file written by two sessions within a day)')
            for x in o['overlaps']:
                L.append('  %s: %s' % (x['file'], ', '.join(x['agents'])))
        L.append('ROOMS')
        for r in self.hub.chat.rooms_for(agent, agent == 'user'):      # (an agent: the rooms it is in, no others)
            if r['kind'] == 'room':
                L.append('  #%s  %s  (%s)' % (r['name'], r['topic'], ', '.join(m for m in r['members'] if m != 'user')))
        L.append('RECENT CHANGE NOTICES')
        for n in o['notices'][:8]:
            L.append('  %s by @%s, %d min ago: %s%s' % (n['ns'], n['by'], n['ago'] / 60, n['text'][:160],
                                                       ('  (waits for: ' + ', '.join(n['later']) + ')') if n['later'] else ''))
        L.append('QUEUE: %d running, %d waiting' % (len(st['running']), len(st['waiting'])))
        for t in st['running'] + st['waiting']:
            L.append('  %s %s: %s%s' % ('running' if t['elapsed'] is not None else 'waiting', t['agent'], t['what'],
                                       (' - ' + t['why']) if t['why'] else ''))
        return '\n'.join(L)

    def about(self, q):
        """the graph around one thing: a session's name, an area, or part of a path"""
        g, q = self.graph(), str(q).strip().lower()
        L = []
        for agent, areas in g['sess_area'].items():
            if q and q in self.name(agent).lower():
                L.append('@%s works on: %s' % (self.name(agent), ', '.join(
                    '%s (wrote %d, read %d)' % (a, w, r)
                    for a, (w, r) in sorted(areas.items(), key=lambda x: -(x[1][0] * 3 + x[1][1]))[:8])))
                for (rd, wr), n in sorted(g['pairs'].items(), key=lambda x: -x[1]):
                    if rd == agent:
                        L.append('  reads %d file(s) that @%s writes' % (n, self.name(wr)))
                    if wr == agent:
                        L.append('  writes %d file(s) that @%s reads' % (n, self.name(rd)))
        hits = [(p, f) for p, f in g['files'].items() if q and (q in p.lower() or q == self.area(p).lower())]
        for p, f in sorted(hits, key=lambda x: -(len(x[1]['w']) * 5 + len(x[1]['r'])))[:25]:
            L.append('%s  written by: %s; read by: %s' % (p, ', '.join(self.name(a) for a in f['w']) or '-',
                                                         ', '.join(self.name(a) for a in f['r']) or '-'))
        return '\n'.join(L) or 'nothing in the graph matches "%s"' % q

    # -- the agents' connection --------------------------------------------------------------------------------------
    async def op(self, msg, reader, writer):
        async def reply(obj):
            writer.write((json.dumps(obj) + '\n').encode())
            await writer.drain()
        op, chat = msg.get('op'), self.hub.chat
        me = chat.identify(msg)
        if op == 'orch.focus':
            self.set_focus(me, msg.get('text') or '', msg.get('touches') or [])
            await reply({'ok': True, 'projects': self.projects_of(me)})
        elif op == 'orch.changed':
            await reply(self.changed(me, msg.get('ns') or '', msg.get('text') or '', msg.get('path')))
        elif op == 'orch.deps':
            o, q = self.overview(), str(msg.get('q') or '').lower()
            await reply({'conns': [d for d in o['conns'] if not q or q in d['area'].lower()
                                   or any(q in r['name'].lower() for r in d['readers'])
                                   or any(q in w.lower() for w in d['writers'])], 'edges': o['edges']})
        elif op == 'orch.about':
            await reply({'text': self.about(msg.get('q') or '')})
        elif op == 'orch.skills':
            await reply({'skills': self.find_skills(msg.get('q') or '')})
        elif op == 'orch.digest':
            await reply({'text': self.digest(me)})
        elif op == 'orch.claim':
            if self.role() != me:                              # (the role moves only on the user's yes: role_answered)
                return await reply(self.ask_role(me))
            await reply({'ok': True, 'handle': chat.handle(me), 'digest': self.digest(me)})
        elif op == 'orch.release':
            if self.role() == me:
                self.db.execute("DELETE FROM roles WHERE role='orchestrator'")
                self.db.commit()
                chat.drop_role(me)
            await reply({'ok': True})
        else:
            await reply({'error': 'unknown op %s' % op})

    def new_agent(self, agent):
        """a session the hub has not seen before: the orchestrator is told"""
        boss, chat = self.role(), self.hub.chat
        r = chat.room('orchestrator')
        if not boss or boss == agent or not r:
            return
        mid = chat.post('system', r['id'], 'a new session joined: @%s (works on: %s)' % (
            chat.handle(agent), ', '.join(self.projects_of(agent)) or 'unknown yet'))[0]
        chat.ping(boss, mid, 'event')
        self.db.commit()

    def people(self):
        """who has an account here: whether they are signed in, when they were last here, how many agents are theirs
        (nothing when there are no accounts)"""
        acc, chat, now = getattr(self.hub, 'accounts', None), self.hub.chat, time.time()
        if not acc or not acc.server:
            return []
        mine = {}
        for a in chat.agents():
            if a.get('owner') and a['kind'] not in ('user', 'boss'):
                mine.setdefault(a['owner'], []).append(a)
        out = []
        for p in acc.people():
            pid, last = acc.participant(p), acc.last_here(p['id'])
            ags = mine.get(pid, [])
            out.append({'id': pid, 'name': p['name'], 'admin': p['admin'], 'off': p['off'], 'signed_in': last is not None,
                        'ago': None if last is None else now - last, 'agents': len(ags),
                        'open': sum(1 for a in ags if a['open']), 'listening': sum(1 for a in ags if a['listening'])})
        return out

    def library(self, reader='user', admin=True):
        """what is shared: the skills and who used them, the files passed around in chat, and the files more than
        one session has read or written. That is the admin's view: the skills and the sessions' files are on the
        admin's PC. Another person gets the files attached in the rooms they are in, which is what they can open."""
        chat, now, g = self.hub.chat, time.time(), self.graph()
        rooms = None if reader == 'user' else {r for (r,) in self.db.execute('SELECT room FROM members WHERE agent=?', (reader,))}
        up = os.path.realpath(chat.uploads) + os.sep
        used = {}                             # skill -> {session name: n}, all time
        for src, dst, n in self.db.execute("SELECT src, dst, n FROM edges WHERE rel='skill'"):
            used.setdefault(dst[6:], {})[self.name(src[8:])] = n
        skills, known = [], set()
        for s in self.skills:
            u = used.get(s['name'], {})
            known.add(s['name'])
            skills.append({'name': s['name'], 'description': s['description'], 'path': s['path'].replace('\\', '/'),
                           'users': sorted(([k, v] for k, v in u.items()), key=lambda x: -x[1]), 'uses': sum(u.values())})
        for name, u in used.items():          # (used by a session, but not in a folder the hub indexes: plugins, built-ins)
            if name not in known:
                skills.append({'name': name, 'description': '', 'path': '',
                               'users': sorted(([k, v] for k, v in u.items()), key=lambda x: -x[1]), 'uses': sum(u.values())})
        skills.sort(key=lambda s: (-s['uses'], s['name'].lower()))
        posted = {}
        for mid, rid, room, kind, author, name, text, ts in self.db.execute(
                "SELECT m.id, m.room, r.name, m.kind, m.author, m.name, m.text, m.ts FROM messages m JOIN rooms r ON r.id=m.room "
                "WHERE m.kind != 'system' ORDER BY m.id DESC LIMIT 3000"):
            if rooms is not None and rid not in rooms:
                continue
            refs = [t for t in LINK.findall(text) if not re.match(r'https?://', t, re.I)] + ABSFILE.findall(text)
            for ref in refs:
                p = norm(ref, self.root) or ref
                if not admin and not os.path.realpath(p).startswith(up):
                    continue
                e = posted.setdefault(p.lower(), {'path': p, 'n': 0, 'by': 'you' if author == reader else name,
                                                  'room': room, 'ts': ts, 'exists': os.path.isfile(p)})
                e['n'] += 1
        files = []
        for path, f in g['files'].items():
            who = set(f['w']) | set(f['r'])
            if len(who) < 2:
                continue
            files.append({'path': path, 'area': self.area(path),
                          'writers': [[self.name(a), n] for a, (n, _) in sorted(f['w'].items(), key=lambda x: -x[1][0])],
                          'readers': [[self.name(a), n] for a, n in sorted(f['r'].items(), key=lambda x: -x[1])],
                          'sessions': len(who), 'doc': path.lower().endswith(('.md', '.txt', '.log'))})
        files.sort(key=lambda x: (-x['sessions'], -sum(n for _, n in x['writers'] + x['readers'])))
        return {'skills': skills if admin else [], 'posted': sorted(posted.values(), key=lambda e: -e['ts'])[:200],
                'files': files[:300] if admin else [], 'now': now, 'admin': admin}

    def routes(self):
        async def overview(_):
            return web.json_response(self.overview(), headers={'Cache-Control': 'no-store'})

        async def library(req):
            p = req.get('person')                              # (no accounts: the one user, who sees everything)
            return web.json_response(self.library(self.hub.chat.person(p) if p else 'user', p['admin'] if p else True),
                                     headers={'Cache-Control': 'no-store'})
        return [web.get('/api/overview', overview), web.get('/api/library', library)]
