"""Roostry adapter for Claude Code (CLI and the VS Code extension). The contract: ../ADAPTERS.md.

    adapter.py wake               one wake request on stdin -> one answer line
    adapter.py install <folder>   arm: the rewake hook in the folder's .claude/settings.local.json, and the status
                                  line that reports the plan's limits (only where no status line is set; idempotent)
    adapter.py remove <folder>    take them out again
    adapter.py usage              how much of the plan's limits is used, from what the status line last saw
    adapter.py statusline         the status line command (Claude Code runs it, with the session's state on stdin)

usage: the status line's input is the one documented place with the plan's limits: rate_limits.five_hour /
seven_day {used_percentage, resets_at} (code.claude.com/docs/en/statusline; Pro, Max and Ultra plans, after the
session's first reply). The status line command keeps the last figures in Roostry's data folder and shows them;
`usage` reads them back. No credentials are read.

arm: an asyncRewake Stop hook runs `hub.py listen --rewake` at every turn end; a ping makes it exit 2 with the pings
on stderr, which starts the idle session's next turn (Claude Code docs: hooks reference, asyncRewake). Open sessions
are woken that way and never reach `wake`. SessionStart is not used: such a hook held the session's start until it
ended on Claude Code 2.0.50.
wake_closed (only with the user's yes: config.json "wake_unattended": ["claude-code"], the Connect tab's switch): a
closed session is resumed in the background, `claude -p --resume <id> "<one fixed line>"` (the message itself is never
the prompt), in the folder its transcript names, with that folder's own permission settings plus one addition:
--allowedTools for Roostry's own chat commands only (`hub.py inbox / read / say / dm`), so it can read and answer.
Nothing else is allowed beyond the folder's rules, and no permission mode or skip flag is ever passed: what needs
approval is refused, as nobody is there to give it. (The VS Code panel's permission mode, which open sessions may
run in, is not part of the folder's settings and does not apply.) Not when the session is running (its
~/.claude/sessions/<pid>.json with a live pid: resuming it would split it) or wrote its transcript in the last 30 s.
The binary: ROOSTRY_CLAUDE, else the newest VS Code extension's own, else `claude` on PATH. The resumed turn gets
ROOSTRY_NO_REWAKE=1, so its rewake hook does not arm and the background process ends with the turn.
open_session: a session that is running (a live pid in ~/.claude/sessions) gets nothing from `wake`: an idle one
has its rewake listener and never reaches here, a busy one gets the pings from its Stop hook at the end of the turn.
open_prefilled: a closed session with the switch off (or when a resume is refused) `wake` answers with the documented link that opens the session
in VS Code with a message filled in, not sent (vscode://anthropic.claude-code/open?session=<id>&prompt=<text>); the
hub's notification offers it as a button.
ROOSTRY_ADAPTER_DRY=1: checks everything but starts nothing.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
DRY = os.environ.get('ROOSTRY_ADAPTER_DRY') == '1'
MARK = 'listen --rewake'
LINE_MARK = 'adapter.py" statusline'
STATE = os.path.join(os.environ.get('LOCALAPPDATA') or os.environ.get('XDG_DATA_HOME') or
                     os.path.join(os.path.expanduser('~'), '.local', 'share'),
                     'Roostry' if os.name == 'nt' else 'roostry', 'usage', 'claude-code.json')
WINDOWS = (('five_hour', '5-hour limit'), ('seven_day', 'weekly limit'))


def hub_cmd():
    """how the resumed session runs Roostry's chat command (the same text its allow rules name)"""
    if os.environ.get('ROOSTRY_EXE'):
        return '"%s" hub' % os.environ['ROOSTRY_EXE'].replace(os.sep, '/')
    cli = os.environ.get('ROOSTRY_HUB_CLI') or os.path.join(HERE, '..', '..', 'tools', 'hub.py')
    return 'python "%s"' % os.path.abspath(cli).replace(os.sep, '/')


def resume_line():
    c = hub_cmd()
    return ('Roostry woke this session in the background: new messages wait for you in Roostry. Read them with '
            'exactly `%s inbox` and answer where an answer is due with exactly `%s say <room> "..."` (or `%s dm '
            '<name> "..."`). Nobody is watching this turn, so nothing can be approved: do what the messages ask using only '
            'commands the settings of this folder already allow without approval (a scheduled task names them), in the '
            'foreground with a timeout long enough for them (up to 10 minutes; a background command ends with this '
            'turn). Do not try anything that would need approval; say in the room what you would have done instead. '
            'Then report in the room and stop.' % (c, c, c))   # (it said "do not start other work" before, so a
    #  scheduled task whose commands the folder allows still did nothing - Ami, wake #43)


def allowed_rules():
    """the one addition to the folder's own permissions for the resumed turn: Roostry's own chat commands"""
    c = hub_cmd()
    return ['Bash(%s inbox)' % c, 'Bash(%s inbox *)' % c, 'Bash(%s read *)' % c, 'Bash(%s say *)' % c,
            'Bash(%s dm *)' % c]


def pid_alive(pid):
    if os.name == 'nt':
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259                  # (STILL_ACTIVE)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def claude_home():
    return os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(os.path.expanduser('~'), '.claude')


def session_open(sid):
    """is the session running somewhere? (Claude Code keeps ~/.claude/sessions/<pid>.json per running session)"""
    for f in glob.glob(os.path.join(claude_home(), 'sessions', '*.json')):
        try:
            d = json.load(open(f, encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if d.get('sessionId') == sid and d.get('pid') and pid_alive(d['pid']):
            return True
    return False


def transcript(sid, want='cwd'):
    """the session's transcript and the folder it ran in (its own record, not what the hub last heard); want=
    'entrypoint': what it ran in instead ('claude-vscode', 'claude-desktop' for the Claude app's Code tab, 'cli' ...:
    every transcript line carries it, seen with Claude Code 2.1.335)"""
    for f in glob.glob(os.path.join(claude_home(), 'projects', '*', sid + '.jsonl')):
        val = ''
        try:
            for line in open(f, encoding='utf-8', errors='replace'):
                if '"%s"' % want in line:
                    try:
                        val = json.loads(line).get(want) or val
                    except ValueError:
                        pass
        except OSError:
            continue
        return f, val
    return None, ''


def claude_bin():
    """ROOSTRY_CLAUDE, else the newest VS Code extension's own binary (the version the user's sessions run on), else
    `claude` on PATH"""
    if os.environ.get('ROOSTRY_CLAUDE'):
        return os.environ['ROOSTRY_CLAUDE']
    exe = 'claude.exe' if os.name == 'nt' else 'claude'
    found = glob.glob(os.path.join(os.path.expanduser('~'), '.vscode', 'extensions', 'anthropic.claude-code-*',
                                   'resources', 'native-binary', exe))

    def version(p):
        m = re.search(r'anthropic\.claude-code-(\d+)\.(\d+)\.(\d+)', p)
        return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)
    if found:
        return max(found, key=version)
    return shutil.which('claude')


def resume(sid):
    """wake_closed: resume the closed session in the background with the fixed line (never the message itself), in
    its own folder, with that folder's own permission settings (no permission flags). Its rewake hook is told not to
    arm (ROOSTRY_NO_REWAKE): a background turn must end, not wait for pings."""
    if session_open(sid):
        return {'ok': False, 'error': 'the session is open: not resumed (it would split); its own hook wakes it'}
    f, cwd = transcript(sid)
    if not f:
        return {'ok': False, 'error': 'no transcript for session %s' % sid}
    if time.time() - os.path.getmtime(f) < 30:
        return {'ok': False, 'error': 'the session wrote its transcript seconds ago: not resumed'}
    if not cwd or not os.path.isdir(cwd):
        return {'ok': False, 'error': 'the session\'s folder is gone: %r' % cwd}
    exe = claude_bin()
    if not exe:
        return {'ok': False, 'error': 'no claude command found'}
    if DRY:
        return {'ok': True, 'mode': 'wake_closed'}
    log = open(os.environ['ROOSTRY_RESUME_LOG'], 'ab') if os.environ.get('ROOSTRY_RESUME_LOG') else subprocess.DEVNULL
    kw = {'cwd': cwd, 'stdin': subprocess.DEVNULL, 'stdout': log, 'stderr': log,
          'env': dict(os.environ, ROOSTRY_NO_REWAKE='1')}
    if os.name == 'nt':
        kw['creationflags'] = 0x08000000 | 0x00000200            # (no window, its own process group)
    else:
        kw['start_new_session'] = True
    subprocess.Popen([exe, '-p', resume_line(), '--resume', sid, '--allowedTools'] + allowed_rules(), **kw)
    return {'ok': True, 'mode': 'wake_closed'}


LINK = {'ok': True, 'mode': 'open_prefilled', 'open_label': 'Open a chat in VS Code',
        'open_hint': ("Fills in a line, never sends it. Only in a window of that session's folder is it that session; "
                      "elsewhere it is a new chat. VS Code asks once before opening links.")}
DESKTOP_LINK = {'ok': True, 'mode': 'open_prefilled', 'open_label': 'Open a new Code session in Claude',
                'open_hint': ("A session of the Claude app's Code tab: the app cannot reopen it by link, so this opens a "
                              "new one in its folder (the app asks to confirm the folder), with a line filled in, not sent.")}


def desktop_link(req, sid):
    """the Claude app's documented link for a new Code session (claude://code/new?q=&folder=: support.claude.com
    article 14729294); there is none that opens a session by id, so the line says whose messages to read and where"""
    _, cwd = transcript(sid)
    who = req.get('sender') or 'someone'
    name = req.get('name') or '?'
    q = ('Roostry: @%s (a session in this folder that is closed now) has new messages from %s in #%s. You continue for '
         'it: read them with `%s read %s` and answer there; when Roostry asks for your name, take %s-2.'
         % (name, 'the user' if who == 'user' else '@' + who, req.get('room') or '?', hub_cmd(),
            req.get('room') or 'general', name))   # (a Claude Code agent is its session: a new session is a new agent,
    #  and pings to the old name still go to the old session, so it does not pose as it - Ami's test, 12:39)
    args = {'q': q[:13000]}
    if cwd:
        args['folder'] = cwd
    return dict(DESKTOP_LINK, open='claude://code/new?' + urllib.parse.urlencode(args, quote_via=urllib.parse.quote))


def wake():
    req = json.loads(sys.stdin.read() or '{}')
    sid = str(req.get('session') or '')
    if not sid:
        return {'ok': False, 'error': 'no Claude Code session id in the request'}
    who = req.get('sender') or 'someone'
    who = 'the user' if who == 'user' else '@' + who
    prompt = ('New messages for you in Roostry (%s in #%s). Read your hub inbox and answer them.'
              % (who, req.get('room') or '?'))
    link = 'vscode://anthropic.claude-code/open?' + urllib.parse.urlencode({'session': sid, 'prompt': prompt},
                                                                            quote_via=urllib.parse.quote)
    if session_open(sid):                                      # (open and busy: its Stop hook hands it the pings at the
        return {'ok': True, 'mode': 'open_session'}            #  end of this turn - no link, no notification)
    fallback = (desktop_link(req, sid) if transcript(sid, 'entrypoint')[1] == 'claude-desktop'   # (the Claude app's
                else dict(LINK, open=link))                    #  Code tab, not VS Code: its own link)
    if os.environ.get('ROOSTRY_UNATTENDED') == '1':
        res = (resume(sid) if re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', sid)
               else {'ok': False, 'error': 'not a Claude Code session id: %r' % sid[:40]})
        if res.get('ok'):
            return res
        return dict(fallback, note=res.get('error'))
    return fallback


def me_command(arg):
    if os.environ.get('ROOSTRY_EXE'):
        return '"%s" run "%s" %s' % (os.environ['ROOSTRY_EXE'].replace(os.sep, '/'),
                                     os.path.join(HERE, 'adapter.py').replace(os.sep, '/'), arg)
    return 'python "%s" %s' % (os.path.join(HERE, 'adapter.py').replace(os.sep, '/'), arg)


def statusline():
    """Claude Code's status line: keep the plan's limits for `usage`, and show them"""
    try:
        d = json.loads(sys.stdin.read() or '{}')
    except ValueError:
        d = {}
    rl = d.get('rate_limits') or {}
    shown = []
    try:                                                       # (that it ran at all, with or without limits)
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        json.dump({'as_of': time.time(), 'rate_limits': bool(rl)}, open(STATE.replace('.json', '-seen.json'), 'w'))
    except OSError:
        pass
    if any(isinstance(rl.get(k), dict) for k, _ in WINDOWS):
        try:
            os.makedirs(os.path.dirname(STATE), exist_ok=True)
            tmp = STATE + '.tmp'
            json.dump({'rate_limits': {k: rl[k] for k, _ in WINDOWS if isinstance(rl.get(k), dict)}, 'as_of': time.time()},
                      open(tmp, 'w', encoding='utf-8'))
            os.replace(tmp, STATE)
        except OSError:
            pass
        for k, label in (('five_hour', '5h'), ('seven_day', 'week')):
            w = rl.get(k)
            if isinstance(w, dict) and w.get('used_percentage') is not None:
                shown.append('%s %d%%' % (label, round(w['used_percentage'])))
    model = ((d.get('model') or {}).get('display_name') or '') if isinstance(d.get('model'), dict) else ''
    return ' | '.join([x for x in [model, ' · '.join(shown)] if x])


MONTHS = {m: i for i, m in enumerate(('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov',
                                       'dec'), 1)}


def reset_time(text):
    """'Dec 4, 9am (America/Halifax)' -> a timestamp (None if it cannot be read: the text is shown instead)"""
    m = re.match(r'([A-Za-z]{3})[a-z]*\s+(\d{1,2}),?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([^)]+)\)', text.strip(), re.I)
    if not m:
        return None
    try:
        import datetime
        from zoneinfo import ZoneInfo
        mon, day, hour, minute = MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3)) % 12, int(m.group(4) or 0)
        hour += 12 if m.group(5).lower() == 'pm' else 0
        tz = ZoneInfo(m.group(6))
        now = datetime.datetime.now(tz)
        t = datetime.datetime(now.year, mon, day, hour, minute, tzinfo=tz)
        if t < now - datetime.timedelta(days=2):                # (a reset early next year)
            t = t.replace(year=now.year + 1)
        return t.timestamp()
    except Exception:
        return None


def usage_now():
    """Claude Code's own /usage, run in print mode: it answers from the account's usage without a model turn
    (num_turns 0, cost 0 - checked on every run; seen on 2.1.335). In an empty folder, without saving a session."""
    import tempfile
    exe = claude_bin()
    if not exe:
        return None
    cwd = tempfile.mkdtemp(prefix='roostry-usage-')
    try:
        r = subprocess.run([exe, '-p', '/usage', '--output-format', 'json', '--no-session-persistence', '--model',
                            'haiku'], cwd=cwd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=60, env=dict(os.environ, ROOSTRY_NO_REWAKE='1'),
                           **({'creationflags': 0x08000000} if os.name == 'nt' else {}))
        d = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:
        return {'ok': False, 'error': 'claude -p /usage did not answer (%s)' % type(e).__name__}
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    raw = str(d.get('result') or '')
    if d.get('num_turns') or d.get('total_cost_usd'):
        return {'ok': False, 'error': 'this Claude Code answered /usage with a model turn, so it is not used', 'raw': raw}
    plans = []
    for line in raw.splitlines():
        m = re.match(r'\s*(Current [^:]+):\s*(\d+(?:\.\d+)?)\s*% used(?:\s*\W+\s*resets\s+(.+))?\s*$', line)
        if m:
            text = (m.group(3) or '').strip()
            name = m.group(1).replace('Current ', '')
            name = '5-hour session' if name == 'session' else name[:1].upper() + name[1:]
            plans.append({'name': name, 'used_pct': float(m.group(2)),
                          'resets_at': reset_time(text) if text else None, 'resets_text': text or None})
    if not plans:
        return {'ok': False, 'error': 'claude -p /usage printed no plan limits (an API key, not a subscription?)',
                'raw': raw}
    return {'ok': True, 'plans': plans, 'as_of': time.time(), 'source': 'claude -p /usage (no model turn)', 'raw': raw}


def usage():
    now_ = usage_now()
    if now_ and now_.get('ok'):
        return now_
    try:
        st = json.load(open(STATE, encoding='utf-8'))
    except (OSError, ValueError):
        try:
            json.load(open(STATE.replace('.json', '-seen.json'), encoding='utf-8'))
            return {'ok': False, 'error': 'Roostry\'s status line runs, but Claude Code gave it no plan limits (they come '
                    'only on Pro, Max and Ultra plans, after a session\'s first reply)'}
        except (OSError, ValueError):
            return now_ or {'ok': False, 'error': "no claude command found, and no Claude Code session has run "
                            "Roostry's status line yet (a terminal session does)"}
    now, plans = time.time(), []
    for k, label in WINDOWS:
        w = st.get('rate_limits', {}).get(k)
        if isinstance(w, dict) and (not w.get('resets_at') or w['resets_at'] > now):   # (a window past its reset is gone)
            plans.append({'name': label, 'used_pct': w.get('used_percentage'), 'resets_at': w.get('resets_at')})
    if not plans:
        return {'ok': False, 'error': 'the last figures are from before the limits reset; they come back with the next '
                'reply in any session', 'as_of': st.get('as_of')}
    return {'ok': True, 'plans': plans, 'as_of': st.get('as_of'),
            'source': "Claude Code's status line (rate_limits), at a session's last reply"}


def hook_command():
    exe = os.environ.get('ROOSTRY_EXE')                        # (a build: its own command)
    if exe:
        return '"%s" hub listen --rewake --minutes 1400' % exe.replace(os.sep, '/')
    hub = os.path.join(os.path.dirname(os.path.dirname(HERE)), 'tools', 'hub.py')
    return 'python "%s" listen --rewake --minutes 1400' % hub.replace(os.sep, '/')


def settings(folder):
    f = os.path.join(folder, '.claude', 'settings.local.json')
    try:
        return f, (json.load(open(f, encoding='utf-8')) if os.path.exists(f) else {})
    except ValueError:
        return f, None


def strip(cur):
    stop = cur.get('hooks', {}).get('Stop', [])
    for g in stop:
        g['hooks'] = [h for h in g.get('hooks', []) if MARK not in (h.get('command') or '')]
    stop[:] = [g for g in stop if g.get('hooks')]


def install(folder):
    f, cur = settings(folder)
    if cur is None:
        return {'ok': False, 'error': f + ' is not valid JSON'}
    changed = False
    want = {'type': 'command', 'command': hook_command(), 'asyncRewake': True, 'timeout': 86400}
    have = [h for g in cur.get('hooks', {}).get('Stop', []) for h in g.get('hooks', []) if MARK in (h.get('command') or '')]
    if have != [want]:
        strip(cur)
        cur.setdefault('hooks', {}).setdefault('Stop', []).append({'hooks': [want]})
        changed = True
    line = {'type': 'command', 'command': me_command('statusline')}
    sl = cur.get('statusLine')
    if not sl or (LINE_MARK in (sl.get('command') or '') and sl != line):    # (never over the user's own)
        cur['statusLine'] = line
        changed = True
    if changed:
        os.makedirs(os.path.dirname(f), exist_ok=True)
        json.dump(cur, open(f, 'w', encoding='utf-8'), indent=2)
    return {'ok': True, 'changed': changed}


def remove(folder):
    f, cur = settings(folder)
    if not cur:
        return {'ok': True, 'changed': False}
    strip(cur)
    if LINE_MARK in ((cur.get('statusLine') or {}).get('command') or ''):
        cur.pop('statusLine')
    cur.setdefault('hooks', {})
    if not cur['hooks'].get('Stop'):
        cur['hooks'].pop('Stop', None)
    if not cur.get('hooks'):
        cur.pop('hooks', None)
    if cur:
        json.dump(cur, open(f, 'w', encoding='utf-8'), indent=2)
    else:
        os.remove(f)
    return {'ok': True, 'changed': True}


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['statusline']:
        sys.stdout.reconfigure(encoding='utf-8')               # (Claude Code reads it as UTF-8; Windows would write cp1252)
        print(statusline())
        sys.exit(0)
    res = (wake() if a[:1] == ['wake'] else usage() if a[:1] == ['usage'] else install(a[1]) if a[:1] == ['install'] and len(a) > 1
           else remove(a[1]) if a[:1] == ['remove'] and len(a) > 1 else {'ok': False, 'error': 'usage: wake | install <folder> | remove <folder>'})
    print(json.dumps(res))
    sys.exit(0 if res.get('ok') else 1)
