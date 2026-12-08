"""Roostry adapter for DeepSeek Harness (`dsh`, github.com/deepseek-ai/deepseek-harness). The contract: ../ADAPTERS.md.

    adapter.py wake      one wake request on stdin -> one answer line
    adapter.py working   {"sessions": [ids]} on stdin -> which of them are in a turn right now

With the user's yes for dsh (config.json "wake_unattended": ["dsh-mcp-client"], passed in as ROOSTRY_UNATTENDED=1):
`dsh --profile headless --session-id <id> -` in the session's own folder, with the message on stdin ("adopt the
persisted Session with this id" - dsh headless --help). It runs a whole turn, so it is started in the background and
the answer comes at once. The run keeps the session's own permission preset: this adapter passes neither
--permission-mode nor --approval-policy, and a headless run has nobody to answer an approval request, so dsh refuses
those by itself. Without the yes there is nothing to do: dsh has no link that opens a session.

The key is not this adapter's business: dsh's headless profile reads DEEPSEEK_API_KEY from the environment it is
started in, then from `.env` in the folder it runs in, then from `$DSH_HOME/.env` (packages/bundle/headless/README.md).
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

DRY = os.environ.get('ROOSTRY_ADAPTER_DRY') == '1'
EARLY_SECS = 6                                             # (the hub waits 10 s for the answer)
SESSION = r'session-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
LOG = os.path.join(os.environ.get('LOCALAPPDATA') or os.path.join(os.path.expanduser('~'), '.cache'), 'Roostry',
                   'dsh-wake.log')


def dsh_home():
    return os.environ.get('DSH_HOME') or os.path.join(os.path.expanduser('~'), '.dsh')


def dsh_bin():
    """the dsh command: ROOSTRY_DSH_BIN (a copy that is not on PATH, such as <folder>/node_modules/.bin/dsh), else PATH"""
    own = os.environ.get('ROOSTRY_DSH_BIN')
    if own:
        return own if os.path.isfile(own) else None
    return shutil.which('dsh')


def session_dir(sid):
    """the session's folder ($DSH_HOME/sessions/<its working folder, as a name>/<id>), or None"""
    found = glob.glob(os.path.join(dsh_home(), 'sessions', '*', sid))
    return max(found, key=os.path.getmtime) if found else None


def record(sid):
    """dsh's own index of the session ($DSH_HOME/storages/session_projcache/sessions/<id>.json: its record), or {}"""
    try:
        d = json.load(open(os.path.join(dsh_home(), 'storages', 'session_projcache', 'sessions', sid + '.json'),
                           encoding='utf-8'))
        r = d.get('record')
    except (OSError, ValueError, AttributeError):
        return {}
    return r if isinstance(r, dict) else {}


def session_cwd(sid):
    """the folder the session works in (the record's identity.cwd), or None"""
    cwd = (record(sid).get('identity') or {}).get('cwd')
    return cwd if isinstance(cwd, str) and os.path.isdir(cwd) else None


def in_turn(sid):
    """whether the session is in a turn right now: dsh keeps the index up to date while it runs, and a turn that has
    started and not ended has rows.turnBoundary.val.openTurnStartSeq set (seen: set during a turn, null after it).
    A process that died in a turn leaves it set, so a dsh process must also have the session open (session.lock)"""
    try:
        val = ((record(sid).get('rows') or {}).get('turnBoundary') or {}).get('val') or {}
        if val.get('openTurnStartSeq') is None:
            return False
    except AttributeError:
        return False
    folder = session_dir(sid)
    return bool(folder) and (in_use(folder) or os.name == 'nt')   # (Windows: no flock to ask; the index alone)


def working(req):
    ids = [s for s in req.get('sessions') or [] if isinstance(s, str) and re.fullmatch(SESSION, s)]
    return {'ok': True, 'working': [s for s in ids if in_turn(s)]}


def in_use(folder):
    """whether a dsh process has the session open right now: it holds flock(2) on <session>/session.lock for as long
    as it does (dsh-session-persistence-jsonl/src/lease.ts). POSIX only; elsewhere dsh itself refuses the second run"""
    try:
        import fcntl
    except ImportError:
        return False
    try:
        f = open(os.path.join(folder, 'session.lock'), 'rb')
    except OSError:
        return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        f.close()


def wake(req):
    sid = str(req.get('session') or '')
    if not re.fullmatch(SESSION, sid):
        return {'ok': False, 'error': 'not a dsh session id: %r (it joined without its own id? It is $DSH_SESSION_ID '
                                      'in its shell)' % sid[:40]}
    if os.environ.get('ROOSTRY_UNATTENDED') != '1' and not DRY:
        return {'ok': False, 'error': 'waking dsh sessions unattended is not allowed'}
    if DRY:
        return {'ok': True, 'mode': 'wake_closed'}
    who = req.get('sender') or 'someone'
    text = ('New messages for you in Roostry (%s in #%s). Read them with the hub_inbox tool and answer them.'
            % ('the user' if who == 'user' else '@' + who, req.get('room') or '?'))
    dsh = dsh_bin()
    if not dsh:
        return {'ok': False, 'error': 'no dsh command (not on PATH; ROOSTRY_DSH_BIN can name one)'}
    folder = session_dir(sid)
    if not folder:
        return {'ok': False, 'error': 'dsh has no session %s in %s' % (sid, os.path.join(dsh_home(), 'sessions'))}
    if in_use(folder):                                     # (open in dsh's web app, or in a turn of an earlier wake)
        return {'ok': False, 'error': 'busy: session %s is open in dsh right now; the message waits in its inbox' % sid}
    cwd = session_cwd(sid) or (req.get('cwd') if os.path.isdir(str(req.get('cwd') or '')) else None)
    if not cwd:
        return {'ok': False, 'error': 'the folder session %s works in is not known (dsh resumes a session from its '
                                      'own folder)' % sid}
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    log = open(LOG, 'ab')                                  # (what dsh prints: the only trace of a resume that fails)
    log.write(('\n%s resume %s (cwd %s, %s)\n' % (time.strftime('%m-%d %H:%M:%S'), sid, cwd, dsh)).encode())
    log.flush()
    kw = {'cwd': cwd, 'stdin': subprocess.PIPE, 'stdout': log, 'stderr': subprocess.STDOUT,
          'env': dict(os.environ, ROOSTRY_SESSION=sid)}    # (Roostry's MCP server, which dsh starts with this
    #  environment, is then this session's agent, whatever session the model passes)
    if os.name == 'nt':
        kw['creationflags'] = 0x08000000 | 0x00000200      # (no window, its own process group)
    else:
        kw['start_new_session'] = True
    try:
        p = subprocess.Popen([dsh, '--profile', 'headless', '--session-id', sid, '-'], **kw)
    except OSError as e:
        return {'ok': False, 'error': 'dsh did not start: %s' % e}
    p.stdin.write(text.encode())
    p.stdin.close()
    try:                                                   # (a turn takes longer than this; a failure ends sooner)
        code = p.wait(EARLY_SECS)
    except subprocess.TimeoutExpired:
        return {'ok': True, 'mode': 'wake_closed'}
    if code == 0:                                          # (a short turn that is already over)
        return {'ok': True, 'mode': 'wake_closed'}
    try:
        tail = open(LOG, 'rb').read()[-600:].decode('utf-8', 'replace').strip().splitlines()[-3:]
    except OSError:
        tail = []
    return {'ok': False, 'error': 'dsh ended after under %ds (exit %s) without a turn: %s (log: %s)'
            % (EARLY_SECS, code, ' | '.join(tail)[-240:], LOG)}


if __name__ == '__main__':
    req = json.loads(sys.stdin.read() or '{}')
    print(json.dumps(working(req) if sys.argv[1:2] == ['working'] else wake(req)))
