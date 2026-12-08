#!/usr/bin/env python
"""make_icon.py - Roostry's icon files, from the mark in hub/brand/ (Ami, the hub's pigeon, in flight on a dark green
tile with a thin white outline: the user's pick, 2026-12-08; before it, two birds on one perch, Pine & Ochre). Writes

    hub/logo.svg       the mark on its tile (the hub's own picture in chat)
    hub/icon.png       the same, 256 px
    hub/roostry.ico    16 to 256 px (the window, the shortcut, the taskbar): the 16-24 px sizes from the tile tuned for
                       16 px (a heavier outline, one wing bar, no head tuft), the rest from the full tile
    and prints the page's own copy of the mark (ui.html, .brand: the tile, the same in both themes) with --page

    python hub/make_icon.py [--page]   (needs Pillow, and Edge, Chrome or Chromium, which draws the SVGs into PNGs)
The README shows docs/roostry-lockup-light.svg / -dark.svg (the mark with the name; its letters are shapes).
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BRAND = os.path.join(HERE, 'brand')
ICO = 'roostry.ico'
EDGE = r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'


def page_mark():
    """the tile as one line for the page (its ids renamed: the page has other SVGs)"""
    svg = open(os.path.join(BRAND, 'roostry-icon-tile-light.svg'), encoding='utf-8').read()
    body = re.sub(r'\s*\n\s*', '', svg.split('>', 1)[1].rsplit('</svg>', 1)[0])
    body = body.replace('id="rt-', 'id="brand-').replace('url(#rt-', 'url(#brand-')
    return '<svg viewBox="0 0 128 128" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">%s</svg>' % body


def browser():
    """a Chromium-family browser that can draw a page into a PNG: Edge where Windows keeps it, else one on PATH"""
    if os.path.isfile(EDGE):
        return EDGE
    for name in ('msedge', 'microsoft-edge', 'google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'chrome'):
        found = shutil.which(name)
        if found:
            return found
    sys.exit('make_icon.py needs Edge, Chrome or Chromium to draw the SVGs')


def render(svg_file, size, out):
    """an SVG drawn by the browser into a PNG with a transparent background"""
    edge = browser()
    svg = open(svg_file, encoding='utf-8').read().replace('<svg ', '<svg width="%d" height="%d" ' % (size, size), 1)
    with tempfile.TemporaryDirectory() as d:
        page = os.path.join(d, 'm.html')
        open(page, 'w', encoding='utf-8').write('<html><body style="margin:0">%s</body></html>' % svg)
        subprocess.run([edge, '--headless=new', '--disable-gpu', '--hide-scrollbars', '--default-background-color=00000000',
                        '--window-size=%d,%d' % (size, size), '--user-data-dir=' + os.path.join(d, 'p'),
                        '--screenshot=' + out, 'file:///' + page.replace(os.sep, '/').lstrip('/')], capture_output=True,
                       timeout=60)
    if not os.path.isfile(out):
        sys.exit('%s did not draw %s' % (edge, svg_file))


def main():
    if '--page' in sys.argv:
        print(page_mark())
        return
    from PIL import Image
    tile, small = os.path.join(BRAND, 'roostry-icon-tile-light.svg'), os.path.join(BRAND, 'roostry-icon-16px-tile-light.svg')
    shutil.copyfile(tile, os.path.join(HERE, 'logo.svg'))
    with tempfile.TemporaryDirectory() as d:
        render(tile, 512, os.path.join(d, 'big.png'))
        render(small, 128, os.path.join(d, 'small.png'))
        big = Image.open(os.path.join(d, 'big.png')).convert('RGBA')
        tiny = Image.open(os.path.join(d, 'small.png')).convert('RGBA')
    big.resize((256, 256), Image.LANCZOS).save(os.path.join(HERE, 'icon.png'))
    frames = [(tiny if s <= 24 else big).resize((s, s), Image.LANCZOS) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)]
    frames[-1].save(os.path.join(HERE, ICO), format='ICO', sizes=[f.size for f in frames], append_images=frames[:-1])
    for name in ('roostry-lockup-light.svg', 'roostry-lockup-dark.svg'):
        shutil.copyfile(os.path.join(BRAND, name), os.path.join(os.path.dirname(HERE), 'docs', name))
    print('logo.svg, icon.png, %s, docs/roostry-lockup-*.svg written' % ICO)


if __name__ == '__main__':
    main()
