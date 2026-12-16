# website-cloner

A Python tool that saves a website for offline viewing: pages, images, CSS, fonts and scripts, with links rewritten to point at the local copies.

## What it does

`clone_site.py` runs in three stages:

1. **Crawl:** downloads everything named in HTML and CSS. Standard library only.
2. **Capture:** drives Chrome through each page at three screen sizes, scrolling, hovering and opening menus. It saves responses that only JavaScript requests.
3. **Verify:** replays the copy offline, re-downloads anything missing, and records what still differs from the live site.

Output goes to `clones/<site>/`, plus a `.zip` of the same folder. `_clone/manifest.json` lists what was saved and what failed. Saved pages install a service worker (`clone-sw.js`), so URLs that scripts build at runtime also work. It needs `http://localhost` or `https://` to run.

## Usage

```bash
python3 clone_site.py https://example.com
```

Options:

```bash
python3 clone_site.py https://example.com --no-browser                # plain crawl: fast, misses what scripts load
python3 clone_site.py https://example.com --max-pages 500 --depth 20  # very large sites
python3 clone_site.py https://example.com --respect-robots            # honour robots.txt
```

## Setup (capture and verify only)

```bash
python3 -m venv .venv
.venv/bin/pip install playwright
.venv/bin/playwright install chromium   # skip if Google Chrome is installed
```

## Use it responsibly

Only copy sites you have the right to copy. `--respect-robots` is available for polite crawling.

## Files

| File | Purpose |
| :-- | :-- |
| `clone_site.py` | The cloner |
| `test_clone_site.py` | Tests |
| `RUN.md` | Shorter run notes |
