#!/usr/bin/env python
"""restart_hub.py - restart the live hub (after a change to its Python), only when nothing runs or waits in the queue.

    python tools/restart_hub.py            refuses (exit 2) while a task runs or waits, or a game no task owns is open
    python tools/restart_hub.py --force    restarts anyway (a running task's command keeps going, but the hub loses it)

The hub is started again detached, from the "Roostry" Start-menu shortcut (so it outlives the caller), or with
pythonw when there is no shortcut. Windows only. Stdlib only.
"""
import glob
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import turn  # noqa: E402


def busy():
    """-> why the queue is not idle, or None"""
    st = turn.ask({'op': 'status'}, timeout=3)
    if st is None:
        return None                                            # (no hub: nothing to lose)
    if st.get('running'):
        return 'running: ' + ', '.join(t.get('what') or '?' for t in st['running'])
    if st.get('waiting'):
        return 'waiting: ' + ', '.join(t.get('what') or '?' for t in st['waiting'])
    if (st.get('sys') or {}).get('playing'):
        return 'a game no task owns is open (someone is playing, or a turn the hub lost is still running)'
    return None


def main():
    why = busy()
    if why and '--force' not in sys.argv:
        print('restart_hub: not now - %s. Try again when the queue is idle (or --force).' % why)
        return 2
    port = int(os.environ.get('TURN_PORT', 47811))       # (only the hub that owns these ports: never a test hub on others)
    ps = ("Get-NetTCPConnection -LocalPort %d,%d -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty "
          "OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force }" % (port, port + 1))
    held = ("(Get-NetTCPConnection -LocalPort %d,%d -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty "
            "OwningProcess -Unique) -join ' '" % (port, port + 1))
    for _ in range(5):                                    # (until nothing holds the ports: a hub that survived would answer
        subprocess.run(['powershell', '-NoProfile', '-Command', ps], capture_output=True)    # for the new one, with the old code)
        time.sleep(1.5)
        left = subprocess.run(['powershell', '-NoProfile', '-Command', held], capture_output=True, text=True).stdout.strip()
        if not left:
            break
    else:
        print('restart_hub: could not stop the running hub (process %s still holds its ports). Nothing was started.' % left)
        return 1
    lnk = os.path.join(os.environ.get('APPDATA', ''), 'Microsoft', 'Windows', 'Start Menu', 'Programs', 'Roostry.lnk')
    if os.path.exists(lnk):
        subprocess.Popen(['explorer.exe', lnk])
    else:
        py = sys.executable.replace('python.exe', 'pythonw.exe')
        subprocess.Popen([py, os.path.join(ROOT, 'hub', 'hub.py'), '--window'], creationflags=0x00000008 | 0x00000200)
    port = int(os.environ.get('TURN_PORT', 47811)) + 1
    for _ in range(40):
        time.sleep(0.5)
        try:
            urllib.request.urlopen('http://127.0.0.1:%d/api/state' % port, timeout=1).read()
            print('restart_hub: the hub is back')
            return 0
        except OSError:
            pass
    print('restart_hub: started, but it does not answer yet')
    return 1


if __name__ == '__main__':
    sys.exit(main())
