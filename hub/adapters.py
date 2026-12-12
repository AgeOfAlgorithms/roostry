"""adapters.py - finding and running harness adapters. Harness-agnostic: everything about a harness is in its folder.

An adapter is a folder `adapters/<name>/` (in the repository, or in the data folder's `adapters/` for the user's own)
with an `adapter.json` manifest; adapters/ADAPTERS.md is the contract and adapters/_template/ a starting point.

    {"harness": "claude-code",            the label agents of this harness carry
     "match": ["claude-code"],            other labels it answers for (MCP clientInfo names), optional
     "kind": "push" | "pull",
     "can": ["arm", "open_prefilled"],    arm, wake_open, wake_closed, open_prefilled (none = notification only)
     "run": ["{python}", "{dir}/adapter.py", "wake"],         push: one wake request on stdin, one answer line out
     "listen": ["{python}", "{dir}/adapter.py", "listen"],    pull: how its bridge is started (by the harness)
     "install": [... "install", "{folder}"], "remove": [... "remove", "{folder}"],   optional: a joined folder
     "usage": ["{python}", "{dir}/adapter.py", "usage"],      optional: how much of the plan's limits is used
     "working": ["{python}", "{dir}/adapter.py", "working"],  optional: which of its sessions are in a turn right now
     "unattended": true | [...],          starts a turn with nobody watching (true: all it does; a list: those
                                          capabilities): only for harnesses the user allowed (config.json
                                          "wake_unattended": [harness, ...]); the adapter is told by
                                          ROOSTRY_UNATTENDED=1 / 0
     "seen": "...", "docs": "..."}        what was seen working, what is only from documentation

`{python}` is this Python (a build: its own command with `run`), `{dir}` the adapter's folder, `{folder}` a folder
being joined or removed. Folders starting with "_" are templates and never used.
"""
import glob
import json
import os
import subprocess
import sys

CAN = ('arm', 'wake_open', 'wake_closed', 'open_prefilled', 'open')


def roots(root, data):
    return [os.path.join(root, 'adapters'), os.path.join(data, 'adapters')]


def load(dirs):
    """every adapter's manifest (the data folder's own override the repository's of the same harness)"""
    out = {}
    for d in dirs:
        for f in sorted(glob.glob(os.path.join(d, '*', 'adapter.json'))):
            if os.path.basename(os.path.dirname(f)).startswith('_'):
                continue
            try:
                spec = json.load(open(f, encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not spec.get('harness'):
                continue
            spec['_dir'] = os.path.dirname(f)
            out[spec['harness']] = spec
    return list(out.values())


def yes(spec, cfg):
    """has the user allowed this harness to be woken unattended?"""
    return spec['harness'] in (cfg.get('wake_unattended') or [])


def allowed(spec, cfg):
    """may this adapter be used at all? (unattended: true needs the user's yes; a list only limits what it can do)"""
    return spec.get('unattended') is not True or yes(spec, cfg)


def can(spec, cfg):
    """what it may do here: without the user's yes, not the unattended capabilities"""
    if not allowed(spec, cfg):
        return []
    u = spec.get('unattended')
    return [c for c in spec.get('can') or [] if yes(spec, cfg) or not (isinstance(u, list) and c in u)]


def find(dirs, harness):
    if not harness:
        return None
    for spec in load(dirs):
        if answers(spec, harness):
            return spec
    return None


def answers(spec, harness):
    """is this the adapter for agents with this label?"""
    return harness == spec['harness'] or any(harness == m or (m.endswith('*') and harness.startswith(m[:-1]))
                                             for m in spec.get('match') or [])   # ('name-*': a prefix)


# who an agent is, as its own commands read it from the environment (tools/hub.py, the hooks, the MCP server). The
# hub may have been started by an agent (a connector starts it when it is not running) and then carries that agent's
# values; whatever the hub starts must not inherit them, or a session an adapter resumes calls the hub as that agent
IDENTITY = ('HUB_AGENT', 'HUB_SESSION', 'HUB_HARNESS', 'ROOSTRY_SESSION', 'CLAUDE_CODE_SESSION_ID', 'ROOSTRY_KEY')


def clean_env(**extra):
    """the hub's environment for a command it starts: nobody's identity in it"""
    env = {k: v for k, v in os.environ.items() if k not in IDENTITY}
    env.update(extra)
    return env


def drop_identity():
    """the hub itself forgets the identity of whoever started it; returns what it dropped (for the log)"""
    return [k for k in IDENTITY if os.environ.pop(k, None) is not None]


def command(spec, key, folder=''):
    """the manifest's command `key` ready to run"""
    exe = os.environ.get('ROOSTRY_EXE')                    # (a build has no Python: its own command runs the script)
    cmd = []
    for x in spec.get(key) or []:
        if x == '{python}':
            cmd += [exe, 'run'] if exe else [sys.executable]
        else:
            cmd.append(str(x).replace('{dir}', spec['_dir']).replace('{folder}', folder))
    return cmd


def usage(dirs, only=None):
    """every adapter's report of its plan's limits: [{harness, name, ok, plans: [{name, used_pct, resets_at}], as_of,
    source, error}] - only what a documented source says; an adapter without `usage` is listed as not available"""
    out = []
    for spec in load(dirs):
        if only and spec['harness'] != only:
            continue
        item = {'harness': spec['harness'], 'name': spec.get('title') or spec['harness'], 'ok': False, 'plans': [],
                'label': spec.get('usage_label') or ''}
        cmd = command(spec, 'usage')
        if not cmd:
            item['error'] = 'this adapter does not report usage'
            out.append(item)
            continue
        try:
            r = subprocess.run(cmd, cwd=spec['_dir'], capture_output=True, text=True, timeout=75, encoding='utf-8',
                               errors='replace', env=clean_env(), **({'creationflags': 0x08000000} if os.name == 'nt' else {}))
            lines = [x for x in r.stdout.splitlines() if x.strip()]
            got = json.loads(lines[-1]) if lines else {'ok': False, 'error': (r.stderr or 'no answer')[-200:]}
        except Exception as e:
            got = {'ok': False, 'error': str(e)[:200]}
        item.update({k: got[k] for k in ('ok', 'plans', 'as_of', 'source', 'error', 'raw') if k in got})
        item['ok'] = bool(item.get('ok'))
        out.append(item)
    return out


def run_all(dirs, key, folder, log=print):
    """every adapter's install / remove for a folder being joined or removed (each is idempotent)"""
    for spec in load(dirs):
        cmd = command(spec, key, folder)
        if not cmd:
            continue
        try:
            r = subprocess.run(cmd, cwd=spec['_dir'], capture_output=True, text=True, timeout=30,
                               env=clean_env(), **({'creationflags': 0x08000000} if os.name == 'nt' else {}))
            if r.returncode:
                log('adapter %s %s %s: %s' % (spec['harness'], key, folder, (r.stderr or r.stdout)[-300:]))
        except Exception as e:
            log('adapter %s %s %s: %s' % (spec['harness'], key, folder, e))
