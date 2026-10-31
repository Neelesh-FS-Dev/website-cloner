# Clone a website from a web page

Start the page once:

```bash
python3 webui.py
```

Open http://127.0.0.1:8700, paste a URL, press Clone. The output appears live, and finished clones are listed
underneath with `open` (serves the clone on its own port) and `zip` (downloads it). It runs one clone at a time.
Stop it with Ctrl+C.

This page runs on this computer only: cloning needs Chromium and a writable disk.

# Clone a website from the terminal

From this folder, run:

```bash
python3 clone_site.py https://example.com
```

Replace the URL with the site you want. Copy only sites you have the right to copy.

The terminal shows every step and page as it runs. When it finishes, the zip is at `clones/<site>.zip`, next to an
unpacked `clones/<site>/` folder. The last lines tell you how to view the clone.

Optional:

```bash
python3 clone_site.py https://example.com --no-browser                # plain crawl: fast, misses what scripts load
python3 clone_site.py https://example.com --max-pages 500 --depth 20  # for very large sites
```

Setup is only needed once per computer, and is already done on this one:

```bash
python3 -m venv .venv
.venv/bin/pip install playwright
.venv/bin/playwright install chromium   # skip if Google Chrome is installed
```

# Read the result

The last lines of the output are the result of an offline replay. `_clone/manifest.json` has the details under `replay`:

- `missing`: files the clone asked for and could not get
- `page_errors`: script errors on each page
- `differences_from_live`: pages whose element, image, font, canvas or video counts differ from the live site

`dropped_by_limits` above zero means `--max-pages` or `--max-assets` cut the copy short.

# What is in a clone

```
index.html, about.html, shop-bag.html...   every page, flat
css/ js/ images/ fonts/ media/             stylesheets, scripts, pictures, fonts, video and audio
files/                                     anything else, such as JSON
clone-sw.js                                service worker, which must stay at the top level
_clone/                                    map.json, manifest.json and saved server replies
```

# View a clone

The clone needs a web server, because its service worker does not run from `file://`.

```bash
python3 -m http.server 8765 --directory clones/kreme-template.webflow.io
```

Open http://localhost:8765/. The page reloads once on the first visit, when the service worker takes over.

# What cannot be copied

- Anything the server decides: search, checkout, logins, sending forms. Replay returns the answers recorded during capture.
- WebSockets and live data. They show what they showed during capture, or nothing.
- Content behind a login, or on sites that block automated browsers.
- Video embedded from YouTube or Vimeo.
- Interactions the crawler never triggers, such as multi-step quizzes or anything needing typed input.

# Run the tests

```bash
.venv/bin/python -m unittest test_clone_site test_webui
```
