#!/usr/bin/env python3
"""Render the getting-started graphics (g-*) and screenshot banners (b-*) to docs/images.

Each page in docs/design/pages/ is plain HTML that uses ../style.css. Before rendering, this script
replaces <icon name="..."></icon> with the Lucide SVG from icons.json and injects @font-face rules for
Inter from --fonts. Pages are 1600 CSS px wide; <meta name="dsf"> sets the pixel ratio (graphics 2x,
banners chosen so the screenshots stay close to their native size). The PNG is then reduced to a
256-colour palette when that keeps it visually clean, and the smaller file is kept.

Needs: Python 3, Pillow, Playwright for Python with Chromium (`playwright install chromium`), and
optionally imagequant for smaller, cleaner PNGs. One way to get all of them:
  uv run --no-project --with pillow --with playwright --with imagequant python docs/design/build.py --fonts DIR

Usage:
  python3 docs/design/build.py --fonts /path/to/inter-fonts            # all pages
  python3 docs/design/build.py --fonts DIR --only g-steps,b-setup      # some pages
  python3 docs/design/build.py --fonts DIR --chromium /path/to/chrome  # a specific browser

The fonts dir must hold Inter-Regular.ttf, Inter-Medium.ttf and Inter-SemiBold.ttf (https://rsms.me/inter).
"""
import argparse, io, json, re, sys, tempfile
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PAGES = HERE / 'pages'
OUT = HERE.parent / 'images'


def font_css(fonts: Path) -> str:
    faces = [('Regular', 400), ('Medium', 500), ('SemiBold', 600)]
    css = []
    for name, weight in faces:
        f = fonts / f'Inter-{name}.ttf'
        if not f.exists():
            sys.exit(f'missing font: {f}')
        css.append(f'@font-face{{font-family:I;src:url({f.as_uri()});font-weight:{weight}}}')
    return ''.join(css)


def expand_icons(html: str, icons: dict) -> str:
    def sub(m):
        name = m.group(1)
        if name not in icons:
            sys.exit(f'unknown icon: {name} (add it to icons.json)')
        return f'<svg viewBox="0 0 24 24" aria-hidden="true">{icons[name]}</svg>'
    return re.sub(r'<icon name="([\w-]+)"></icon>', sub, html)


def optimise(png: bytes, dest: Path) -> int:
    """Keep the smaller of a lossless PNG and a 256-colour palette PNG.

    libimagequant (`pip install imagequant`) keeps small accents such as the window buttons true to
    colour; without it, Pillow's median cut is used (fine for the graphics, slightly duller accents).
    """
    im = Image.open(io.BytesIO(png)).convert('RGB')
    full = io.BytesIO(); im.save(full, 'PNG', optimize=True)
    try:
        import imagequant
        q = imagequant.quantize_pil_image(im.convert('RGBA'), dithering_level=1.0, max_colors=256)
    except ImportError:
        q = im.quantize(256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    pal = io.BytesIO(); q.save(pal, 'PNG', optimize=True)
    data = min(full.getvalue(), pal.getvalue(), key=len)
    dest.write_bytes(data)
    return len(data)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--fonts', required=True, type=Path, help='folder with Inter-*.ttf')
    ap.add_argument('--only', default='', help='comma-separated page names (without .html)')
    ap.add_argument('--out', type=Path, default=OUT, help='output folder (default docs/images)')
    ap.add_argument('--chromium', default=None, help='path to a Chromium/Chrome binary (default: Playwright bundled)')
    ap.add_argument('--lossless', action='store_true', help='skip the 256-colour palette step')
    a = ap.parse_args()

    icons = json.loads((HERE / 'icons.json').read_text())['icons']
    fonts = font_css(a.fonts.resolve())
    names = [n for n in a.only.split(',') if n] or sorted(p.stem for p in PAGES.glob('*.html'))
    a.out.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw, tempfile.TemporaryDirectory(dir=PAGES) as tmp:
        browser = pw.chromium.launch(executable_path=a.chromium) if a.chromium else pw.chromium.launch()
        for name in names:
            src = (PAGES / f'{name}.html').read_text()
            m = re.search(r'<meta name="dsf" content="([\d.]+)">', src)
            dsf = float(m.group(1)) if m else 2.0
            html = expand_icons(src, icons).replace('<link rel="stylesheet" href="../style.css">',
                                                    f'<link rel="stylesheet" href="../../style.css"><style>{fonts}</style>')
            # temp page sits one level deeper, so relative paths gain a ../
            html = html.replace('src="../../images/', 'src="../../../images/')
            page_file = Path(tmp) / f'{name}.html'
            page_file.write_text(html)
            ctx = browser.new_context(viewport={'width': 1600, 'height': 100}, device_scale_factor=dsf)
            page = ctx.new_page()
            page.goto(page_file.as_uri())
            page.evaluate('document.fonts.ready')
            page.wait_for_load_state('networkidle')
            page.wait_for_timeout(200)
            png = page.screenshot(full_page=True)
            ctx.close()
            dest = a.out / f'{name}.png'
            if a.lossless:
                dest.write_bytes(png); size = len(png)
            else:
                size = optimise(png, dest)
            w, h = Image.open(dest).size
            print(f'{dest.name:28s} {w}x{h}  {size/1024:.0f} KB')
        browser.close()


if __name__ == '__main__':
    main()
