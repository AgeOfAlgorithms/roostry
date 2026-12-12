"""backup.py - a copy of the hub's data once a day, the last few kept.

Everything the hub knows (rooms, messages, agents, the queue's history, schedules, accounts) is in one SQLite file,
<data>/hub.db. Once a day, and at the first start of a day, a copy goes to <data>/backups/hub-YYYY-MM-DD.db, made
with SQLite's own backup call: safe while the hub runs, and the copy is one whole file with no -wal beside it.
config.json (the user's choices) is copied next to it. The newest KEEP days stay, older ones are deleted.

Not copied: <data>/uploads (what was attached in chat: can be large) and anything secret that lives beside the
database as its own file.

To go back to a copy: close Roostry, put the copy in place of <data>/hub.db, delete hub.db-wal and hub.db-shm if
they are there, start Roostry.

config.json: "backup": false switches it off, "backup_keep": N keeps N days (default 7). The Settings page sets both
(GET and POST /api/backup).
"""
import asyncio
import json
import os
import re
import shutil
import sqlite3
import time

KEEP, MOST = 7, 365
NAME = re.compile(r'^(hub|config)-(\d{4}-\d{2}-\d{2})\.(db|json)$')


class Backup:
    def __init__(self, hub, data, log=print):
        self.hub, self.data, self.log = hub, data, log
        self.folder = os.path.join(data, 'backups')

    def cfg(self):
        try:
            return json.load(open(os.path.join(self.data, 'config.json'), encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def due(self, day=None):
        cfg = self.cfg()
        if cfg.get('backup') is False:
            return False
        return not os.path.exists(os.path.join(self.folder, 'hub-%s.db' % (day or time.strftime('%Y-%m-%d'))))

    def run(self, day=None):
        """today's copy (replacing an earlier one of today); -> its path. The newest days are kept, the rest go."""
        day = day or time.strftime('%Y-%m-%d')
        os.makedirs(self.folder, exist_ok=True)
        dst, tmp = os.path.join(self.folder, 'hub-%s.db' % day), os.path.join(self.folder, 'hub-%s.db.part' % day)
        if os.path.exists(tmp):
            os.remove(tmp)
        src = sqlite3.connect(os.path.join(self.data, 'hub.db'))     # (its own connection: what is committed, no more)
        out = sqlite3.connect(tmp)
        try:
            src.backup(out)
            out.execute('PRAGMA journal_mode=DELETE')     # (the copy is one plain file: nothing beside it to lose)
            ok = out.execute('PRAGMA integrity_check').fetchone()[0]
        finally:
            out.close()
            src.close()
        if ok != 'ok':
            os.remove(tmp)
            raise RuntimeError('the copy did not pass its check: %s' % ok)
        os.replace(tmp, dst)
        cfg = os.path.join(self.data, 'config.json')
        if os.path.exists(cfg):
            shutil.copyfile(cfg, os.path.join(self.folder, 'config-%s.json' % day))
        self.prune()
        try:                                   # (the write-ahead log is folded back into the database: it only grows
            self.hub.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')   # otherwise, since the hub never closes the file)
        except sqlite3.Error:
            pass
        return dst

    def keep(self):
        keep = self.cfg().get('backup_keep', KEEP)
        return min(keep, MOST) if isinstance(keep, int) and not isinstance(keep, bool) and keep > 0 else KEEP

    def days(self):
        """the days there is a copy of, newest first"""
        if not os.path.isdir(self.folder):
            return []
        return sorted({m.group(2) for m in map(NAME.match, os.listdir(self.folder)) if m and m.group(1) == 'hub'},
                      reverse=True)

    def info(self):
        """what the Settings page shows"""
        days, size = self.days(), 0
        for d in days:
            try:
                size += os.path.getsize(os.path.join(self.folder, 'hub-%s.db' % d))
            except OSError:
                pass
        return {'on': self.cfg().get('backup') is not False, 'keep': self.keep(), 'most': MOST,
                'folder': self.folder.replace(os.sep, '/'), 'days': days, 'kb': size // 1024}

    def set(self, on=None, keep=None):
        """the Settings page's choices, written to config.json and applied at once: fewer days kept drops the older
        copies now, and switching it on makes today's copy when there is none"""
        cfg = self.cfg()
        if on is not None:
            cfg['backup'] = bool(on)
        if keep is not None:
            cfg['backup_keep'] = max(1, min(MOST, int(keep)))
        json.dump(cfg, open(os.path.join(self.data, 'config.json'), 'w', encoding='utf-8'), indent=2)
        if os.path.isdir(self.folder):
            self.prune()
        self.once()
        return self.info()

    def routes(self):
        from aiohttp import web

        async def get(_):
            return web.json_response(self.info(), headers={'Cache-Control': 'no-store'})

        async def post(req):
            if req.headers.get('X-Hub') != '1':               # (a plain web page cannot send this header)
                return web.json_response({'ok': False}, status=403)
            b = await req.json()
            try:
                return web.json_response(dict(self.set(b.get('on'), b.get('keep')), ok=True))
            except (TypeError, ValueError):
                return web.json_response({'ok': False, 'error': 'the number of days is not a number'}, status=400)

        return [web.get('/api/backup', get), web.post('/api/backup', post)]

    def prune(self):
        keep = self.keep()
        days = sorted({m.group(2) for m in map(NAME.match, os.listdir(self.folder)) if m}, reverse=True)
        for f in os.listdir(self.folder):
            m = NAME.match(f)
            if m and m.group(2) in days[keep:]:
                os.remove(os.path.join(self.folder, f))

    def once(self):
        if not self.due():
            return None
        try:
            path = self.run()
            self.log('backup: %s (%d KB)' % (path, os.path.getsize(path) // 1024))
            return path
        except Exception as e:                 # (a backup that fails must not take the hub with it; the log says why)
            self.log('backup failed:', repr(e))
            return None

    async def loop(self):
        """at the hub's start and then every half hour: today's copy, when there is none yet"""
        while True:
            self.once()
            await asyncio.sleep(1800)
