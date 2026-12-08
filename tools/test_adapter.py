#!/usr/bin/env python
"""test_adapter.py - test any harness adapter (adapters/ADAPTERS.md) against a throwaway hub, with no change in the core.

    python tools/test_adapter.py adapters/<name> [--template]

Checks the manifest; registers an agent of that harness that nobody listens for; pings it; for a pull adapter starts
its bridge (`listen`) first; and checks that the request reached the adapter and its answer came back in time, with a
mode it says it can do. Runs `install` / `remove` (if any) on a scratch folder: twice is the same as once, and remove
restores the folder. ROOSTRY_ADAPTER_DRY=1 is set, so the adapter skips the harness action itself. --template also
accepts the template's own "does nothing" answer.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HUBCLI = os.path.join(HERE, 'hub.py')
sys.path.insert(0, os.path.join(ROOT, 'hub'))
import adapters  # noqa: E402

PY = sys.executable
PORT = 47985
fails = []


def check(name, ok, detail=''):
    print(('ok    ' if ok else 'FAIL  ') + name + ('' if ok else ' - %s' % (detail,)))
    if not ok:
        fails.append(name)


def tree(folder):
    """the folder's files and their contents, as one hash per file (a JSON file by its content, not its layout)"""
    out = {}
    for d, _, fs in os.walk(folder):
        for f in fs:
            p = os.path.join(d, f)
            data = open(p, 'rb').read()
            if f.endswith('.json'):
                try:
                    data = json.dumps(json.loads(data), sort_keys=True).encode()
                except ValueError:
                    pass
            out[os.path.relpath(p, folder)] = hashlib.sha1(data).hexdigest()
    return out


def main():
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    src = os.path.abspath(a[0])
    try:
        spec = json.load(open(os.path.join(src, 'adapter.json'), encoding='utf-8'))
    except (OSError, ValueError) as e:
        sys.exit('no readable adapter.json in %s: %s' % (src, e))
    kind = spec.get('kind', 'push')
    check('the manifest names its harness, its kind and what it can do', bool(spec.get('harness')) and kind in ('push', 'pull')
          and set(spec.get('can') or []) <= set(adapters.CAN), spec)
    check('... and the command its kind needs', bool(spec.get('run' if kind == 'push' else 'listen')), spec)

    tmp = tempfile.mkdtemp(prefix='adaptertest')
    name = os.path.basename(src).lstrip('_') or 'adapter'
    shutil.copytree(src, os.path.join(tmp, 'adapters', name))            # (the data folder's copy: found by the hub)
    json.dump({'wake_notify': False, 'wake_unattended': [spec.get('harness')]},       # (the test allows it)
              open(os.path.join(tmp, 'config.json'), 'w'))
    env = dict(os.environ, TURN_TEST='1', TURN_PORT=str(PORT), TURN_DIR=tmp, HUB_CLAUDE_HOME=os.path.join(tmp, 'claude'),
               ROOSTRY_ADAPTER_DRY='1', ROOSTRY_HUB_CLI=HUBCLI)
    for k in ('HUB_AGENT', 'HUB_SESSION', 'HUB_HARNESS', 'CLAUDE_CODE_SESSION_ID'):
        env.pop(k, None)
    bridge = None
    try:
        subprocess.run([PY, HUBCLI, 'who'], env=dict(env, CLAUDE_CODE_SESSION_ID='aaaaaaaa-test'), capture_output=True,
                       timeout=60)
        conv = spec.get('test_session') or str(uuid.uuid4())          # (a harness with its own id format says one)
        agent_env = dict(env, HUB_AGENT='adaptertest', HUB_SESSION=conv, HUB_HARNESS=spec['harness'])
        out = subprocess.run([PY, HUBCLI, 'who'], env=agent_env, capture_output=True, text=True, timeout=30).stdout
        handle = 'adaptertest-' + conv.replace('-', '')[:6]
        if kind == 'pull':
            spec['_dir'] = os.path.join(tmp, 'adapters', name)
            bridge = subprocess.Popen(adapters.command(spec, 'listen'), cwd=spec['_dir'], env=dict(env, HUB_AGENT='bridge'),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(16)                                       # (an agent that just talked to the hub counts as working)
        subprocess.run([PY, HUBCLI, 'dm', handle, 'adapter test: wake up'], env=dict(env, CLAUDE_CODE_SESSION_ID='aaaaaaaa-test'),
                       capture_output=True, text=True, timeout=30)
        w, t0 = None, time.time()
        while time.time() - t0 < 30:
            ws = json.loads(urllib.request.urlopen('http://127.0.0.1:%d/api/wakes' % (PORT + 1), timeout=5).read())['wakes']
            w = next((x for x in ws if x['name'] == handle), None)
            if w and w['done']:
                break
            time.sleep(1)
        check('a ping for an agent of this harness that nobody listens for makes a wake request', bool(w), out[-200:])
        if w:
            template_ok = '--template' in a and 'does nothing' in (w['error'] or '')
            check('the adapter answers in time, with a mode it says it can do', template_ok or (
                w['done'] and w['ok'] == 1 and w['mode'] in (spec.get('can') or [])), w)
        if spec.get('working'):
            spec['_dir'] = os.path.join(tmp, 'adapters', name)
            r = subprocess.run(adapters.command(spec, 'working'), cwd=spec['_dir'], env=env, capture_output=True, text=True,
                               input=json.dumps({'sessions': [conv, 'not a session id']}), timeout=30)
            try:
                got = json.loads([x for x in r.stdout.splitlines() if x.strip()][-1])
            except (IndexError, ValueError):
                got = {}
            check('working answers with the sessions that are in a turn, from those it was asked about',
                  got.get('ok') is True and isinstance(got.get('working'), list) and set(got['working']) <= {conv},
                  (r.stdout + r.stderr)[-300:])
        for key in ('install', 'remove'):
            if spec.get(key) and not spec.get('install' if key == 'remove' else 'remove'):
                check('install and remove come together', False, key)
        if spec.get('install'):
            spec['_dir'] = os.path.join(tmp, 'adapters', name)
            folder = os.path.join(tmp, 'a folder')
            os.makedirs(os.path.join(folder, '.claude'))
            json.dump({'permissions': {'allow': ['Read']}}, open(os.path.join(folder, '.claude', 'settings.local.json'), 'w'))
            before = tree(folder)
            run = lambda k: subprocess.run(adapters.command(spec, k, folder), cwd=spec['_dir'], env=env, capture_output=True,
                                           text=True, timeout=30)
            r1 = run('install')
            once = tree(folder)
            run('install')
            check('install changes the folder, and twice is the same as once', r1.returncode == 0 and once != before
                  and tree(folder) == once, (r1.stdout + r1.stderr)[-300:])
            r3 = run('remove')
            check('remove restores the folder', r3.returncode == 0 and tree(folder) == before, (r3.stdout + r3.stderr)[-300:])
    finally:
        if bridge:
            bridge.kill()
        try:
            pid = open(os.path.join(tmp, 'hub.log')).read().split('pid ')[1].split()[0].strip(',')
            subprocess.run(['taskkill', '/F', '/PID', pid] if os.name == 'nt' else ['kill', pid], capture_output=True)
        except (OSError, IndexError):
            pass
    print('ALL OK' if not fails else 'FAILED: ' + ', '.join(fails))
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
