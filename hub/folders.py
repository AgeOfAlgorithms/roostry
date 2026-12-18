"""folders.py - the folders whose Claude Code sessions join the hub: installs / removes the hooks there.

A folder joins by getting the three hub hooks (tools/hub_hook.py) in its `.claude/settings.local.json` - the
personal, uncommitted settings file - and that file in `.git/info/exclude` when the folder is a git repository, so
nothing is added to the repository. This repo itself has them in its committed `.claude/settings.json`.
Sessions pick hooks up when they start (or after `/hooks`).
"""
import json
import os
import re
import sys
import time

from aiohttp import web

import adapters

ENTRY = 'roostry'                                      # (the MCP entry's name in every app's config; it was 'hub'
OLD_ENTRIES = ('hub',)                                 #  until 0.3.2: Connect moves an old one to the new name)


def yaml_with_hub(text, e):
    """Continue's config.yaml with the hub in its mcpServers list (stdlib only, so by text): an earlier hub item is
    replaced, the list's own indentation is kept, the rest of the file is left as it was"""
    lines = text.splitlines()
    for nm in (ENTRY,) + OLD_ENTRIES:                          # (drop an earlier item: its line and the deeper ones)
        for i, l in enumerate(lines):
            m = re.match(r'^(\s*)-\s*name:\s*"?%s"?\s*$' % nm, l)
            if m:
                ind, j = len(m.group(1)), i + 1
                while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > ind):
                    j += 1
                del lines[i:j]
                break
    key = next((i for i, l in enumerate(lines) if re.match(r'^mcpServers:\s*(\[\s*\])?\s*$', l)), None)
    ind = 2
    if key is not None:
        lines[key] = 'mcpServers:'
        nxt = next((l for l in lines[key + 1:] if l.strip()), '')
        if nxt.lstrip().startswith('-'):
            ind = len(nxt) - len(nxt.lstrip())
    p, q = ' ' * ind, json.dumps
    block = ['%s- name: %s' % (p, ENTRY), '%s  command: %s' % (p, q(e['command'])), '%s  args:' % p]
    block += ['%s    - %s' % (p, q(a)) for a in e['args']]
    block += ['%s  env:' % p] + ['%s    %s: %s' % (p, k, q(v)) for k, v in e['env'].items()]
    if key is None:
        lines += ([''] if lines and lines[-1].strip() else []) + ['mcpServers:']
        key = len(lines) - 1
    lines[key + 1:key + 1] = block
    return '\n'.join(lines) + '\n'


def entry_in(fmt, text):
    """(the agent name in it or '?', the entry's name) for an app config holding Roostry's MCP entry, the new name
    first, else ('', '')"""
    for nm in (ENTRY,) + OLD_ENTRIES:
        if fmt == 'json' and text:
            try:
                servers = json.loads(text).get('mcpServers') or {}
            except ValueError:
                return '', ''
            if nm in servers:
                return ((servers[nm] or {}).get('env') or {}).get('HUB_AGENT') or '?', nm
        elif fmt == 'toml' and '[mcp_servers.%s]' % nm in text:
            part = text.split('[mcp_servers.%s]' % nm, 1)[1].split('\n[', 1)[0]
            m = re.search(r'HUB_AGENT\s*=\s*"([^"]+)"', part)
            return (m.group(1) if m else '?'), nm
        elif fmt == 'opencode' and text:
            try:
                srv = ((json.loads(text).get('mcp') or {}).get('servers') or {}).get(nm)
            except (ValueError, AttributeError):
                if '"%s"' % nm in text:
                    return '?', nm
                continue
            if srv:
                return (srv.get('environment') or {}).get('HUB_AGENT') or '?', nm
        elif fmt == 'yaml' and re.search(r'^\s*-\s*name:\s*"?%s"?\s*$' % nm, text, re.M):
            part = re.split(r'^\s*-\s*name:\s*"?%s"?\s*$' % nm, text, maxsplit=1, flags=re.M)[1]
            m = re.search(r'HUB_AGENT:\s*"?([^"\n]+)"?', part.split('\n- ', 1)[0])
            return (m.group(1).strip() if m else '?'), nm
    return '', ''


THEMES = ('pine', 'pine-dark', 'pressroom', 'pressroom-dark', 'brass', 'brass-dark', 'midnight', 'signal', 'daylight',
          'system')
OLD_THEMES = {'paper': 'pressroom', 'deck': 'brass-dark', 'dark': 'midnight', 'light': 'daylight'}   # (removed: the
#  user found Paper & Ink too close to Pressroom and Flight Deck to Brass & Carbon Night, 2026-12-03)
EVENTS = (('SessionStart', 'start'), ('UserPromptSubmit', 'prompt'), ('Stop', 'stop'))
EXTRA = (('PreToolUse', 'gpu', 'Bash|PowerShell'),)     # (event, arg, matcher: added since. Not needed for a folder to
#  count as joined; a joined folder gets them at the hub's start. gpu: GPU jobs go through the queue - the user, 2026-12-18)
MARK = 'hub_hook.py'


def is_hook(command, arg):
    """whether a hook command in a settings file is our `arg` hook, in either form it is written in:
    from source `python "<root>/tools/hub_hook.py" start`, from a build `"<roostry-cli>" hook start`"""
    return bool(re.search(r'(?:%s"|"\s+hook)\s+%s(?!\S)' % (re.escape(MARK), re.escape(arg)), command or ''))


def browse(path):
    """the folders inside a folder of this PC, for the page's folder chooser (a browser has none of its own that
    gives a path). '' is the home folder, '::' the list of drives (Windows)"""
    win = os.name == 'nt'
    path = str(path or '').strip()
    if path == '::' and win:
        drives = ['%s:\\' % d for d in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' if os.path.isdir('%s:\\' % d)]
        return {'path': '', 'parent': None, 'dirs': [{'name': d, 'path': d} for d in drives], 'error': ''}
    p = os.path.abspath(path) if path and os.path.isdir(path) else os.path.expanduser('~')
    up = os.path.dirname(p)
    names, err = [], ''
    try:
        for e in os.scandir(p):
            try:
                if e.is_dir() and not e.name.startswith(('.', '$')) and not (e.is_symlink() or e.is_junction()):   # (Windows' old alias folders: not real places)
                    names.append(e.name)
            except OSError:
                pass
    except OSError:
        err = 'This folder cannot be read.'
    names.sort(key=str.lower)
    return {'path': p, 'parent': up if up != p else ('::' if win else None), 'error': err,
            'dirs': [{'name': n, 'path': os.path.join(p, n)} for n in names[:1000]]}


class Folders:
    def __init__(self, hub, root, data):
        self.hub, self.root = hub, root
        self.adapter_dirs = adapters.roots(root, data)     # (harness adapters add their own pieces to a joined folder:
                                                           #  Claude Code's rewake hook - adapters/*/adapter.json)
        self.cfg_path = os.path.join(data, 'config.json')

    def ui(self):
        """the window's settings (theme, text size)"""
        if getattr(self, '_ui', None) is None:
            self._ui = dict(self.cfg().get('ui') or {'theme': 'pine', 'fs': 1})
            self._ui['theme'] = OLD_THEMES.get(self._ui.get('theme'), self._ui.get('theme')) or 'pine'
        return self._ui

    def cfg(self):
        try:
            return json.load(open(self.cfg_path, encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def save(self, cfg):
        json.dump(cfg, open(self.cfg_path, 'w', encoding='utf-8'), indent=2)

    def hook_cmd(self, arg):
        if os.environ.get('ROOSTRY_EXE'):                      # (a build: the program itself runs the hooks)
            return '"%s" hook %s' % (os.environ['ROOSTRY_EXE'].replace(os.sep, '/'), arg)
        return 'python "%s" %s' % (os.path.join(os.path.abspath(self.root), 'tools', 'hub_hook.py').replace(os.sep, '/'), arg)

    def ensure_hooks(self, cur):
        """the hub_hook.py hooks in a settings dict (EVENTS and EXTRA); -> whether it changed"""
        hooks, changed = cur.setdefault('hooks', {}), False
        for ev, arg, *match in EVENTS + EXTRA:
            groups = hooks.setdefault(ev, [])
            if not any(is_hook(h.get('command'), arg) for g in groups for h in g.get('hooks', [])):
                groups.append(dict({'matcher': match[0]} if match else {},
                                   hooks=[{'type': 'command', 'command': self.hook_cmd(arg), 'timeout': 5}]))
                changed = True
        return changed

    def upgrade(self, log=print):
        """folders that joined before an adapter's piece existed get it (at the hub's start; each install is
        idempotent)"""
        for folder in self.cfg().get('folders', []):
            f = os.path.join(folder, '.claude', 'settings.local.json')
            if self.has_hooks(f):
                try:
                    cur = json.load(open(f, encoding='utf-8'))
                    if self.ensure_hooks(cur):                 # (hooks added since: EXTRA)
                        json.dump(cur, open(f, 'w', encoding='utf-8'), indent=2)
                        log('folders: added the newer Roostry hooks to %s' % folder)
                except (OSError, ValueError):
                    pass
                adapters.run_all(self.adapter_dirs, 'install', folder, log)

    @staticmethod
    def has_hooks(settings_file):
        try:
            d = json.load(open(settings_file, encoding='utf-8'))
        except (OSError, ValueError):
            return False
        return all(any(is_hook(h.get('command'), arg) for g in d.get('hooks', {}).get(ev, [])
                       for h in g.get('hooks', [])) for ev, arg in EVENTS)

    def state(self, folder):
        return (self.has_hooks(os.path.join(folder, '.claude', 'settings.local.json'))
                or self.has_hooks(os.path.join(folder, '.claude', 'settings.json')))

    def add(self, folder):
        folder = os.path.abspath(os.path.expanduser(str(folder).strip().strip('"')))
        if not os.path.isdir(folder):
            return None, 'not a folder: %s' % folder
        if not self.state(folder):
            f = os.path.join(folder, '.claude', 'settings.local.json')
            os.makedirs(os.path.dirname(f), exist_ok=True)
            try:
                cur = json.load(open(f, encoding='utf-8')) if os.path.exists(f) else {}
            except ValueError:
                return None, 'its .claude/settings.local.json is not valid JSON; fix that first'
            self.ensure_hooks(cur)
            json.dump(cur, open(f, 'w', encoding='utf-8'), indent=2)
            adapters.run_all(self.adapter_dirs, 'install', folder)
            ex = os.path.join(folder, '.git', 'info', 'exclude')
            if os.path.isdir(os.path.dirname(ex)):
                have = open(ex, encoding='utf-8').read() if os.path.exists(ex) else ''
                if '.claude/settings.local.json' not in have:
                    open(ex, 'a', encoding='utf-8').write(('' if not have or have.endswith('\n') else '\n')
                                                          + '.claude/settings.local.json\n')
        cfg = self.cfg()
        lst = cfg.setdefault('folders', [])
        if not any(os.path.normcase(x) == os.path.normcase(folder) for x in lst):
            lst.append(folder)
        roots = cfg.setdefault('file_roots', list(self.hub.chat.file_roots))     # (its pictures / .md show in chat)
        if not any(os.path.normcase(os.path.commonpath([folder, r])) == os.path.normcase(os.path.abspath(r))
                   for r in roots if os.path.splitdrive(r)[0].lower() == os.path.splitdrive(folder)[0].lower()):
            roots.append(folder)
        orch = getattr(self.hub, 'orch', None)                 # (plus what the hub itself adds: the skills folder)
        self.hub.chat.file_roots = roots + [x for x in (orch.extra_roots if orch else []) if x not in roots]
        self.save(cfg)
        return folder, None

    def remove(self, folder):
        folder = os.path.abspath(folder)
        f = os.path.join(folder, '.claude', 'settings.local.json')
        adapters.run_all(self.adapter_dirs, 'remove', folder)
        try:
            cur = json.load(open(f, encoding='utf-8'))
            for ev, arg, *_ in EVENTS + EXTRA:
                groups = [g for g in cur.get('hooks', {}).get(ev, [])
                          if not any(is_hook(h.get('command'), arg) for h in g.get('hooks', []))]
                if groups:
                    cur['hooks'][ev] = groups
                else:
                    cur.get('hooks', {}).pop(ev, None)
            if not cur.get('hooks'):
                cur.pop('hooks', None)
            if cur:
                json.dump(cur, open(f, 'w', encoding='utf-8'), indent=2)
            else:
                os.remove(f)
        except (OSError, ValueError):
            pass
        cfg = self.cfg()
        cfg['folders'] = [x for x in cfg.get('folders', []) if os.path.normcase(x) != os.path.normcase(folder)]
        self.save(cfg)
        return not self.state(folder)

    def folder_of(self, cwd):
        """the folder (of the ones added) that a session works in, or None"""
        c, best = os.path.normcase(os.path.abspath(cwd)), None
        for f in [self.root] + self.cfg().get('folders', []):
            k = os.path.normcase(os.path.abspath(f))
            if (c == k or c.startswith(k.rstrip('\\/') + os.sep)) and (best is None or len(k) > len(best[0])):
                best = (k, f)
        return best[1] if best else None

    def model_of(self, folder):
        """the model new Claude Code sessions in a folder start with (`model` in its .claude/settings.local.json)"""
        try:
            return json.load(open(os.path.join(folder, '.claude', 'settings.local.json'), encoding='utf-8')).get('model')
        except (OSError, ValueError, AttributeError):
            return None

    def set_model(self, folder, model):
        folder = os.path.abspath(str(folder or ''))
        if not os.path.isdir(folder):
            return 'not a folder: %s' % folder
        model = str(model or '').strip()
        if model and not re.fullmatch(r'[A-Za-z0-9._\-\[\]]{2,60}', model):
            return 'not a model name: %s' % model
        f = os.path.join(folder, '.claude', 'settings.local.json')
        try:
            cur = json.load(open(f, encoding='utf-8')) if os.path.exists(f) else {}
        except ValueError:
            return 'its .claude/settings.local.json is not valid JSON; fix that first'
        if model:
            cur['model'] = model
        else:
            cur.pop('model', None)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        json.dump(cur, open(f, 'w', encoding='utf-8'), indent=2)
        return None

    def listing(self):
        now = time.time()
        seen = {}                             # folder name -> sessions seen there lately
        for label, last in self.hub.db.execute('SELECT label, last FROM sessions WHERE last > ?', (now - 7 * 86400,)):
            seen.setdefault(label.split('/')[0].lower(), []).append(last)
        cfg, out, done = self.cfg(), [], set()
        for folder in ([] if os.environ.get('ROOSTRY_EXE') else [self.root]) + cfg.get('folders', []):
            key = os.path.normcase(os.path.abspath(folder))
            if key in done:
                continue
            done.add(key)
            out.append({'path': folder, 'name': os.path.basename(folder), 'exists': os.path.isdir(folder),
                        'hooks': self.state(folder), 'home': key == os.path.normcase(self.root),
                        'committed': self.has_hooks(os.path.join(folder, '.claude', 'settings.json'))})
        return out

    # -- agents that are not Claude Code: they join over MCP (hub/mcp_server.py) or with the command-line tool -----
    def apps(self):
        """programs with an MCP config file the hub knows how to write: (id, name, config file, format, usual name)"""
        home, roam = os.path.expanduser('~'), os.environ.get('APPDATA') or ''
        return [('antigravity', 'Antigravity (Gemini)', os.path.join(home, '.gemini', 'config', 'mcp_config.json'), 'json', 'gemini'),
                ('codex', 'OpenAI Codex CLI (GPT)', os.path.join(home, '.codex', 'config.toml'), 'toml', 'gpt'),
                ('cursor', 'Cursor', os.path.join(home, '.cursor', 'mcp.json'), 'json', 'cursor'),
                ('windsurf', 'Windsurf', os.path.join(home, '.codeium', 'windsurf', 'mcp_config.json'), 'json', 'windsurf'),
                ('claude-desktop', 'Claude Desktop', os.path.join(roam, 'Claude', 'claude_desktop_config.json'), 'json', 'claude-desktop'),
                # (2026-12-03, from their docs; none installed on the dev PC, so not tried)
                ('opencode', 'OpenCode', self.opencode_config(home), 'opencode', 'opencode'),
                ('cline', 'Cline (VS Code)', os.path.join(roam or os.path.join(home, '.config'), 'Code', 'User', 'globalStorage',
                                                           'saoudrizwan.claude-dev', 'settings', 'cline_mcp_settings.json'), 'json', 'cline'),
                ('continue', 'Continue', os.path.join(home, '.continue', 'config.yaml'), 'yaml', 'continue')]

    @staticmethod
    def opencode_config(home):
        """OpenCode reads opencode.json or opencode.jsonc (its desktop app makes the .jsonc): the one that exists"""
        p = os.path.join(home, '.config', 'opencode', 'opencode.json')
        return p + 'c' if not os.path.exists(p) and os.path.exists(p + 'c') else p

    def cli_cmd(self):
        """how an agent runs the chat command: the build itself, or python and the script"""
        if os.environ.get('ROOSTRY_EXE'):
            return '"%s" hub' % os.environ['ROOSTRY_EXE'].replace(os.sep, '/')
        return 'python ' + os.path.join(self.root, 'tools', 'hub.py').replace(os.sep, '/')

    def mcp_entry(self, name):
        if os.environ.get('ROOSTRY_EXE'):
            return {'command': os.environ['ROOSTRY_EXE'].replace(os.sep, '/'), 'args': ['mcp'], 'env': {'HUB_AGENT': name}}
        py = sys.executable.replace('pythonw.exe', 'python.exe').replace(os.sep, '/')
        return {'command': py, 'args': [os.path.join(self.root, 'hub', 'mcp_server.py').replace(os.sep, '/')],
                'env': {'HUB_AGENT': name}}

    def connect_info(self):
        apps = []
        for aid, title, path, fmt, usual in self.apps():
            here, name = os.path.isdir(os.path.dirname(path)), ''
            try:
                text = open(path, encoding='utf-8').read() if os.path.exists(path) else ''
            except OSError:
                text = ''
            name, entry = entry_in(fmt, text)
            apps.append({'id': aid, 'name': title, 'path': path, 'found': here, 'agent': name, 'usual': usual,
                         'old_entry': entry if entry and entry != ENTRY else '', 'wake': self.wake_info(aid),
                         'soon': not any(os.path.basename(s['_dir']) == aid for s in adapters.load(self.adapter_dirs))})
            #  (soon: no adapter and never tried with Roostry - shown greyed out, "coming soon"; the user, 2026-12-04)
        e = self.mcp_entry('NAME')
        return {'apps': apps, 'adapters': self.adapters_info(), 'entry': e, 'entry_name': ENTRY, 'cli': os.path.join(self.root, 'tools', 'hub.py').replace(os.sep, '/'), 'cli_cmd': self.cli_cmd(),
                'python': e['command']}

    def wake_info(self, aid):
        """what a ping does to this program's agents when they are not listening, from its adapter
        (adapters/<aid>/adapter.json) and the user's yes for unattended wakes: one line for the Connect tab"""
        spec = next((s for s in adapters.load(self.adapter_dirs) if os.path.basename(s['_dir']) == aid), None)
        if not spec:
            return 'Not woken: a notification.'
        return self.wake_text(spec, self.cfg())

    def wake_text(self, spec, cfg):
        if not adapters.allowed(spec, cfg):
            return 'Switched off: a notification instead.'
        can = adapters.can(spec, cfg)
        if spec.get('kind') == 'pull':
            waker = getattr(getattr(self.hub, 'chat', None), 'waker', None)
            on = bool(waker and waker.subs.get(spec['harness']))
            what = 'Open or closed: woken through its helper.' if 'wake_closed' in can else 'Open: woken through its helper.'
            return what + (' Helper connected now.' if on else ' Helper not running: a notification until you start it.')
        if 'arm' in can:
            return 'Open: woken by itself. Closed: ' + ('resumed in the background.' if 'wake_closed' in can else
                                                      'a notification.' if 'open_prefilled' not in can else
                                                      'a notification with a link to open it.')
        if 'wake_closed' in can and 'wake_open' not in can and 'open' in can:
            return 'Closed: woken by its adapter. Open in its app: a notification that opens it there.'
        if 'wake_closed' in can:
            return 'Open or closed: woken by its adapter.'
        if 'wake_open' in can:
            return 'Open: woken by its adapter. Closed: a notification.'
        if 'open_prefilled' in can:
            return 'Not woken: a notification that opens a new chat with a line filled in.'
        if 'open' in can:
            return 'Not woken: a notification that opens the conversation.'
        return 'Not woken: a notification.'

    def adapters_info(self):
        """every adapter for the Connect tab: what a ping does, its switch for unattended wakes, its setup steps"""
        cfg, out = self.cfg(), []
        for spec in adapters.load(self.adapter_dirs):
            u, x = spec.get('unattended'), spec.get('experimental')
            steps = spec.get('setup') or []
            out.append({'harness': spec['harness'], 'title': spec.get('title') or spec['harness'],
                        'wake': self.wake_text(spec, cfg),
                        'setup': [self.fill(t, spec) for t in ([steps] if isinstance(steps, str) else steps)],
                        'check': self.fill(spec.get('check') or '', spec),
                        'unattended': None if not u else {'on': adapters.yes(spec, cfg), 'all': u is True,
                                                          'what': [] if u is True else list(u)},
                        'experimental': x is True,
                        'experimental_switch': x is True or bool(isinstance(x, list) and isinstance(u, list)
                                                                 and set(x) & set(u))})
        return sorted(out, key=lambda a: a['title'].lower())

    def fill(self, text, spec):
        py = ('"%s" run' % os.environ['ROOSTRY_EXE'].replace(os.sep, '/')) if os.environ.get('ROOSTRY_EXE') else 'python'
        return str(text).replace('{python}', py).replace('{dir}', spec['_dir'].replace(os.sep, '/'))

    def set_unattended(self, harness, on):
        """the per-app switch: the user's yes (or no) for waking that app's conversations with nobody watching"""
        if not any(s['harness'] == harness and s.get('unattended') for s in adapters.load(self.adapter_dirs)):
            return 'no adapter with unattended wakes for %r' % harness
        cfg = self.cfg()
        if not cfg and os.path.exists(self.cfg_path):
            return 'config.json could not be read; nothing changed'
        cur = [h for h in (cfg.get('wake_unattended') or []) if h != harness]
        cfg['wake_unattended'] = cur + ([harness] if on else [])
        self.save(cfg)
        return ''

    def connect_install(self, aid, name):
        name = re.sub(r'[^A-Za-z0-9_.\-]', '-', str(name or '').strip())[:32]
        app = next((a for a in self.apps() if a[0] == aid), None)
        if not app or len(name) < 2:
            return 'give the agent a name (letters, digits, - _ .)'
        _, title, path, fmt, _ = app
        if not os.path.isdir(os.path.dirname(path)):
            return '%s is not installed here (no %s)' % (title, os.path.dirname(path))
        text = open(path, encoding='utf-8').read() if os.path.exists(path) else ''
        if text and not os.path.exists(path + '.bak-hub'):
            open(path + '.bak-hub', 'w', encoding='utf-8').write(text)
        e = self.mcp_entry(name)
        if fmt == 'json':
            try:
                d = json.loads(text) if text.strip() else {}
            except ValueError:
                return 'its config file is not valid JSON; fix that first'
            servers = d.setdefault('mcpServers', {})
            for old in OLD_ENTRIES:
                servers.pop(old, None)
            servers[ENTRY] = e
            json.dump(d, open(path, 'w', encoding='utf-8'), indent=2)
        elif fmt == 'opencode':                                # (mcp.servers.<name>: type local, command as a list)
            try:
                d = json.loads(text) if text.strip() else {'$schema': 'https://opencode.ai/config.json'}
            except ValueError:
                return 'its config file has comments (JSONC); add the entry by hand (the block below)'
            servers = d.setdefault('mcp', {}).setdefault('servers', {})
            for old in OLD_ENTRIES:
                servers.pop(old, None)
            servers[ENTRY] = {'type': 'local', 'command': [e['command']] + e['args'], 'environment': e['env']}
            json.dump(d, open(path, 'w', encoding='utf-8'), indent=2)
        elif fmt == 'yaml':
            open(path, 'w', encoding='utf-8').write(yaml_with_hub(text, e))
        else:
            block = '[mcp_servers.%s]\ncommand = "%s"\nargs = ["%s"]\nenv = { HUB_AGENT = "%s" }\n' % (
                ENTRY, e['command'], e['args'][0], name)
            for nm in (ENTRY,) + OLD_ENTRIES:
                text = re.sub(r'\[mcp_servers\.%s\]\n(?:(?!\[).*\n?)*' % nm, '', text)
            text = text.rstrip('\n')
            open(path, 'w', encoding='utf-8').write((text + '\n\n' if text else '') + block)
        return None

    def routes(self):
        def guard(req):
            return req.headers.get('X-Hub') == '1'

        async def connect_get(_):
            return web.json_response(self.connect_info(), headers={'Cache-Control': 'no-store'})

        async def connect_set(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            err = self.connect_install(b.get('app'), b.get('name'))
            return web.json_response({'ok': not err, 'error': err})

        async def wake_set(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            err = self.set_unattended(str(b.get('harness') or ''), bool(b.get('on')))
            return web.json_response({'ok': not err, 'error': err})

        async def get(_):
            return web.json_response({'folders': self.listing()}, headers={'Cache-Control': 'no-store'})

        async def look(req):                                    # (admins only: the middleware keeps others out)
            return web.json_response(browse(req.query.get('path')), headers={'Cache-Control': 'no-store'})

        async def add(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            folder, err = self.add((await req.json()).get('path') or '')
            return web.json_response({'ok': not err, 'error': err, 'path': folder})

        async def remove(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            return web.json_response({'ok': self.remove((await req.json()).get('path') or '')})

        async def model(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            err = self.set_model(b.get('path'), b.get('model'))
            return web.json_response({'ok': not err, 'error': err})

        async def settings_get(_):
            return web.json_response(self.ui())

        async def settings_set(req):
            if not guard(req):
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            cfg = self.cfg()
            t = OLD_THEMES.get(b.get('theme'), b.get('theme'))
            cfg['ui'] = {'theme': t if t in THEMES else 'pine',
                         'fs': max(0.8, min(1.6, float(b.get('fs') or 1)))}
            self.save(cfg)
            self._ui = cfg['ui']
            return web.json_response({'ok': True})

        return [web.get('/api/folders', get), web.get('/api/folders/browse', look), web.post('/api/folders/add', add),
                web.post('/api/folders/remove', remove), web.get('/api/settings', settings_get),
                web.post('/api/settings', settings_set), web.get('/api/connect', connect_get),
                web.post('/api/connect/install', connect_set), web.post('/api/connect/wake', wake_set),
                web.post('/api/folders/model', model)]
