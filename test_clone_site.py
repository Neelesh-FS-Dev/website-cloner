import base64
import functools
import http.server
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path

import clone_site
from clone_site import QuietHandler

JAPANESE_PAGE = '<html><head><meta charset="shift_jis"><title>テスト</title></head><body>日本語</body></html>'

FILES = {
    "index.html": """<!doctype html><html><head>
<base href="/">
<link rel="preconnect" href="http://127.0.0.1:9/">
<link rel="stylesheet" href="css/style.css">
<style>.hero{background:url(img/hero.png)}</style>
</head><body>
<img src="img/logo.png">
<img srcset="img/a.png 1x, img/b.png 2x" alt="">
<div style="background-image:url('img/inline.png')"></div>
<img src="img/missing.png">
<a href="about.html#team">About</a>
<a href="jp.html">日本語</a>
</body></html>""",
    "about.html": '<html><head><link rel="stylesheet" href="css/style.css"></head>'
                  '<body><img src="img/logo.png"><a href="index.html">Home</a></body></html>',
    "css/style.css": '@import "reset.css";body{background:url("../img/bg.png")}'
                     '@font-face{src:url(../fonts/f.woff2)}',
    "css/reset.css": "*{margin:0}",
    "img/logo.png": "LOGO",
    "img/a.png": "A",
    "img/b.png": "B",
    "img/hero.png": "H",
    "img/inline.png": "I",
    "img/bg.png": "BG",
    "fonts/f.woff2": "F",
    "jp.html": None,  # written as Shift JIS in setUp
    "robots.txt": "User-agent: *\nDisallow: /about.html\n",
}


class CloneTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        for name, body in FILES.items():
            path = Path(self.root.name, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            if body is None:
                path.write_bytes(JAPANESE_PAGE.encode("shift_jis"))
            else:
                path.write_text(body)
        handler = functools.partial(QuietHandler, directory=self.root.name)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.out = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.root.cleanup()
        self.out.cleanup()

    def clone(self, **options):
        opts = clone_site.Options(**options)
        return clone_site.Cloner(f"{self.base}/", Path(self.out.name), opts).run()

    def test_saves_pages_and_assets_and_rewrites_links(self):
        summary = self.clone()
        out = Path(self.out.name)
        index = Path(out, "index.html").read_text()
        about = Path(out, "about.html").read_text()
        css = Path(out, "css", "style.css").read_text()
        self.assertTrue(Path(out, "about.html").is_file())  # flat pages, like a hand-made site

        # the preconnect hint is not downloaded; the 404 is the only failure
        self.assertEqual(list(summary["failed"]), [f"{self.base}/img/missing.png"])
        self.assertIn(f"{self.base}/img/missing.png", index)  # failed file keeps its live link
        self.assertNotIn("<base", index)
        self.assertNotIn(f"{self.base}/img/logo.png", index)  # saved file is linked locally
        self.assertIn("images/a.png 1x", index)  # srcset rewritten
        self.assertIn('href="about.html#team"', index)  # internal page link kept, with fragment
        self.assertIn('href="index.html"', about)  # back link from the saved page
        self.assertIn('@import "reset.css"', css)
        self.assertIn("../images/bg.png", css)
        for asset in ("css/reset.css", "images/logo.png", "images/a.png", "images/b.png", "images/hero.png",
                      "images/inline.png", "images/bg.png", "fonts/f.woff2"):
            self.assertTrue(Path(out, asset).exists(), asset)
        self.assertTrue(Path(out, "_clone", "manifest.json").exists())
        japanese = Path(out, "jp.html").read_text(encoding="utf-8")  # saved as UTF-8, and labelled as UTF-8
        self.assertIn("日本語", japanese)
        self.assertIn('charset="utf-8"', japanese)

    def test_respect_robots_skips_disallowed_pages(self):
        self.clone(respect_robots=True)
        self.assertFalse(Path(self.out.name, "about.html").exists())
        self.assertIn(f"{self.base}/about.html", Path(self.out.name, "index.html").read_text())


class RewriteTest(unittest.TestCase):
    def test_escaped_quotes_in_inline_styles_are_not_part_of_the_url(self):
        cloner = clone_site.Cloner("http://x.test/", Path("."), clone_site.Options())
        found = cloner.scan_page("http://x.test/", "http://x.test/",
                                 '<div style="background:url(&quot;https://cdn.test/a.jpg&quot;)"></div>', 0)
        self.assertEqual(found, ["https://cdn.test/a.jpg"])

    def test_unquoted_attributes_are_rewritten(self):
        out = clone_site.rewrite_html("<img src=a.png><link rel=stylesheet href=/b.css>", lambda raw: "x/" + raw)
        self.assertIn('src="x/a.png"', out)
        self.assertIn('href="x//b.css"', out)

    def test_integrity_and_csp_are_dropped(self):
        out = clone_site.rewrite_html('<link href="a.css" integrity="sha384-x">'
                                      '<meta http-equiv="Content-Security-Policy" content="default-src none">', str)
        self.assertNotIn("integrity", out)
        self.assertNotIn("default-src", out)

    def test_script_textarea_and_comment_bodies_are_left_alone(self):
        f = lambda raw: "L"  # a URL in script text is the service worker's job, not the rewriter's
        self.assertIn('var u="/a.png"', clone_site.rewrite_html('<script>var u="/a.png"</script>', f))
        self.assertIn('<img src="/a.png">', clone_site.rewrite_html('<textarea><img src="/a.png"></textarea>', f))
        self.assertIn('<!-- <img src="/a.png"> -->', clone_site.rewrite_html('<!-- <img src="/a.png"> -->', f))
        self.assertIn('src="L"', clone_site.rewrite_html('<script>0</script><img src="/a.png">', f))

    def test_sprite_and_srcset_edge_cases(self):
        scanner = clone_site.Scanner()
        scanner.feed('<svg><use href="/sprite.svg#i"/></svg><svg><use xlink:href="/old.svg#j"/></svg>')
        self.assertEqual(scanner.assets, ["/sprite.svg#i", "/old.svg#j"])
        self.assertEqual(scanner.links, [])  # a sprite is a file, not a page to crawl
        self.assertEqual(clone_site.absolute("http://x.test/", "/sprite.svg#i"), "http://x.test/sprite.svg")

    def test_srcset_keeps_commas_inside_urls(self):
        self.assertEqual(clone_site.srcset_urls("/w_1,h_2/a.png 1x, /b.png 2x"), ["/w_1,h_2/a.png", "/b.png"])
        self.assertEqual(clone_site.srcset_urls("a.png 1x,b.png 2x"), ["a.png", "b.png"])
        self.assertEqual(clone_site.srcset_urls("hero.png,hero@2x.webp"), ["hero.png", "hero@2x.webp"])

    def test_meta_charset_is_honoured(self):
        data = '<meta charset="shift_jis">日本語'.encode("shift_jis")
        self.assertIn("日本語", clone_site.decode(data, "text/html"))

    def test_data_attributes_are_scanned(self):
        scanner = clone_site.Scanner()
        scanner.feed('<div data-bg="/a.webp" data-video-urls="/b.mp4,/c.webm" data-label="hello.world"></div>')
        self.assertEqual(scanner.maybes, ["/a.webp", "/b.mp4", "/c.webm"])

    def test_references_inside_inline_svg_are_left_alone(self):
        css = """.a{background:url("data:image/svg+xml,<svg fill='url(%23g)'/>")}.b{mask:url(#m)}"""
        self.assertEqual(clone_site.absolute("http://x.test/", "%23g"), None)
        self.assertEqual(clone_site.rewrite_css(css, lambda raw: clone_site.absolute("http://x.test/", raw)), css)

    def test_a_space_in_a_reference_becomes_one_encoded_url(self):
        encoded = "http://x.test/bg%20(1).png"
        self.assertEqual(clone_site.absolute("http://x.test/", "bg (1).png"), encoded)
        self.assertEqual(clone_site.absolute("http://x.test/", "bg%20(1).png"), encoded)  # not encoded twice
        self.assertEqual(clone_site.absolute("http://x.test/", "/p/a b?q=1 2"), "http://x.test/p/a%20b?q=1%202")
        self.assertEqual(clone_site.absolute("http://x.test/", "a.png?v=1&w=2"), "http://x.test/a.png?v=1&w=2")

    def test_quoted_css_urls_may_hold_parentheses_and_quotes(self):
        self.assertEqual(clone_site.css_refs("""a{background:url("im g (1).png")}"""), ["im g (1).png"])
        self.assertEqual(clone_site.css_refs("""a{background:url("it's.png")}"""), ["it's.png"])
        self.assertEqual(clone_site.rewrite_css("""a{background:url("a (1).png")}""", lambda raw: "images/x.png"),
                         'a{background:url("images/x.png")}')

    def test_bare_host_and_root_are_the_same_page(self):
        self.assertEqual(clone_site.absolute("http://x.test", "http://x.test"), "http://x.test/")

    def test_files_from_other_hosts_are_sorted_into_folders(self):
        local = clone_site.asset_local
        self.assertEqual(local("https://cdn.test/a/b/s.css"), "css/s.css")
        self.assertEqual(local("https://x.test/own/deep/app.js"), "js/app.js")  # the site's own files move too
        self.assertEqual(local("https://cdn.test/Plan de travail.png"), "images/Plan de travail.png")
        self.assertEqual(local("https://cdn.test/f.woff2"), "fonts/f.woff2")
        self.assertEqual(local("https://cdn.test/v.mp4"), "media/v.mp4")
        self.assertEqual(local("https://cdn.test/d.json"), "files/d.json")

    def test_pages_are_flat_html_files(self):
        self.assertEqual(clone_site.page_local("http://x.test/"), "index.html")
        self.assertEqual(clone_site.page_local("http://x.test/about"), "about.html")
        self.assertEqual(clone_site.page_local("http://x.test/shop/bag/"), "shop-bag.html")
        self.assertEqual(clone_site.page_local("http://x.test/a/b.html"), "a-b.html")

    def test_no_extension_is_filled_in_from_the_content_type(self):
        name = clone_site.asset_local("https://fonts.test/css?family=A", "text/css; charset=utf-8")
        self.assertRegex(name, r"^css/css-[0-9a-f]{8}\.css$")

    def test_address_keeps_the_trailing_slash_and_query(self):
        self.assertEqual(clone_site.address("http://x.test/team"), "team")
        self.assertEqual(clone_site.address("http://x.test/a/b/?q=1"), "a/b/?q=1")


class DiffersTest(unittest.TestCase):
    def test_only_real_losses_count(self):
        self.assertTrue(clone_site.differs("fonts", 7, 3))
        self.assertFalse(clone_site.differs("fonts", 2, 6))
        self.assertFalse(clone_site.differs("nodes", 195, 199))  # hosting badge
        self.assertTrue(clone_site.differs("nodes", 781, 292))
        self.assertTrue(clone_site.differs("brokenImages", [], ["a.png"]))


class FetchTest(unittest.TestCase):
    def serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/x", server

    def test_server_errors_are_retried_then_the_body_arrives(self):
        hits = []

        class Flaky(QuietHandler):
            def do_GET(self):
                hits.append(1)
                if len(hits) < 3:
                    return self.send_error(503)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        url, _ = self.serve(Flaky)
        data, _, _ = clone_site.fetch(url, clone_site.Options(timeout=5))
        self.assertEqual((data, len(hits)), (b"ok", 3))

    def test_a_file_over_the_limit_is_refused(self):
        class Big(QuietHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "99")
                self.end_headers()
                self.wfile.write(b"x" * 99)

        url, _ = self.serve(Big)
        with self.assertRaises(ValueError):
            clone_site.fetch(url, clone_site.Options(timeout=5, max_bytes=10))


class CloneEdgeTest(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.TemporaryDirectory()
        self.cloner = clone_site.Cloner("http://example.test/", Path(self.out.name), clone_site.Options())
        self.addCleanup(self.out.cleanup)

    def test_redirect_to_www_keeps_crawling_that_host(self):
        self.cloner.pages[self.cloner.start] = ("index.html", 0)
        self.cloner.handle(self.cloner.start, b'<a href="/about">a</a>', "text/html", "http://www.example.test/", None)
        self.assertIn("http://www.example.test/about", self.cloner.pages)

    def test_paths_that_clash_are_both_kept(self):
        for url in ("http://example.test/a", "http://example.test/d/a", "http://example.test/A"):
            self.cloner.assets[url] = clone_site.asset_local(url)
            self.cloner.handle(url, url.encode(), "image/png", url, None)
        for url, local in self.cloner.assets.items():
            self.assertEqual(Path(self.out.name, local).read_bytes(), url.encode())

    def test_same_named_files_from_two_hosts_are_both_kept(self):
        for url in ("https://a.test/main.css", "https://b.test/main.css"):
            self.cloner.assets[url] = clone_site.asset_local(url)
            self.cloner.handle(url, url.encode(), "text/css", url, None)
        first, second = self.cloner.assets.values()
        self.assertEqual(first, "css/main.css")
        self.assertRegex(second, r"^css/main-[0-9a-f]{8}\.css$")
        self.assertEqual(Path(self.out.name, second).read_bytes(), b"https://b.test/main.css")

    def test_css_fragment_references_stay_in_the_document(self):
        self.cloner.assets["http://example.test/s.css"] = "assets/s.css"
        self.cloner.stylesheets["http://example.test/s.css"] = (".a{clip-path:url(#c)}", "http://example.test/s.css")
        self.cloner.write()
        self.assertIn("url(#c)", Path(self.out.name, "assets/s.css").read_text())

    def test_limits_are_counted_not_silent(self):
        self.cloner.opts.max_assets = 0
        self.assertIsNone(self.cloner.add_asset("http://example.test/", "a.png"))
        self.assertEqual(self.cloner.capped, 1)


PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
SITE = """<!doctype html><html><head><link rel=stylesheet href=/css/s.css></head><body>
<img src=/img/plain.png>
<div id=themed style="width:9px;height:9px"></div>
<a href="/two.html">two</a>
<button id=hover>hover me</button>
<details id=fold><summary>open</summary></details>
<div style="height:3000px"></div><div id=bottom>bottom</div>
<output id=out></output>
<script>
const load = name => { const i = new Image(); i.id = 'img-' + name; i.src = '/img/' + name + '.png'; document.body.append(i); };
const say = (k, v) => out.dataset[k] = v;
load('js' + 'built');
load('plain.png?t=' + Date.now() + '&x'.slice(0, 0));
if (matchMedia('(max-width: 500px)').matches) load('mob' + 'ile');
hover.addEventListener('mouseover', () => load('hov' + 'er'), {once: true});
fold.addEventListener('toggle', () => load('fol' + 'd'), {once: true});
new IntersectionObserver((es, o) => { if (es[0].isIntersecting) { o.disconnect(); load('scr' + 'oll'); } }).observe(bottom);
fetch('/api/da' + 'ta').then(r => r.json()).then(j => say('get', j.value));
fetch('/api/po' + 'st', {method: 'POST', body: 'hello'}).then(r => {
  say('token', r.headers.get('x-token'));
  return r.json();
}).then(j => say('post', j.value));
fetch('REMOTE/rem' + 'ote.json').then(r => r.json()).then(j => say('remote', j.value));
const a = document.createElement('a'); a.href = '/built-by-' + 'js.html'; document.body.append(a);
const css = document.createElement('link'); css.rel = 'stylesheet'; css.href = 'REMOTE/rem' + 'ote.css'; document.head.append(css);
const b = document.createElement('a'); b.href = '/deep/route'; document.body.append(b);
</script></body></html>"""


class SiteHandler(QuietHandler):
    def guess_type(self, path):
        return "text/html" if path.endswith("/route") else super().guess_type(path)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps({"value": "from-post"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Token", "from-header")
        self.send_header("Set-Cookie", "csrf=from-cookie; Path=/")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@unittest.skipUnless(importlib.util.find_spec("playwright"), "needs Playwright")
class BrowserCloneTest(unittest.TestCase):
    def serve(self, directory, handler=SiteHandler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(handler, directory=directory))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def setUp(self):
        self.site, self.remote, self.out = (tempfile.TemporaryDirectory() for _ in range(3))
        for folder in (self.site, self.remote, self.out):
            self.addCleanup(folder.cleanup)
        root = Path(self.site.name)
        (root / "img").mkdir()
        (root / "css").mkdir()
        (root / "api").mkdir()
        for name in ("plain", "jsbuilt", "mobile", "hover", "fold", "scroll"):
            (root / "img" / f"{name}.png").write_bytes(PIXEL)
        (root / "css" / "s.css").write_text("body{margin:0}.c{clip-path:url(#c)}")
        (root / "api" / "data").write_text('{"value": "from-get"}')
        (root / "two.html").write_text("<html><head></head><body>two</body></html>")
        (root / "built-by-js.html").write_text("<html><head></head><body>js page</body></html>")
        (root / "deep").mkdir()
        (root / "deep" / "route").write_text('<html><head><link rel=stylesheet href="../css/s.css"></head><body>'
                                             '<a id=home href="../">home</a><script>document.title=location.pathname'
                                             '</script></body></html>')
        Path(self.remote.name, "remote.json").write_text('{"value": "from-remote"}')
        Path(self.remote.name, "remote.css").write_text("#themed{background:url(skin.png)}")
        Path(self.remote.name, "skin.png").write_bytes(PIXEL)
        self.remote_server = self.serve(self.remote.name)
        self.site_server = self.serve(self.site.name)
        remote = f"http://127.0.0.1:{self.remote_server.server_port}"
        (root / "index.html").write_text(SITE.replace("REMOTE", remote))

    def test_clone_works_with_the_original_gone(self):
        start = f"http://127.0.0.1:{self.site_server.server_port}/"
        summary = clone_site.Cloner(start, Path(self.out.name), clone_site.Options(browser=True)).run()
        for server in (self.site_server, self.remote_server):  # from here on only the clone exists
            server.shutdown()
            server.server_close()

        self.assertEqual(summary["replay"]["missing"], {})
        self.assertTrue(Path(self.out.name, "css", "remote.css").exists())
        self.assertTrue(Path(self.out.name, "images", "skin.png").exists())
        self.assertTrue(Path(self.out.name, "_clone", "map.json").exists())
        self.assertEqual(summary["replay"]["page_errors"], {})
        self.assertTrue(Path(self.out.name, "built-by-js.html").exists())  # link only the running page had

        from playwright.sync_api import sync_playwright
        clone = self.serve(self.out.name, QuietHandler)
        self.addCleanup(clone.server_close)
        self.addCleanup(clone.shutdown)
        with sync_playwright() as playwright:
            browser = clone_site.open_browser(playwright)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{clone.server_port}/index.html")
            page.wait_for_function("navigator.serviceWorker.controller")
            bad = []
            page.on("response", lambda r: r.status >= 400 and bad.append(r.url))
            try:
                page.reload()
            except Exception:  # the worker took over and reloaded the page itself
                page.goto(f"http://127.0.0.1:{clone.server_port}/index.html")
            page.wait_for_function("out.dataset.get && out.dataset.post && out.dataset.remote")
            self.assertEqual(page.evaluate("({...out.dataset})"),
                             {"get": "from-get", "post": "from-post", "remote": "from-remote", "token": "from-header"})
            self.assertIn("csrf=from-cookie", page.evaluate("document.cookie"))
            page.wait_for_function("getComputedStyle(themed).backgroundImage.includes('skin.png')")
            page.wait_for_load_state("networkidle")
            self.assertEqual(bad, [])  # a stylesheet a script added still finds its images
            page.goto(f"http://127.0.0.1:{clone.server_port}/deep/route")
            self.assertEqual(page.title(), "/deep/route")  # the exact address, not /deep/route/
            page.click("#home")
            page.wait_for_url(f"http://127.0.0.1:{clone.server_port}/")
            page.wait_for_function("out.dataset.get")
            page.hover("#hover")
            page.click("#fold summary")
            page.evaluate("bottom.scrollIntoView()")
            page.wait_for_function("['hover', 'fold', 'scroll', 'jsbuilt'].every(i => "
                                   "document.getElementById('img-' + i)?.naturalWidth === 1)")
            browser.close()
        # the mobile-only file is only requested at the phone width
        self.assertTrue(any("mobile.png" in url for url in summary_assets(self.out.name)))


def summary_assets(out):
    return json.loads(Path(out, "_clone", "manifest.json").read_text())["assets"]


if __name__ == "__main__":
    unittest.main()
