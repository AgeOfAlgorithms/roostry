#!/usr/bin/env python
"""test_folders.py - the hooks a folder joins with: writing them, recognising them again, removing them.

Both forms count: from source the hooks run `python "<root>/tools/hub_hook.py" start`, from a build they run
`"<roostry-cli>" hook start`. A build's folders used to be written correctly and then read back as missing.

    python tools/test_folders.py
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, 'hub'))
import folders as F                                                                      # noqa: E402

fails = []


def check(name, ok, detail=''):
    print(('ok    ' if ok else 'FAIL  ') + name + (' - ' + str(detail) if detail and not ok else ''), flush=True)
    if not ok:
        fails.append(name)


def make(built):
    """a Folders over a throwaway data dir, writing a build's hooks or a source checkout's"""
    data = tempfile.mkdtemp(prefix='folderstest')
    os.environ.pop('ROOSTRY_EXE', None)
    if built:
        os.environ['ROOSTRY_EXE'] = os.path.join(data, 'roostry-cli')
    f = F.Folders(None, ROOT, data)
    f.adapter_dirs = []                      # (no adapter subprocesses in the test)
    return f, data


def settings(folder):
    return os.path.join(folder, '.claude', 'settings.local.json')


def write(f, folder):
    cur = {}
    changed = f.ensure_hooks(cur)
    os.makedirs(os.path.join(folder, '.claude'), exist_ok=True)
    json.dump(cur, open(settings(folder), 'w', encoding='utf-8'), indent=2)
    return changed


# -- what a command is, per event ------------------------------------------------------------------------------
EXE = '/opt/roostry/roostry-cli'
check('a build\'s start hook is the start hook', F.is_hook('"%s" hook start' % EXE, 'start'))
check('a build\'s start hook is not the stop hook', not F.is_hook('"%s" hook start' % EXE, 'stop'))
check('source\'s start hook is the start hook', F.is_hook('python "%s/tools/hub_hook.py" start' % ROOT, 'start'))
check('source\'s start hook is not the prompt hook',
      not F.is_hook('python "%s/tools/hub_hook.py" start' % ROOT, 'prompt'))
check('the rewake listener is not a hub hook', not F.is_hook('"%s" hub listen --rewake --minutes 1400' % EXE, 'stop'))
check('the statusline is not a hub hook', not F.is_hook('"%s" run "/x/adapter.py" statusline' % EXE, 'start'))
check('no command is not a hub hook', not F.is_hook(None, 'start') and not F.is_hook('', 'start'))

# -- written, then read back: both forms -----------------------------------------------------------------------
for built in (False, True):
    how = 'a build' if built else 'source'
    f, data = make(built)
    folder = os.path.join(data, 'project')
    write(f, folder)
    check('%s: the hooks it wrote read back as installed' % how, f.has_hooks(settings(folder)))
    check('%s: and the folder counts as joined' % how, f.state(folder))

    cur = json.load(open(settings(folder), encoding='utf-8'))
    check('%s: one group per event' % how, [len(cur['hooks'][ev]) for ev, _ in F.EVENTS] == [1, 1, 1], cur['hooks'])
    check('%s: writing again adds nothing' % how, not f.ensure_hooks(cur))

    del cur['hooks']['Stop']                                   # a half-installed file is not installed
    json.dump(cur, open(settings(folder), 'w', encoding='utf-8'), indent=2)
    check('%s: missing one event is not installed' % how, not f.has_hooks(settings(folder)))

    write(f, folder)
    f.remove(folder)
    check('%s: remove takes the hooks out again' % how, not f.has_hooks(settings(folder)))

# -- a folder joined from source is still recognised by a build, and the other way round -------------------------
src, data = make(False)
folder = os.path.join(data, 'shared')
write(src, folder)
built, _ = make(True)
check('a build reads a folder that joined from source', built.has_hooks(settings(folder)))
check('and adds no second set of hooks', not built.ensure_hooks(json.load(open(settings(folder), encoding='utf-8'))))

print('\n%s' % ('ALL OK' if not fails else 'FAILED: ' + ', '.join(fails)))
sys.exit(1 if fails else 0)
