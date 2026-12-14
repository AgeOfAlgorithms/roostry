"""Roostry adapter for Antigravity (MCP client name: antigravity-client). The contract: ../ADAPTERS.md.

    adapter.py listen           pull: the bridge. Antigravity has to start it (see below); it takes the wake requests
                                from Roostry and wakes each conversation with `agentapi send-message`
    adapter.py plugin <dest>    write the plugin that hosts the bridge as a sidecar into <dest>/roostry-wake/
                                (dest: ~/.gemini/config/plugins). Changes nothing else: Antigravity's config.json is
                                the user's to change (the lines to add are printed)
    adapter.py unplugin <dest>  take that plugin folder out again
    adapter.py working          {"sessions": [ids]} on stdin -> which of these conversations are in a turn right now
    adapter.py usage            the Gemini plan's quota, from what Roostry's status line in the Antigravity CLI last saw
    adapter.py statusline       that status line command (the Antigravity CLI runs it with its state on stdin)
    adapter.py statusline-install | statusline-remove   put it into / take it out of ~/.gemini/antigravity-cli/
                                settings.json (only with the user's yes: another app's own settings; never over a
                                status line the user set)

usage: the Antigravity CLI hands its status line a `quota` object keyed by bucket ({remaining_fraction | remaining_amount,
reset_time, reset_in_seconds, disabled}) - https://antigravity.google/docs/cli/statusline. The status line keeps the
buckets (nothing else: the feed also has the account's email) in Roostry's data folder. The quota is the account's, so
it is the same for the Antigravity app, but only a CLI session reports it.

How to start the bridge. `agentapi` only works in a process Antigravity started (it needs the connection Antigravity
puts in that process's environment; this adapter never looks for it anywhere else). Two ways:
  1. plugin sidecar: `adapter.py plugin <dest>`, then enable the sidecar "roostry-wake/bridge" in Antigravity
     (config.json: "sidecars": {"roostry-wake/bridge": {"enabled": true}}) and restart Antigravity. Documented for the
     Antigravity App only.
  2. bridge conversation: in any Antigravity conversation, run this as a background command:
         python <this file> listen
     It wakes every other conversation, for as long as that process runs.

working: Antigravity keeps each conversation in a file of its own (~/.gemini/antigravity/conversations/<id>.db, the
IDE's in ~/.gemini/antigravity-ide/conversations) and writes to it all through a turn: seen 2026-12-13 on a busy
conversation, a change at least every 30 s, none on idle ones. So a conversation whose file changed in the last
WORK_SECS counts as in a turn. Only the files' change times are read, never what is in them. It lags: the ring stays
up to WORK_SECS after a turn ends, and goes out during one step that writes nothing for longer than that.

A wake is one fixed line ("New messages for you in Roostry ...") sent to the conversation: never the message's text.
The woken conversation runs with its usual permissions. ROOSTRY_ADAPTER_DRY=1: everything but the send.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DRY = os.environ.get('ROOSTRY_ADAPTER_DRY') == '1'
HUB = [os.environ['ROOSTRY_EXE'], 'hub'] if os.environ.get('ROOSTRY_EXE') else [
    sys.executable, os.environ.get('ROOSTRY_HUB_CLI') or os.path.join(os.path.dirname(os.path.dirname(HERE)), 'tools', 'hub.py')]
UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
PLUGIN, SIDECAR = 'roostry-wake', 'bridge'
NOWINDOW = {'creationflags': 0x08000000} if os.name == 'nt' else {}


def word(x, fallback):
    """a name safe to put on a command line and in a prompt: letters, digits, _ . - only"""
    return re.sub(r'[^A-Za-z0-9_.-]', '', str(x or ''))[:48] or fallback


def agentapi():
    """Antigravity's own command, as Antigravity put it on this process's PATH (a sidecar, an Antigravity shell)"""
    return os.environ.get('ROOSTRY_AGENTAPI') or shutil.which('agentapi') or shutil.which(
        'agentapi', path=os.path.join(os.path.expanduser('~'), '.gemini', 'antigravity', 'bin'))


def act(req):
    """one wake request -> the answer"""
    conv = str(req.get('conversation') or req.get('session') or '').lower()
    if not UUID.match(conv):
        return {'ok': False, 'error': 'not an Antigravity conversation id: %r' % conv[:40]}
    sender = word(req.get('sender'), 'someone')
    room = word(req.get('room'), 'a room')
    text = ('New messages for you in Roostry (%s in #%s). Read your hub inbox and answer them.'
            % ('the user' if sender == 'user' else '@' + sender, room))
    mode = 'wake_closed'                                    # (open or closed is not known here; the send is the same)
    if DRY:
        return {'ok': True, 'mode': mode}
    exe = agentapi()
    if not exe:
        return {'ok': False, 'error': 'agentapi not found: the bridge has to be started by Antigravity'}
    gone = lookup(exe, conv)
    if gone:
        return {'ok': False, 'error': gone, 'gone': True}
    try:
        r = subprocess.run([exe, 'send-message', '--title=Roostry ping in %s' % room, conv, text], capture_output=True,
                           text=True, timeout=8, **NOWINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {'ok': False, 'error': 'agentapi: %s' % type(e).__name__}
    if r.returncode:
        return {'ok': False, 'error': 'agentapi: ' + ' '.join((r.stdout or r.stderr or '').split())[:200]}
    return {'ok': True, 'mode': mode}


LOG = os.path.join(os.environ.get('LOCALAPPDATA') or os.environ.get('XDG_DATA_HOME') or
                   os.path.join(os.path.expanduser('~'), '.local', 'share'),
                   'Roostry' if os.name == 'nt' else 'roostry', 'antigravity-bridge.log')
GONE = re.compile(r'not[ _-]?found|no such|does not exist|doesn.t exist|unknown conversation|deleted', re.I)


def note(line):
    """the bridge's own log (the last 200 lines): what agentapi answered, to learn its replies"""
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        old = open(LOG, encoding='utf-8', errors='replace').read().splitlines()[-199:] if os.path.exists(LOG) else []
        open(LOG, 'w', encoding='utf-8').write('\n'.join(old + [time.strftime('%m-%d %H:%M:%S ') + line]) + '\n')
    except OSError:
        pass


def lookup(exe, conv):
    """agentapi get-conversation-metadata (a documented command): '' if the conversation exists or the lookup
    says nothing clear, else why it is gone"""
    try:
        r = subprocess.run([exe, 'get-conversation-metadata', conv], capture_output=True, text=True, timeout=8,
                           encoding='utf-8', errors='replace', **NOWINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        note('lookup %s: %s' % (conv, type(e).__name__))
        return ''
    out = ' '.join(((r.stdout or '') + ' ' + (r.stderr or '')).split())
    note('lookup %s: exit %d: %s' % (conv, r.returncode, out[:300]))
    if r.returncode and GONE.search(out):
        return 'gone: Antigravity has no conversation %s (%s)' % (conv, out[:160])
    return ''


def listen(harness, can):
    """the bridge: answer every wake request for as long as this runs (the feed is back by itself after a hub restart)"""
    feed = subprocess.Popen(HUB + ['wake-listen', '--harness', harness, '--can', ','.join(can)], stdout=subprocess.PIPE,
                            text=True, encoding='utf-8', errors='replace', **NOWINDOW)
    print('roostry bridge: listening for %s (agentapi %s)' % (harness, 'found' if agentapi() else 'NOT FOUND'), flush=True)
    for line in feed.stdout:
        try:
            req = json.loads(line)
            wid = str(int(req['wake_id']))
        except (ValueError, KeyError, TypeError):
            continue
        res = act(req)
        print('roostry bridge: wake #%s %s' % (wid, 'ok' if res.get('ok') else 'failed: %s' % res.get('error')), flush=True)
        subprocess.run(HUB + ['wake-ack', wid, 'ok' if res.get('ok') else 'fail', res.get('mode') or ('gone' if res.get(
            'gone') else '-'), res.get('error') or ''], capture_output=True, timeout=10, **NOWINDOW)
    return feed.wait() or 1                                 # (the feed ended: let whoever started us start us again)


STATE = os.path.join(os.environ.get('LOCALAPPDATA') or os.environ.get('XDG_DATA_HOME') or
                     os.path.join(os.path.expanduser('~'), '.local', 'share'),
                     'Roostry' if os.name == 'nt' else 'roostry', 'usage', 'antigravity.json')
CLI_SETTINGS = os.path.join(os.path.expanduser('~'), '.gemini', 'antigravity-cli', 'settings.json')
LINE_MARK = 'adapter.py" statusline'


def statusline():
    try:
        d = json.loads(sys.stdin.read() or '{}')
    except ValueError:
        d = {}
    q = d.get('quota') if isinstance(d.get('quota'), dict) else {}
    keep = {}
    for bucket, b in q.items():
        if isinstance(b, dict):
            keep[word(bucket, 'quota')] = {k: b.get(k) for k in ('remaining_fraction', 'remaining_amount', 'reset_time',
                                                                 'reset_in_seconds', 'disabled') if k in b}
    shown = []
    if keep:
        try:
            os.makedirs(os.path.dirname(STATE), exist_ok=True)
            json.dump({'quota': keep, 'as_of': time.time(), 'plan_tier': word(d.get('plan_tier'), '')},
                      open(STATE + '.tmp', 'w', encoding='utf-8'))
            os.replace(STATE + '.tmp', STATE)
        except OSError:
            pass
        for bucket, b in keep.items():
            if b.get('remaining_fraction') is not None:
                shown.append('%s %d%%' % (bucket, round((1 - b['remaining_fraction']) * 100)))
    return ' · '.join(shown)


WORK_SECS = 45
CONV = re.compile(r'[A-Za-z0-9][A-Za-z0-9_\-]{5,80}')


def conv_dirs():
    if os.environ.get('ROOSTRY_AGY_CONVERSATIONS'):                # (the tests: a folder of their own)
        return os.environ['ROOSTRY_AGY_CONVERSATIONS'].split(os.pathsep)
    home = os.path.join(os.path.expanduser('~'), '.gemini')
    return [os.path.join(home, d, 'conversations') for d in ('antigravity', 'antigravity-ide')]


def working(req, now=None):
    """which of these conversations wrote to their own file in the last WORK_SECS (see the top of this file)"""
    now, out = now or time.time(), []
    for sid in req.get('sessions') or []:
        if not isinstance(sid, str) or not CONV.fullmatch(sid):
            continue
        last = 0
        for d in conv_dirs():
            for ext in ('.db', '.db-wal'):
                try:
                    last = max(last, os.path.getmtime(os.path.join(d, sid + ext)))
                except OSError:
                    pass
        if now - last < WORK_SECS:
            out.append(sid)
    return {'ok': True, 'working': out}


def agy():
    """the Antigravity CLI: on PATH, else where its installer puts it"""
    found = shutil.which('agy')
    if found:
        return found
    p = os.path.join(os.path.expanduser('~'), '.gemini', 'bin', 'agy.exe' if os.name == 'nt' else 'agy')
    return p if os.path.exists(p) else None


def iso_time(t):
    import datetime
    try:
        v = datetime.datetime.fromisoformat(str(t).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None
    return v if v > 86400 else None                            # (1970-01-01: a limit with nothing used)


def usage_now():
    """`agy usage --json`: the account's quota per model group, from the Antigravity CLI itself, without a model turn
    (num_turns 0, checked on every run; seen 2026-12-04)"""
    exe = agy()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, 'usage', '--json'], capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=40, **NOWINDOW)
        d = json.loads(r.stdout)
    except Exception as e:
        return {'ok': False, 'error': 'agy usage did not answer (%s)' % type(e).__name__}
    raw = str(d.get('response') or '')
    if d.get('num_turns'):
        return {'ok': False, 'error': 'agy usage took a model turn, so it is not used', 'raw': raw}
    plans = []
    for g in ((d.get('command') or {}).get('data') or {}).get('groups') or []:
        for bk in g.get('buckets') or []:
            if bk.get('remaining_fraction') is None:
                continue
            window = {'weekly': 'weekly', 'five_hour': '5-hour', '5h': '5-hour'}.get(str(bk.get('window')), str(bk.get('window') or ''))
            plans.append({'name': '%s: %s' % (g.get('name') or '?', window or bk.get('name') or '?'),
                          'used_pct': (1 - float(bk['remaining_fraction'])) * 100,
                          'resets_at': iso_time(bk.get('reset_time'))})
    if not plans:
        return {'ok': False, 'error': 'agy usage printed no quota', 'raw': raw}
    return {'ok': True, 'plans': plans, 'as_of': time.time(), 'source': 'agy usage (no model turn)', 'raw': raw}


def usage():
    now_ = usage_now()
    if now_ and now_.get('ok'):
        return now_
    try:
        st = json.load(open(STATE, encoding='utf-8'))
    except (OSError, ValueError):
        if now_:
            return now_
        installed = LINE_MARK in ((cli_settings() or {}).get('statusLine') or {}).get('command', '')
        return {'ok': False, 'error': ('no agy command found; the status line is set up but no terminal Antigravity '
                                       'CLI session has replied since' if installed else
                                       'no agy command found (the Antigravity CLI)')}
    plans = []
    for bucket, b in (st.get('quota') or {}).items():
        if b.get('disabled'):
            continue
        reset = None
        if b.get('reset_in_seconds') is not None:
            reset = st.get('as_of', time.time()) + float(b['reset_in_seconds'])
        if b.get('remaining_fraction') is not None:
            plans.append({'name': bucket, 'used_pct': (1 - float(b['remaining_fraction'])) * 100, 'resets_at': reset})
    if not plans:
        return {'ok': False, 'error': 'the Antigravity CLI reported no quota buckets', 'as_of': st.get('as_of')}
    return {'ok': True, 'plans': plans, 'as_of': st.get('as_of'),
            'source': "the Antigravity CLI's status line (quota), at a CLI session's last reply"}


def cli_settings():
    try:
        return json.load(open(CLI_SETTINGS, encoding='utf-8')) if os.path.exists(CLI_SETTINGS) else {}
    except ValueError:
        return None


def statusline_install():
    cur = cli_settings()
    if cur is None:
        return {'ok': False, 'error': CLI_SETTINGS + ' is not valid JSON'}
    exe = os.environ.get('ROOSTRY_EXE')
    me = os.path.join(HERE, 'adapter.py').replace(os.sep, '/')
    line = {'type': 'command', 'command': ('"%s" run "%s" statusline' % (exe.replace(os.sep, '/'), me)) if exe
            else 'python "%s" statusline' % me}
    sl = cur.get('statusLine')
    if sl and LINE_MARK not in (sl.get('command') or ''):
        return {'ok': False, 'error': 'the Antigravity CLI already has a status line of the user\'s; left as it is'}
    if sl == line:
        return {'ok': True, 'changed': False}
    cur['statusLine'] = line
    os.makedirs(os.path.dirname(CLI_SETTINGS), exist_ok=True)
    json.dump(cur, open(CLI_SETTINGS, 'w', encoding='utf-8'), indent=2)
    return {'ok': True, 'changed': True}


def statusline_remove():
    cur = cli_settings()
    if not cur or LINE_MARK not in ((cur.get('statusLine') or {}).get('command') or ''):
        return {'ok': True, 'changed': False}
    cur.pop('statusLine')
    json.dump(cur, open(CLI_SETTINGS, 'w', encoding='utf-8'), indent=2)
    return {'ok': True, 'changed': True}


def plugin(dest):
    """the plugin folder that hosts the bridge as a sidecar (the sidecar's command points back at this file)"""
    root = os.path.join(dest, PLUGIN)
    side = os.path.join(root, 'sidecars', SIDECAR)
    os.makedirs(side, exist_ok=True)
    exe = os.environ.get('ROOSTRY_EXE')
    cmd = [exe, 'run'] if exe else [sys.executable]
    files = {
        os.path.join(root, 'plugin.json'): {
            'name': PLUGIN, 'displayName': 'Roostry wake-up',
            'description': 'Lets Roostry wake idle Antigravity conversations that have new messages.'},
        os.path.join(side, 'sidecar.json'): {
            'command': cmd[0].replace(os.sep, '/'),
            'args': cmd[1:] + [os.path.join(HERE, 'adapter.py').replace(os.sep, '/'), 'listen'],
            'restart_policy': 'always', 'display_name': 'Roostry wake-up bridge',
            'description': 'Waits for wake requests from Roostry and sends each conversation one fixed line with '
                           'agentapi send-message.'}}
    for f, data in files.items():
        json.dump(data, open(f, 'w', encoding='utf-8'), indent=2)
    return {'ok': True, 'plugin': root, 'sidecar_id': '%s/%s' % (PLUGIN, SIDECAR),
            'enable': {'sidecars': {'%s/%s' % (PLUGIN, SIDECAR): {'enabled': True}}}}


def unplugin(dest):
    root = os.path.join(dest, PLUGIN)
    try:                                                    # (only the folder `plugin` wrote)
        ours = json.load(open(os.path.join(root, 'plugin.json'), encoding='utf-8')).get('name') == PLUGIN
    except (OSError, ValueError):
        ours = False
    if ours:
        shutil.rmtree(root)
        return {'ok': True, 'changed': True}
    return {'ok': True, 'changed': False}


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['statusline']:
        sys.stdout.reconfigure(encoding='utf-8')
        print(statusline())
        sys.exit(0)
    if a[:1] in (['usage'], ['statusline-install'], ['statusline-remove']):
        res = {'usage': usage, 'statusline-install': statusline_install, 'statusline-remove': statusline_remove}[a[0]]()
        print(json.dumps(res))
        sys.exit(0)
    if a[:1] == ['working']:
        try:
            req = json.loads(sys.stdin.read() or '{}')
        except ValueError:
            req = {}
        print(json.dumps(working(req if isinstance(req, dict) else {})))
        sys.exit(0)
    if a[:1] == ['listen']:
        spec = json.load(open(os.path.join(HERE, 'adapter.json'), encoding='utf-8'))
        sys.exit(listen(spec['harness'], spec.get('can') or []))
    res = (plugin(a[1]) if a[:1] == ['plugin'] and len(a) > 1 else unplugin(a[1]) if a[:1] == ['unplugin'] and len(a) > 1
           else {'ok': False, 'error': 'usage: listen | plugin <dest> | unplugin <dest>'})
    print(json.dumps(res))
    sys.exit(0 if res.get('ok') else 1)
