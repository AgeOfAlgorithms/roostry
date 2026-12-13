#!/usr/bin/env python
"""roostry.py - Roostry as one program (what the release builds run; from source it works the same way).

    Roostry                 the hub with its window (Windows) / the hub, with the page opened in the browser (Linux)
    Roostry serve           the hub without a window
    Roostry hub ...         the agents' chat command        (from source: python tools/hub.py ...)
    Roostry turn ...        the queue command               (from source: python tools/turn.py ...)
    Roostry mcp             the MCP server, for agents that join through MCP
    Roostry hook <event>    the Claude Code hooks (the Connect tab installs them)
    Roostry --version

A build sets ROOSTRY_EXE to itself, so the commands it writes for agents (hooks, MCP entries, instructions) call
this program instead of a Python script.
"""
import os
import runpy
import sys

# (the stdlib the scripts below use: a frozen build only carries what is imported somewhere it can see)
import asyncio, base64, configparser, csv, ctypes, datetime, glob, hashlib, html, io, json, math, random, re, shutil  # noqa: E401,F401
import socket, sqlite3, subprocess, tempfile, threading, time, urllib.error, urllib.parse, urllib.request  # noqa: E401,F401
import uuid, webbrowser, xml.etree.ElementTree  # noqa: E401,F401

VERSION = '0.4.0'
FROZEN = getattr(sys, 'frozen', False)
BASE = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = {'hub': ('tools', 'hub.py'), 'turn': ('tools', 'turn.py'), 'mcp': ('hub', 'mcp_server.py'),
           'hook': ('tools', 'hub_hook.py')}


def run(folder, name, args):
    path = os.path.join(BASE, folder, name)
    sys.argv = [path] + args
    for d in (os.path.join(BASE, 'hub'), os.path.join(BASE, 'tools')):
        if d not in sys.path:
            sys.path.insert(0, d)
    runpy.run_path(path, run_name='__main__')


def main():
    if FROZEN:                                       # (a build: two programs in one folder - the app, and the console
        here, ext = os.path.dirname(sys.executable), '.exe' if os.name == 'nt' else ''    #  one agents run)
        cli = os.path.join(here, 'roostry-cli' + ext)
        os.environ.setdefault('ROOSTRY_EXE', cli if os.path.exists(cli) else sys.executable)
        os.environ.setdefault('ROOSTRY_APP', os.path.join(here, 'Roostry' + ext))
    a = sys.argv[1:]
    if a[:1] in (['--version'], ['-V']):
        print('Roostry', VERSION)
        return
    if a[:1] in (['--help'], ['-h']):
        print(__doc__)
        return
    if a and a[0] in SCRIPTS:
        run(*SCRIPTS[a[0]], a[1:])
    elif a[:1] == ['run'] and len(a) >= 2:              # (a harness adapter's script: the build has no Python of its own)
        sys.argv = a[1:]
        runpy.run_path(a[1], run_name='__main__')
    elif a[:1] == ['serve']:
        run('hub', 'hub.py', a[1:])
    else:
        run('hub', 'hub.py', ['--window'] + a)


if __name__ == '__main__':
    main()
