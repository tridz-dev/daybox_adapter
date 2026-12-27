# Guide graphics

Sources for the images in [GETTING_STARTED.md](../GETTING_STARTED.md): the table graphics (`g-*.png`) and the framed
screenshot banners (`b-*.png`) in `docs/images/`.

- `pages/*.html`: one page per image, 1600 CSS px wide, using `style.css`. `<icon name="...">` tags are filled from
  `icons.json` (Lucide, ISC licence). `<meta name="dsf">` sets the pixel ratio of the PNG.
- Banners frame the raw screenshots `docs/images/01-*.png` to `10-*.png`; crops are set per page with `object-view-box`.
- `build.py`: renders the pages with Playwright and Chromium and writes optimised PNGs to `docs/images/`.

Regenerate (Inter fonts from https://rsms.me/inter: `Inter-Regular.ttf`, `Inter-Medium.ttf`, `Inter-SemiBold.ttf`):

```sh
uv run --no-project --with pillow --with playwright --with imagequant \
  python docs/design/build.py --fonts /path/to/inter [--only g-steps,b-setup] [--chromium /path/to/chrome]
```

Without `uv`: `pip install pillow playwright imagequant && playwright install chromium`, then run `build.py` the same way.
Style: navy gradient `#0e1630` to `#1c3478`, Inter, translucent cards with a 1px light border, Lucide line icons in
`#8fb4ff`, no emojis. When a fact changes in the guide, change the matching page too, and its image `alt` text.
