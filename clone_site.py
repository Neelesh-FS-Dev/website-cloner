#!/usr/bin/env python3
"""Clone a website for offline viewing: pages, images, CSS, fonts and scripts.

Links between saved pages and files are rewritten to point at the local copies.
Output is a folder, a report in _clone/manifest.json of what was saved and what failed,
and a .zip of the folder.

Usage:
  python3 clone_site.py https://example.com
  python3 clone_site.py https://example.com --max-pages 200 --depth 4 --workers 12 --respect-robots
  python3 clone_site.py https://example.com --no-browser

Three stages:
  crawl    downloads everything named in HTML and CSS (standard library only)
  capture  drives real Chrome through each page at three screen sizes, scrolling, hovering and
           opening menus, and saves every response, including ones only JavaScript asks for
  verify   replays the copy offline, re-downloads anything it asked for that is missing, and
           records what still differs from the live site in _clone/manifest.json

capture and verify need Playwright (see RUN.md). --no-browser skips them.
Saved pages install clone-sw.js, a service worker that answers every request from the saved
files, so URLs that scripts build at runtime work too. It needs http://localhost or https://.

Layout: pages are .html files at the top, every other file goes in css/, js/, images/, fonts/,
media/ or files/, whichever host it came from. _clone/ holds what replay needs, and clone-sw.js
stays at the top because a service worker only covers the folder it is in.
Copy only sites you have the right to copy.
"""
import argparse
import functools
import hashlib
import html
import http.client
import http.server
import importlib.util
import json
import mimetypes
import os
import posixpath
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit

# a real browser's, because CDNs choose font and image formats from it
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0.0.0 Safari/537.36")
ROBOTS_TOKEN = "website-cloner"
# "#" and "%23" name something inside the same document: url(#clip), or url(%23a) within an inline SVG
SKIP_SCHEMES = ("data:", "javascript:", "mailto:", "tel:", "blob:", "about:", "#", "%23")
ASSET_LINK_RELS = {"stylesheet", "icon", "preload", "modulepreload", "manifest", "prefetch", "mask-icon",
                   "apple-touch-icon", "apple-touch-icon-precomposed"}
URL_ATTRS = ("src", "href", "xlink:href", "poster", "data-src", "data-lazy-src")
SRCSET_ATTRS = ("srcset", "data-srcset")
RETRY_CODES = (429, 500, 502, 503, 504)
HTML_EXTS = ("", ".html", ".htm")
URL_SAFE = "/%:@!$&'()*+,;="  # everything RFC 3986 allows in a path, so only the illegal characters are encoded
ASSET_EXTS = "png|jpe?g|gif|webp|avif|svg|ico|mp4|webm|mov|m3u8|mp3|wav|ogg|woff2?|ttf|otf|json|glb|gltf|hdr|ktx2|wasm|riv|lottie"
VIEWPORTS = (("desktop", 1440, 900, 2), ("tablet", 820, 1180, 1), ("mobile", 390, 844, 3))
ASSET_FOLDERS = {
    "css": ("css",), "js": ("js", "mjs"), "fonts": ("woff", "woff2", "ttf", "otf", "eot"),
    "images": ("png", "jpg", "jpeg", "gif", "webp", "avif", "svg", "ico", "bmp"),
    "media": ("mp4", "webm", "mov", "mp3", "wav", "ogg", "m3u8", "ts"),
}
MAX_SCROLL_STEPS = 400  # shortcut: about 250 screens, so infinite-scroll pages stop there and anything lower is lost; raise it if a long page still misses content
MAX_VERIFY_ROUNDS = 3

CSS_URL = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""")  # a quoted url may hold ( ) ' or ", as in url("a (1).png")
CSS_IMPORT = re.compile(r"""(@import\s+)(['"])([^'"]+)\2""")
TAG = re.compile(r"""<[a-zA-Z](?:[^>"']|"[^"]*"|'[^']*')*>""")
DROP_TAG = re.compile(r"<base\b[^>]*>|<meta[^>]*content-security-policy[^>]*>", re.I)
ATTR = re.compile(r"""(\s[\w:-]+\s*=\s*)(?:(["'])(.*?)\2|([^\s"'>]+))""", re.S)
KEEP_BODY = re.compile(r"""(?P<open><(?P<tag>script|textarea)\b(?:[^>"']|"[^"]*"|'[^']*')*>)(?P<body>.*?)</(?P=tag)\s*>|<!--.*?-->""", re.S | re.I)
STYLE_BLOCK = re.compile(r"(<style\b[^>]*>)(.*?)(</style>)", re.S | re.I)
META_CHARSET = re.compile(r"""(<meta[^>]*charset=["']?|@charset\s+["'])([\w-]+)""", re.I)
SNIFF_CHARSET = re.compile(META_CHARSET.pattern.encode(), re.I)
SRCSET_EXTS = ("png", "jpg", "jpeg", "webp", "avif", "gif", "svg")
# plain commas are legal inside srcset URLs, so split only on ", ", after a descriptor, or after an image name
SRCSET_SPLIT = re.compile(r",\s+|(?<=\d[wx]),|(?:" + "|".join(rf"(?<=\.{e})" for e in SRCSET_EXTS) + r"),", re.I)
DATA_URL = re.compile(rf"""[^\s,"'<>]+\.(?:{ASSET_EXTS})(?:\?\S*)?""", re.I)
JS_URL = re.compile(rf"""["'`]((?:https?:)?[^"'`\s<>(){{}}]+\.(?:{ASSET_EXTS})(?:\?[^"'`\s]*)?)["'`]""", re.I)
HEAD_TAG = re.compile(r"<head\b[^>]*>", re.I)
OPENING_TAG = re.compile(r"<html\b[^>]*>|<!doctype[^>]*>", re.I)

SW_BOOTSTRAP = """<script>(function(){%svar s=navigator.serviceWorker;if(!s||location.protocol=="file:")return;
if(!s.controller)s.addEventListener("controllerchange",function(){location.reload()});
s.register("%s");s.register=function(){return new Promise(function(){})}})()</script>"""

SERVICE_WORKER = r"""// Answers every request from the saved files, so URLs that scripts build at runtime work.
const map = fetch("_clone/map.json").then(r => r.json());
const scope = new URL(registration.scope);
const loose = map.then(m => {
  const out = {};
  for (const [url, file] of Object.entries(m.urls)) out[url.split("?")[0]] ??= file;
  return out;
});
const names = map.then(m => {
  const out = {};
  for (const file of Object.keys(m.types)) out[file.split("/").pop()] ??= file;
  return out;
});
addEventListener("install", () => skipWaiting());
addEventListener("activate", e => e.waitUntil(clients.claim()));
addEventListener("fetch", e => e.respondWith(e.request.mode === "navigate" ? page(e.request) : serve(e.request)));

// Serves each page at its original address, which a static file server cannot do for /about.
async function page(req) {
  const m = await map, url = new URL(req.url);
  if (url.origin !== scope.origin || !url.pathname.startsWith(scope.pathname)) return fetch(req);
  const path = url.pathname.slice(scope.pathname.length) + url.search;
  const file = m.pages[path];
  if (file) return new Response(await (await fetch(fileUrl(file))).blob(), {headers: {"content-type": "text/html"}});
  const other = path.endsWith("/") ? path.slice(0, -1) : path + "/";
  return other in m.pages ? Response.redirect(new URL(other, scope)) : fetch(req);
}

const fileUrl = file => new URL(file.split("/").map(encodeURIComponent).join("/"), scope);

async function find(m, req, key) {
  if (req.method === "GET") return m.urls[key] ?? (await loose)[key.split("?")[0]];
  const bodies = m.posts[req.method + " " + key];
  if (bodies) return bodies[await req.clone().text()] ?? Object.values(bodies)[0];
}

async function serve(req) {
  const m = await map, url = new URL(req.url);
  url.hash = "";
  const local = url.origin === scope.origin && url.pathname.startsWith(scope.pathname);
  const path = local ? url.pathname.slice(scope.pathname.length) : "";
  if (path === "_clone/map.json") return fetch(req);
  const key = local ? new URL(path + url.search, m.start).href : url.href;
  let file = await find(m, req, key);
  const name = decodeURIComponent(path);
  if (!file && local && name in m.types) file = name;
  // a script in js/ importing "../chunks/a.js" means js/a.js now. shortcut: matches by file name, so two
  // files with one name could swap; upgrade to resolving against the importing script if that ever happens
  if (!file && local) file = (await names)[name.split("/").pop()];
  if (!file) return local ? fetch(req) : new Response("", {status: 404, statusText: "not in clone"});
  // saved CSS has relative links, which only work from where it is saved, not its original address
  if (!local && (m.types[file] || "").includes("css")) return Response.redirect(fileUrl(file));
  const res = await fetch(fileUrl(file));
  if (!res.ok) return res;
  const blob = await res.blob();
  const headers = {...m.headers[file], "content-type": m.types[file] || blob.type, "accept-ranges": "bytes"};
  const range = /bytes=(\d+)-(\d*)/.exec(req.headers.get("range") || "");
  if (!range) return new Response(blob, {headers});
  const from = +range[1], to = range[2] ? +range[2] + 1 : blob.size;
  headers["content-range"] = `bytes ${from}-${to - 1}/${blob.size}`;  // Safari will not play video without this
  return new Response(blob.slice(from, to), {status: 206, headers});
}
"""

# points on the elements in view, so hover effects, cursor trails and tilt cards all fire
HOVER_POINTS = """() => [...document.querySelectorAll(
  'a,button,img,video,canvas,[role=button],[data-w-id],[onmouseover],[class*=hover i],[class*=card i]')]
  .map(e => e.getBoundingClientRect())
  .filter(r => r.width && r.bottom > 0 && r.top < innerHeight)
  .slice(0, 12).map(r => [r.x + r.width / 2, Math.min(r.y + r.height / 2, innerHeight - 1)])"""

# only controls that reveal content: never links, submit buttons or anything that could buy or send
OPEN_DISCLOSURES = """() => { for (const e of [...document.querySelectorAll(
  'summary,[aria-expanded],[role=tab],[aria-haspopup],.w-tab-link,.w-dropdown-toggle,[data-toggle],[data-bs-toggle]')]
  .filter(e => !e.closest('a[href]:not([href^="#"]),[type=submit]')).slice(0, 25)) e.click() }"""

PAGE_STATS = """() => ({
  nodes: document.querySelectorAll('*').length,
  height: document.documentElement.scrollHeight,
  images: document.images.length,
  fonts: [...document.fonts].filter(f => f.status === 'loaded').length,
  canvases: document.querySelectorAll('canvas').length,
  videos: document.querySelectorAll('video').length,
  // elements whose CSS declares motion: counted from the cascade, not from what is running, so it does not
  // depend on when we look. A stylesheet we failed to save shows up here as a drop.
  animated: [...document.querySelectorAll('*')].filter(e => {
    const s = getComputedStyle(e);
    return s.animationName !== 'none' || parseFloat(s.transitionDuration) > 0;
  }).length,
  brokenImages: [...document.images].filter(i => i.complete && !i.naturalWidth && i.getAttribute('src'))
    .map(i => i.currentSrc || i.src),
})"""


@dataclass
class Options:
    max_pages: int = 200
    max_depth: int = 10
    max_assets: int = 20000
    max_bytes: int = 32 * 1024 * 1024
    workers: int = 8
    timeout: float = 20
    respect_robots: bool = False
    verbose: bool = False
    browser: bool = False


class Scanner(HTMLParser):
    """Collects the files and the links an HTML document refers to."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.base = None
        self.assets = []
        self.links = []
        self.maybes = []  # URL-shaped values that may just be labels, like data-title="package.json"

    def handle_starttag(self, tag, attrs):
        values = {name: value for name, value in attrs if value}
        if tag == "base" and self.base is None:
            self.base = values.get("href")
        if tag in ("a", "area") and "href" in values:
            self.links.append(values["href"])
        if tag in ("use", "image"):  # icon sprites: <use href="sprite.svg#menu">
            self.assets += [values[name] for name in ("href", "xlink:href") if name in values][:1]
        if tag == "link" and "href" in values and set(values.get("rel", "").lower().split()) & ASSET_LINK_RELS:
            self.assets.append(values["href"])
        self.assets += [values[name] for name in ("src", "poster", "data-src", "data-lazy-src") if name in values]
        for name in SRCSET_ATTRS:
            if name in values:
                self.assets += srcset_urls(values[name])
        if "style" in values:
            self.assets += css_refs(values["style"])
        for name, value in values.items():  # lazy loaders and sliders use many data-* names: data-bg, data-video-urls...
            if name.startswith("data-") and name not in SRCSET_ATTRS:
                self.maybes += [part.strip() for part in value.split(",") if DATA_URL.fullmatch(part.strip())]


def decode(data, ctype):
    match = re.search(r"charset=([\w-]+)", ctype or "", re.I)
    sniffed = SNIFF_CHARSET.search(data[:2048])
    charset = match[1] if match else sniffed[2].decode() if sniffed else "utf-8"
    try:
        return data.decode(charset, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def absolute(base, raw):
    """The http(s) URL a reference points at, without its #fragment, or None."""
    raw = raw.strip()
    if not raw or raw.startswith(SKIP_SCHEMES):
        return None
    parts = urlsplit(urldefrag(urljoin(base, raw))[0])
    if parts.scheme not in ("http", "https"):
        return None
    # One spelling per URL. A space or a quote written literally in HTML or CSS is legal there but not in a
    # URL: unencoded it becomes a second key for a file we already have, and urllib refuses to fetch it.
    # "%" stays safe so an already-encoded URL is not encoded twice.
    return parts._replace(path=quote(parts.path, safe=URL_SAFE) or "/",  # example.com and example.com/ are one page
                          query=quote(parts.query, safe=URL_SAFE + "?")).geturl()


def with_query_hash(name, url):
    query = urlsplit(url).query
    if not query:
        return name
    stem, ext = posixpath.splitext(name)
    return f"{stem}-{hashlib.sha1(query.encode()).hexdigest()[:8]}{ext}"


def page_local(url):
    """Where a crawled page is saved: / -> index.html, /shop/bag -> shop-bag.html, flat and easy to read."""
    path = posixpath.normpath(unquote(urlsplit(url).path) or "/").strip("/")
    name = re.sub(r"[/\\:]+", "-", posixpath.splitext(path)[0]) or "index"
    return with_query_hash(name + ".html", url)


def asset_folder(ext, ctype):
    types = {"text/css": "css", "javascript": "js", "font": "fonts", "image": "images", "video": "media", "audio": "media"}
    for folder, exts in ASSET_FOLDERS.items():
        if ext.lstrip(".").lower() in exts:
            return folder
    return next((folder for kind, folder in types.items() if kind in (ctype or "").lower()), "files")


def asset_local(url, ctype=""):
    """Where a downloaded file is saved: a folder named for its kind, like css/style.css.

    A script that imports a file by its old path still finds it: clone-sw.js looks up the file name.
    """
    path = unquote(urlsplit(url).path) or "/"  # saved under the decoded name, e.g. "Plan de travail.png"
    name = posixpath.basename(posixpath.normpath(path).lstrip("/")) or "index"
    ext = posixpath.splitext(name)[1] or mimetypes.guess_extension((ctype or "").split(";")[0].strip()) or ""
    return posixpath.join(asset_folder(ext, ctype), with_query_hash(name if name.endswith(ext) else name + ext, url))


def address(url):
    """A page's path and query as the site wrote them: client-side routers tell /about from /about/."""
    parts = urlsplit(url)
    return unquote(parts.path).lstrip("/") + (f"?{parts.query}" if parts.query else "")


def css_refs(text):
    """URLs named in CSS url(...) and @import rules."""
    return [url for _, url in CSS_URL.findall(text)] + [url for _, _, url in CSS_IMPORT.findall(text)]


def srcset_urls(value):
    return [candidate.split()[0] for candidate in SRCSET_SPLIT.split(value) if candidate.strip()]


def rewrite_css(text, resolve):
    text = CSS_URL.sub(lambda m: f"url({m[1]}{resolve(m[2]) or m[2]}{m[1]})", text)
    return CSS_IMPORT.sub(lambda m: f"{m[1]}{m[2]}{resolve(m[3]) or m[3]}{m[2]}", text)


def rewrite_srcset(value, resolve):
    out = []
    for candidate in SRCSET_SPLIT.split(value):
        bits = candidate.split()
        if bits:
            bits[0] = resolve(bits[0]) or bits[0]
            out.append(" ".join(bits))
    return ", ".join(out)


def rewrite_html(text, resolve):
    def fix_attr(m):
        prefix, quote, raw = m[1], m[2] or '"', html.unescape(m[3] if m[2] else m[4])
        name = prefix.split("=")[0].strip().lower()
        if name == "integrity":  # rewritten CSS no longer matches its hash, and the browser would refuse it
            return ""
        if name in SRCSET_ATTRS:
            new = rewrite_srcset(raw, resolve)
        elif name == "style":
            new = rewrite_css(raw, resolve)
        elif name in URL_ATTRS:
            new = resolve(raw) or raw
        else:
            return m[0]
        return f"{prefix}{quote}{html.escape(new, quote=True)}{quote}"

    def fix_tags(part):
        return TAG.sub(lambda tag: ATTR.sub(fix_attr, tag[0]), part)

    text = DROP_TAG.sub("", text)  # links are now relative to this file, so the page's <base> would break them
    parts, at = [], 0
    for block in KEEP_BODY.finditer(text):  # a URL in script text is the service worker's job, not ours
        parts.append(fix_tags(text[at:block.start()]))
        parts.append(fix_tags(block["open"]) + block[0][block.end("open") - block.start():] if block["open"]
                     else block[0])
        at = block.end()
    text = "".join(parts) + fix_tags(text[at:])
    return STYLE_BLOCK.sub(lambda m: m[1] + rewrite_css(m[2], resolve) + m[3], text)


def fetch(url, opts):
    """Return (bytes, content type, final URL). Retries rate limits, server errors and network hiccups."""
    for attempt in range(3):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=opts.timeout) as response:
                data = response.read(opts.max_bytes + 1)
                if len(data) > opts.max_bytes:
                    raise ValueError("larger than --max-bytes")
                return data, response.headers.get("Content-Type", ""), response.geturl()
        except urllib.error.HTTPError as err:
            err.close()
            if err.code not in RETRY_CODES or attempt == 2:
                raise
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(attempt + 1)


class Cloner:
    def __init__(self, start_url, out_dir, opts):
        self.start = absolute(start_url, start_url)
        self.host = urlsplit(self.start).netloc
        self.origin = "{0}://{1}".format(*urlsplit(self.start)[:2])
        self.out = Path(out_dir)
        self.opts = opts
        self.pages = {}        # page URL -> (local path, depth)
        self.assets = {}       # file URL -> local path
        self.failed = {}       # URL -> why it was not saved
        self.documents = {}    # page URL -> (HTML text, base URL)
        self.final = {}        # page URL -> where it redirected to
        self.stylesheets = {}  # CSS URL -> (CSS text, base URL)
        self.robots = {}       # origin -> parsed robots.txt
        self.types = {}        # file URL -> content type
        self.posts = {}        # "METHOD URL" -> {request body: local path}
        self.headers = {}      # local path -> custom x-* response headers, where scripts read tokens from
        self.guesses = set()   # URLs found in script text or data-*, which may not be real
        self.live_errors = set()  # script errors the live site has too, so not the clone's fault
        self.cookies = {}      # cookies scripts can read, e.g. CSRF tokens: a worker cannot set them, so pages do
        self.taken = {}        # lowercased local path -> URL, because macOS file names ignore case
        self.pending = []      # URLs the browser found, still to download
        self.capped = 0        # URLs dropped by --max-pages or --max-assets
        self.live_stats = {}   # page URL -> PAGE_STATS on the live site
        self.replay = None     # what verify found
        self.dead = set()      # URLs the live site does not have either, so replay must not report them

    def say(self, text):
        if self.opts.verbose:
            print(text, file=sys.stderr, flush=True)

    def run(self):
        clone = (self.out / "_clone" / "manifest.json").is_file()
        if not clone and self.out.is_dir() and any(self.out.iterdir()):
            raise SystemExit(f"{self.out} already exists and is not a clone. Move it, or pass another --out.")
        if not self.allowed(self.start):
            raise SystemExit(f"robots.txt disallows {self.start}")
        try:
            fetch(self.start, self.opts)  # before the rmtree below: a run that cannot start must not lose the old clone
        except (OSError, ValueError, http.client.HTTPException) as err:
            raise SystemExit(f"Could not fetch {self.start}: {err}")
        if clone:
            shutil.rmtree(self.out)
        self.pages[self.start] = (page_local(self.start), 0)
        self.say("Downloading pages and files...")
        self.crawl([self.start])
        if self.start in self.failed:
            raise SystemExit(f"Could not fetch {self.start}: {self.failed[self.start]}")
        if self.opts.browser:
            self.say(f"Visiting {len(self.documents)} pages in Chrome: scrolling, hovering, opening menus...")
            self.stage("capture", self.capture)
        self.finish()
        if self.opts.browser:
            self.say("Testing the clone with the network cut off...")
            self.stage("verify", self.verify)
        manifest = {
            "start": self.start,
            "pages": {url: local for url, (local, _) in self.pages.items()},
            "assets": self.assets,
            "failed": self.failed,
            "dropped_by_limits": self.capped,
            "replay": self.replay,
        }
        (self.out / "_clone" / "manifest.json").write_text(json.dumps(manifest, indent=2))
        return {"pages": len(self.pages), "assets": len(self.assets), "failed": self.failed,
                "capped": self.capped, "replay": self.replay}

    def stage(self, name, step):
        """Run a browser stage. A failure here must not lose the pages already downloaded."""
        try:
            step()
        except (Exception, SystemExit) as err:
            self.failed[name] = str(err).splitlines()[0] or type(err).__name__
            self.say(f"WARNING: {name} failed ({self.failed[name]}). Keeping what was downloaded.")

    def finish(self):
        for url in self.failed:
            self.pages.pop(url, None)
            self.assets.pop(url, None)
        self.write()

    def crawl(self, queue):
        with ThreadPoolExecutor(self.opts.workers) as pool:
            while queue:
                batch, queue = queue, []
                for result in pool.map(self.get, batch):
                    queue += self.handle(*result)
                self.say(f"  {len(self.pages)} pages, {len(self.assets)} files, {len(self.failed)} failed")

    def get(self, url):
        try:
            data, ctype, final = fetch(url, self.opts)
            return url, data, ctype, final, None
        except (OSError, ValueError, http.client.HTTPException) as err:
            return url, None, None, None, str(err) or type(err).__name__

    def handle(self, url, data, ctype, final, error):
        """Record one download. Returns the new URLs it found, to fetch next."""
        if url in self.guesses and (error or "html" in ctype.lower()):
            self.assets.pop(url)
            return []
        if error:
            self.failed[url] = error
            return []
        if url == self.start:  # example.com often redirects to www.example.com, and its links name that host
            self.host = urlsplit(final).netloc
            self.origin = "{0}://{1}".format(*urlsplit(final)[:2])
        new = []
        if url in self.pages:
            if "html" in ctype.lower():
                self.final[url] = final
                new += self.scan_page(url, final, decode(data, ctype), self.pages[url][1])
            else:
                self.pages.pop(url)
                if url not in self.assets:
                    self.failed[url] = f"not an HTML page ({ctype or 'no content type'})"
                    return new
        if url in self.assets:
            self.assets[url] = asset_local(url, ctype)
            self.save(url, data)
            self.types[url] = ctype
            path, low = urlsplit(url).path.lower(), (ctype or "").lower()
            if "text/css" in low or url.endswith(".css"):
                text = decode(data, ctype)
                self.stylesheets[url] = (text, final)
                new += [u for u in (self.add_asset(final, raw) for raw in css_refs(text)) if u]
            elif "mpegurl" in low or path.endswith(".m3u8"):
                lines = decode(data, ctype).splitlines()
                new += [u for u in (self.add_asset(final, x) for x in lines if x and x[0] != "#") if u]
            elif "javascript" in low or path.endswith((".js", ".mjs")):
                # files only reached by a click or state the browser never triggered
                new += [u for u in map(self.add_guess, JS_URL.findall(decode(data, ctype))) if u]
        return new

    def save(self, url, data):
        """Write a file, renaming it if its path clashes with another file or is too long."""
        digest = hashlib.sha1(url.encode()).hexdigest()
        stem, ext = posixpath.splitext(self.assets[url])
        if self.taken.setdefault(self.assets[url].lower(), url) != url:
            self.assets[url] = f"{stem}-{digest[:8]}{ext}"
        try:
            self.write_file(self.assets[url], data)
        except OSError:
            self.assets[url] = f"_clone/renamed/{digest}{ext[:8]}"
            self.write_file(self.assets[url], data)

    def write_file(self, local, data):
        target = self.out / local
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def scan_page(self, url, final, text, depth):
        scanner = Scanner()
        scanner.feed(text)
        base = urljoin(final, scanner.base) if scanner.base else final
        self.documents[url] = (text, base)
        new = [self.add_asset(base, raw) for raw in scanner.assets + css_refs(html.unescape(text))]
        new += [self.add_guess(raw, base) for raw in scanner.maybes]
        if depth < self.opts.max_depth:
            new += [self.add_page(base, raw, depth + 1) for raw in scanner.links]
        return [u for u in new if u]

    def add_asset(self, base, raw):
        url = absolute(base, raw)
        if not url or url in self.assets or url in self.pages:
            return None
        if len(self.assets) >= self.opts.max_assets:
            self.capped += 1
            return None
        self.assets[url] = asset_local(url)
        return url

    def add_guess(self, raw, base=None):
        url = self.add_asset(base or self.origin + "/", raw)
        if url:
            self.guesses.add(url)
        return url

    def add_page(self, base, raw, depth):
        url = absolute(base, raw)
        if not url or url in self.pages or url in self.assets:
            return None
        parts = urlsplit(url)
        if parts.netloc != self.host or posixpath.splitext(parts.path)[1].lower() not in HTML_EXTS:
            return None
        if not self.allowed(url):
            return None
        if len(self.pages) >= self.opts.max_pages:
            self.capped += 1
            return None
        local = page_local(url)
        if self.taken.setdefault(local.lower(), url) != url:  # two addresses, one file name
            local = f"{local[:-5]}-{hashlib.sha1(url.encode()).hexdigest()[:8]}.html"
        self.pages[url] = (local, depth)
        return url

    def allowed(self, url):
        if not self.opts.respect_robots:
            return True
        origin = "{0}://{1}".format(*urlsplit(url)[:2])
        if origin not in self.robots:
            parser = urllib.robotparser.RobotFileParser()
            try:
                data, _, _ = fetch(origin + "/robots.txt", self.opts)
                parser.parse(data.decode("utf-8", "replace").splitlines())
            except (OSError, ValueError, http.client.HTTPException):
                parser.parse([])  # no usable robots.txt means everything is allowed
            self.robots[origin] = parser
        return self.robots[origin].can_fetch(ROBOTS_TOKEN, url)

    def write(self):
        targets = {**self.assets, **{url: local for url, (local, _) in self.pages.items()}}

        def resolver(base, source):
            here = posixpath.dirname(source) or "."

            def resolve(raw):
                url = absolute(base, raw)
                if not url:
                    return None
                fragment = "#" + raw.split("#", 1)[1] if "#" in raw else ""
                if url in self.pages:
                    path, _, query = address(self.final.get(url, url)).partition("?")
                    link = posixpath.relpath(path or ".", here)
                    link += "/" if path.endswith("/") or not path else ""
                    return quote("./" if link == "./" else link.removeprefix("./")) + (f"?{query}" if query else "") + fragment
                if url in targets:
                    return quote(posixpath.relpath(targets[url], here)) + fragment
                return url + fragment  # not saved: keep a live absolute link

            return resolve

        cookies = "".join(f"document.cookie={json.dumps(f'{k}={v};path=/')};".replace("<", "\\u003c")
                          for k, v in self.cookies.items())
        for url, (local, _) in self.pages.items():
            if url in self.documents:
                text, base = self.documents[url]
                here = address(self.final.get(url, url)).partition("?")[0]
                worker = quote(posixpath.relpath("clone-sw.js", posixpath.dirname(here) or "."))
                text = rewrite_html(text, resolver(base, here))
                head = HEAD_TAG.search(text) or OPENING_TAG.search(text)
                at = head.end() if head else 0  # a script before the doctype would switch on quirks mode
                try:
                    self.save_text(local, text[:at] + SW_BOOTSTRAP % (cookies, worker) + text[at:])
                except OSError as err:
                    self.failed[url] = str(err)
        for url, (text, base) in self.stylesheets.items():
            if url in self.assets:
                self.save_text(self.assets[url], rewrite_css(text, resolver(base, self.assets[url])))
        self.save_text("clone-sw.js", SERVICE_WORKER)
        files = {self.assets.get(key, key): ctype for key, ctype in self.types.items()
                 if key in self.assets or key.startswith("_clone/replies/")}
        pages = {address(self.final.get(url, url)): local for url, (local, _) in self.pages.items()}
        replay_map = {"start": self.origin, "urls": self.assets, "pages": pages, "posts": self.posts, "types": files,
                      "headers": self.headers}
        self.save_text("_clone/map.json", json.dumps(replay_map))

    def save_text(self, local, text):
        target = self.out / local
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(META_CHARSET.sub(r"\1utf-8", text), encoding="utf-8")

    def capture(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise SystemExit("The browser stages need Playwright (see RUN.md), or pass --no-browser.")
        with sync_playwright() as playwright:
            browser = open_browser(playwright)
            for name, width, height, scale in VIEWPORTS:
                context = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=scale,
                                              user_agent=USER_AGENT, service_workers="block")
                context.route("**/*", self.record)
                page = context.new_page()
                page.on("pageerror", lambda err: self.live_errors.add(str(err)[:300]))
                done = set()
                while todo := [url for url in self.pages if url in self.documents and url not in done]:
                    for url in todo:
                        done.add(url)
                        self.say(f"  [{name} {len(done)}/{len(self.documents)}] {url}  ({len(self.assets)} files)")
                        self.exercise(page, url, name == "desktop")
                        self.crawl(self.pending)
                        self.pending = []
                self.cookies.update({c["name"]: c["value"] for c in context.cookies(self.origin) if not c["httpOnly"]})
                context.close()
            browser.close()

    def exercise(self, page, url, desktop):
        """Do what a visitor would, so the page asks for everything it can."""
        try:
            page.goto(url, wait_until="load", timeout=self.opts.timeout * 1000)
            self.settle(page)
            self.walk(page, hover=desktop)  # touch screens have no hover, and this cuts run time a lot
            if desktop:  # before anything opens: a modal changes the page height
                self.live_stats[url] = page.evaluate(PAGE_STATS)
            page.evaluate(OPEN_DISCLOSURES)
            self.settle(page)
            if urldefrag(page.url)[0] != url:
                page.goto(url, wait_until="load", timeout=self.opts.timeout * 1000)
            scanner = Scanner()
            scanner.feed(page.content())  # the DOM after scripts ran holds links and images no HTML file names
            depth = self.pages[url][1]
            self.pending += [u for u in (self.add_asset(url, raw) for raw in scanner.assets) if u]
            self.pending += [u for u in (self.add_guess(raw, url) for raw in scanner.maybes) if u]
            if depth < self.opts.max_depth:
                self.pending += [u for u in (self.add_page(url, raw, depth + 1) for raw in scanner.links) if u]
        except Exception as err:  # one bad page must not lose the rest of the clone
            self.failed.setdefault(f"browser: {url}", str(err).splitlines()[0])

    def settle(self, page):
        try:
            page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:
            pass  # sites with polling or streams never go idle

    def walk(self, page, hover=True):
        """Scroll with the real wheel, so smooth-scroll and scroll-trigger libraries respond, hovering as we go."""
        step, last = page.viewport_size["height"] * 0.7, -1
        for _ in range(MAX_SCROLL_STEPS):
            for x, y in page.evaluate(HOVER_POINTS) if hover else ():
                page.mouse.move(x, y, steps=2)
            page.mouse.wheel(0, step)
            page.wait_for_timeout(150)
            y = page.evaluate("scrollY")
            if y == last:
                break
            last = y
        page.evaluate("scrollTo(0, 0)")

    def record(self, route):
        """Save what the browser receives, including POST replies, so replay can answer the same requests."""
        request, url = route.request, urldefrag(route.request.url)[0]
        try:
            if url in self.pages or (request.is_navigation_request() and request.frame.parent_frame is None):
                return route.continue_()
            if request.method == "GET" and url in self.types:  # this run has it: a file from an old run may be rewritten
                return route.fulfill(path=self.out / self.assets[url], headers={
                    "content-type": self.types.get(url, ""), "access-control-allow-origin": "*"})
            # no Range header: half a video is no use in a clone
            headers = {k: v for k, v in request.headers.items() if k.lower() != "range"}
            response = route.fetch(headers=headers, timeout=self.opts.timeout * 1000)
            data, ctype = response.body(), response.headers.get("content-type", "")
            custom = {k: v for k, v in response.headers.items() if k.startswith("x-")}
            route.fulfill(response=response)
        except Exception:  # the page moved on, or the host refused
            try:
                route.abort()
            except Exception:
                pass
            return
        if not response.ok or len(data) > self.opts.max_bytes:
            if len(data) > self.opts.max_bytes:
                self.failed[url] = "larger than max_bytes"
        elif request.method != "GET":
            body = (request.post_data_buffer or b"").decode("utf-8", "replace")
            local = f"_clone/replies/{hashlib.sha1(f'{request.method} {url} {body}'.encode()).hexdigest()}"
            self.write_file(local, data)
            self.posts.setdefault(f"{request.method} {url}", {})[body] = local
            self.types[local] = ctype
            self.headers[local] = custom
        elif self.add_asset(url, url) or url in self.assets:
            self.guesses.discard(url)
            self.pending += self.handle(url, data, ctype, response.url, None)
            self.headers[self.assets[url]] = custom

    def verify(self):
        """Replay the clone with the network cut, and fetch whatever it asked for and did not have."""
        from playwright.sync_api import sync_playwright
        self.dead = set(self.failed)  # the live site does not have these either
        handler = functools.partial(QuietHandler, directory=str(self.out))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}/"
        try:
            with sync_playwright() as playwright:
                browser = open_browser(playwright)
                for _ in range(MAX_VERIFY_ROUNDS):
                    self.replay = self.replay_once(browser, base)
                    new = [self.add_asset(self.origin + "/", url) for url in self.replay["missing"]]
                    if not any(new):
                        break
                    self.crawl([url for url in new if url])
                    self.finish()
                else:
                    self.replay = self.replay_once(browser, base)  # the last round downloaded: re-check before reporting
                browser.close()
        finally:
            server.shutdown()
            server.server_close()

    def open(self, page, url):
        """Go to a saved page, retrying once: the first visit reloads itself when the worker takes over."""
        try:
            page.goto(url, wait_until="load", timeout=self.opts.timeout * 1000)
        except Exception:
            page.goto(url, wait_until="load", timeout=self.opts.timeout * 1000)

    def replay_once(self, browser, base):
        width, height, scale = VIEWPORTS[0][1:]
        context = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=scale)
        missing, errors, differences = {}, {}, {}

        def original(url):
            return self.origin + "/" + url[len(base):] if url.startswith(base) else url

        def note(url, why):
            url = original(urldefrag(url)[0])
            if url not in self.dead:
                missing[url] = why

        def block(route):
            note(route.request.url, "tried to reach the network")
            route.abort()

        context.route(lambda url: not url.startswith(base), block)
        page = context.new_page()
        self.open(page, base + quote(self.pages[self.start][0]))
        page.wait_for_function("navigator.serviceWorker.controller", timeout=10000)
        missing.clear()  # the visit before the worker took over does not count
        page.on("response", lambda r: r.status >= 400 and note(r.url, f"HTTP {r.status}"))
        page.on("requestfailed", lambda r: "ABORTED" not in str(r.failure) and note(r.url, str(r.failure)))
        current = [None]
        page.on("pageerror", lambda err: str(err)[:300] in self.live_errors or
                errors.setdefault(current[0], []).append(str(err)[:300]))
        for number, url in enumerate(self.pages, 1):
            current[0] = url
            self.say(f"  [check {number}/{len(self.pages)}] {url}")
            try:
                target = quote(address(self.final.get(url, url)), safe="/?=&")
                self.open(page, base + target)
                self.settle(page)
                self.walk(page)
                self.settle(page)
                stats = page.evaluate(PAGE_STATS)
            except Exception as err:
                errors.setdefault(url, []).append(str(err).splitlines()[0])
                continue
            live = self.live_stats.get(url)
            if live:
                changed = {k: [live[k], stats[k]] for k in live if differs(k, live[k], stats[k])}
                if changed:
                    differences[url] = changed
        context.close()
        return {"pages_checked": len(self.pages), "missing": missing, "page_errors": errors,
                "differences_from_live": differences}


def open_browser(playwright):
    try:
        return playwright.chromium.launch(channel="chrome")
    except Exception:
        return playwright.chromium.launch()  # no Chrome installed: use Playwright's own Chromium


def differs(key, live, clone):
    """Whether a page stat shows a real loss. Fonts can only be lost, and small hosting badges add a few nodes."""
    if isinstance(live, list):
        return live != clone
    if key in ("fonts", "animated"):  # motion and fonts can only go missing; extra is never a loss
        return clone < live
    if key == "height":  # a late font or a running animation moves it by more than a few pixels
        return abs(clone - live) > max(200, live * 0.15)
    return abs(clone - live) > max(5 if key == "nodes" else 2, live * 0.02)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description="Save a website (pages, images, CSS, fonts, scripts) and zip it.")
    parser.add_argument("url")
    parser.add_argument("-o", "--out", default="clones", help="folder to create the copy in")
    parser.add_argument("--max-pages", type=int, default=Options.max_pages)
    parser.add_argument("--depth", type=int, default=Options.max_depth, help="link levels to follow from the start page")
    parser.add_argument("--max-assets", type=int, default=Options.max_assets)
    parser.add_argument("--workers", type=int, default=Options.workers, help="parallel downloads")
    parser.add_argument("--max-bytes", type=int, default=Options.max_bytes, help="largest single file to save")
    parser.add_argument("--timeout", type=float, default=Options.timeout)
    parser.add_argument("--respect-robots", action="store_true", help="skip pages that robots.txt disallows")
    parser.add_argument("--no-browser", action="store_true", help="plain crawl only: fast, but misses what scripts load")
    parser.add_argument("--no-zip", action="store_true")
    args = parser.parse_args()

    venv = Path(__file__).resolve().parent / ".venv" / "bin" / "python"
    outside_venv = Path(sys.prefix).resolve() != venv.parents[1].resolve()
    if not args.no_browser and outside_venv and venv.exists() and not importlib.util.find_spec("playwright"):
        os.execv(venv, [str(venv), *sys.argv])  # so plain python3 works: only the project's .venv has Playwright

    start = args.url if "://" in args.url else "https://" + args.url
    out = Path(args.out) / urlsplit(start).netloc.replace(":", "_")
    opts = Options(max_pages=args.max_pages, max_depth=args.depth, max_assets=args.max_assets,
                   max_bytes=args.max_bytes, workers=args.workers, timeout=args.timeout, respect_robots=args.respect_robots, verbose=True,
                   browser=not args.no_browser)
    summary = Cloner(start, out, opts).run()

    print(f"Saved {summary['pages']} pages and {summary['assets']} files to {out}/")
    print(f"{len(summary['failed'])} skipped (see {out}/_clone/manifest.json)")
    for url, reason in summary["failed"].items():
        print(f"  {url}: {reason}")
    if summary["capped"]:
        print(f"WARNING: {summary['capped']} URLs dropped by limits. Raise --max-pages or --max-assets.")
    if summary["replay"]:
        replay = summary["replay"]
        print(f"Offline check of {replay['pages_checked']} pages: {len(replay['missing'])} missing, "
              f"{len(replay['page_errors'])} with script errors, {len(replay['differences_from_live'])} differ from live")
        for url, why in replay["missing"].items():
            print(f"  missing {url}: {why}")
    if not args.no_zip:
        shutil.make_archive(str(out), "zip", root_dir=str(out))
        print(f"Zipped to {out}.zip")
    print(f"To view it: python3 -m http.server 8765 --directory {out}")
    print("Then open http://localhost:8765/")


if __name__ == "__main__":
    main()
