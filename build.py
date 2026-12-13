#!/usr/bin/env python
"""build.py - builds Roostry for this platform and packs it (the GitHub workflow runs this on Windows and Linux).

    python build.py            dist/Roostry/ (PyInstaller, roostry.spec), then dist/Roostry-windows.zip or
                               dist/Roostry-linux.tar.gz and its SHA-256 in dist/<file>.sha256
    python build.py --smoke    start the built program on spare ports with an empty data folder, check that the page,
                               the chat command and the queue answer, stop it (exit 1 if not)

Needs: pip install -r requirements.txt pyinstaller
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(ROOT, 'dist')
WIN = os.name == 'nt'
NAME = 'Roostry-windows.zip' if WIN else 'Roostry-linux.tar.gz'
EXT = '.exe' if WIN else ''


def build():
    subprocess.check_call([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--distpath', DIST,
                           '--workpath', os.path.join(ROOT, 'build', 'pyinstaller'), 'roostry.spec'], cwd=ROOT)
    out = os.path.join(DIST, NAME)
    if os.path.exists(out):
        os.remove(out)
    src = os.path.join(DIST, 'Roostry')
    if WIN:
        with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
            for d, _, files in os.walk(src):
                for f in files:
                    p = os.path.join(d, f)
                    z.write(p, os.path.relpath(p, DIST))
    else:
        with tarfile.open(out, 'w:gz') as t:
            t.add(src, arcname='Roostry')
    digest = hashlib.sha256(open(out, 'rb').read()).hexdigest()
    with open(out + '.sha256', 'w', newline='\n') as f:      # (LF on Windows too: sha256sum -c reads the CR as
        f.write('%s  %s\n' % (digest, NAME))                 #  part of the file name)
    print('built %s (%.1f MB)' % (out, os.path.getsize(out) / 1e6))


def smoke():
    folder = os.path.join(DIST, 'Roostry')
    cli = os.path.join(folder, 'roostry-cli' + EXT)
    data = tempfile.mkdtemp(prefix='rr-smoke-')
    env = dict(os.environ, TURN_PORT='47931', TURN_DIR=data, TURN_TEST='1', HUB_CLAUDE_HOME=os.path.join(data, 'claude'))
    for k in ('ROOSTRY_EXE', 'ROOSTRY_APP', 'HUB_AGENT'):
        env.pop(k, None)
    ok, hub = True, subprocess.Popen([cli, 'serve'], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(60):
            try:
                st = json.loads(urllib.request.urlopen('http://127.0.0.1:47932/api/up', timeout=1).read())   # (open without signing in)
                break
            except OSError:
                time.sleep(0.5)
        else:
            print('smoke: the hub did not answer')
            return False
        page = urllib.request.urlopen('http://127.0.0.1:47932/', timeout=3).read()     # (nobody is signed in: the sign-in page)
        ok &= b'Roostry' in page and b'password' in page
        print('smoke: page', 'ok' if b'Roostry' in page else 'MISSING')
        env2 = dict(env, HUB_AGENT='smoke-test')
        who = subprocess.run([cli, 'hub', 'who'], env=env2, capture_output=True, text=True, timeout=30).stdout
        ok &= 'you are @smoke-test' in who
        print('smoke: hub who ->', who.strip().splitlines()[0] if who.strip() else '(nothing)')
        run = subprocess.run([cli, 'turn', 'run', '--what', 'smoke: echo', '--excl', 'none', '--', sys.executable, '-c',
                              'print("inside the turn")'], env=env2, capture_output=True, text=True, timeout=60)
        ok &= 'inside the turn' in run.stdout
        print('smoke: turn run ->', 'ok' if 'inside the turn' in run.stdout else run.stdout + run.stderr)
        ver = subprocess.run([cli, '--version'], capture_output=True, text=True, timeout=30).stdout.strip()
        print('smoke:', ver)
        ok &= ver.startswith('Roostry')
    finally:
        hub.kill()
        time.sleep(1)
        shutil.rmtree(data, ignore_errors=True)
    print('smoke:', 'PASSED' if ok else 'FAILED')
    return ok


if __name__ == '__main__':
    if '--smoke' in sys.argv:
        sys.exit(0 if smoke() else 1)
    build()
