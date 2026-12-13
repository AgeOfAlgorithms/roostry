# roostry.spec - PyInstaller recipe for the release builds (python build.py runs it). One folder, two programs:
# Roostry (the app: no console on Windows) and roostry-cli (what agents run: prints to the console). The hub's and
# the tools' scripts travel as files and run from source inside the build (roostry.py runs them), so their imports
# are listed here for PyInstaller from the files themselves.
import ast
import glob
import os
import sys

from PyInstaller.utils.hooks import collect_all, collect_submodules

WIN = sys.platform == 'win32'
scripts = [f for f in glob.glob('hub/*.py') + glob.glob('tools/*.py')
           if not os.path.basename(f).startswith(('test_', 'make_')) and os.path.basename(f) not in ('demo.py',)]
local = {os.path.splitext(os.path.basename(f))[0] for f in glob.glob('hub/*.py') + glob.glob('tools/*.py')}
mods = set()
for f in scripts:
    for node in ast.walk(ast.parse(open(f, encoding='utf-8').read())):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            mods.add(node.module)
hidden = sorted(m for m in mods if m.split('.')[0] not in local | {'webview'})
hidden += collect_submodules('aiohttp') + ['psutil']
datas = [(f, os.path.dirname(f)) for f in scripts]
datas += [('hub/ui.html', 'hub'), ('hub/account.html', 'hub'), ('hub/ORCHESTRATOR.md', 'hub'), ('hub/logo.svg', 'hub'), ('hub/ami.png', 'hub'),
          ('hub/icon.png', 'hub'), ('hub/roostry.ico', 'hub'), ('hub/vendor', 'hub/vendor'), ('LICENSE', '.'),
          ('adapters', 'adapters')]
binaries = []
if WIN:                                     # (the window: pywebview on WebView2, through pythonnet)
    d, b, h = collect_all('webview')
    datas += d
    binaries += b
    hidden += h
    for pkg in ('clr_loader', 'pythonnet'):
        try:
            d, b, h = collect_all(pkg)
            datas += d
            binaries += b
            hidden += h
        except Exception:
            pass

a = Analysis(['roostry.py'], pathex=[], binaries=binaries, datas=datas, hiddenimports=hidden,
             excludes=['tkinter'] + ([] if WIN else ['webview']), noarchive=False)
pyz = PYZ(a.pure)
icon = 'hub/roostry.ico' if WIN else None
app = EXE(pyz, a.scripts, [], exclude_binaries=True, name='Roostry', console=not WIN, icon=icon)
cli = EXE(pyz, a.scripts, [], exclude_binaries=True, name='roostry-cli', console=True, icon=icon)
coll = COLLECT(app, cli, a.binaries, a.datas, name='Roostry')
