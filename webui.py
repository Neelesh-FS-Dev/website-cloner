#!/usr/bin/env python3
"""Local web page for clone_site.py: paste a URL, watch it run, open or download the result.

    python3 webui.py        then open http://127.0.0.1:8700
"""
import json
import shlex
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
CLONES = ROOT / "clones"
UI_PORT = 8700
VIEW_PORT = 8701  # first port handed to a clone's own static server

running = threading.Lock()  # one crawl at a time: each starts a browser
viewers = {}  # clone name -> (port, Popen)

PAGE = """<!doctype html>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Website cloner</title>
<style>
  :root { color-scheme: dark; --bg:#14161a; --card:#1c1f25; --line:#2c313a; --ink:#e7e9ee; --dim:#9aa3b2; --go:#4f8cff }
  * { box-sizing: border-box }
  body { margin:0; background:var(--bg); color:var(--ink); font:15px/1.5 ui-sans-serif,system-ui,sans-serif }
  main { max-width:860px; margin:0 auto; padding:32px 16px 64px }
  h1 { font-size:22px; margin:0 0 4px } p.sub { color:var(--dim); margin:0 0 24px }
  form, section { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; margin-bottom:16px }
  .row { display:flex; gap:8px; flex-wrap:wrap }
  input[type=url], input[type=number] { background:#0f1115; color:var(--ink); border:1px solid var(--line);
    border-radius:8px; padding:10px 12px; font:inherit }
  input[type=url] { flex:1 1 260px } input[type=number] { width:110px }
  button { background:var(--go); color:#fff; border:0; border-radius:8px; padding:10px 18px; font:inherit; font-weight:600; cursor:pointer }
  button[disabled] { opacity:.5; cursor:default }
  label.opt { color:var(--dim); display:flex; align-items:center; gap:6px; margin-top:10px; font-size:14px }
  pre { background:#0f1115; border:1px solid var(--line); border-radius:8px; padding:12px; margin:0;
    max-height:360px; overflow:auto; white-space:pre-wrap; font:12px/1.5 ui-monospace,monospace; color:#cbd3e1 }
  h2 { font-size:15px; margin:0 0 10px } ul { list-style:none; margin:0; padding:0 }
  li { display:flex; gap:10px; align-items:center; padding:8px 0; border-top:1px solid var(--line) }
  li:first-child { border-top:0 } li span { flex:1; overflow:hidden; text-overflow:ellipsis }
  a { color:var(--go) } .empty { color:var(--dim) }
</style>
<main>
  <h1>Website cloner</h1>
  <p class="sub">Paste a URL. Copy only sites you have the right to copy.</p>
  <form id="f">
    <div class="row">
      <input id="url" type="url" placeholder="https://example.com" required>
      <input id="pages" type="number" min="1" placeholder="pages" title="max pages">
      <button id="go">Clone</button>
    </div>
    <label class="opt"><input id="browser" type="checkbox" checked> Use a browser (slower, catches what scripts load)</label>
  </form>
  <section><h2>Output</h2><pre id="log">Idle.</pre></section>
  <section><h2>Clones</h2><ul id="list"></ul></section>
</main>
<script>
const $ = id => document.getElementById(id);
async function loadClones() {
  const names = await (await fetch('/api/clones')).json();
  $('list').innerHTML = names.length
    ? names.map(c => `<li><span>${c.name}</span>
        <a href="/view/${encodeURIComponent(c.name)}" target="_blank">open</a>
        ${c.zip ? `<a href="/zip/${encodeURIComponent(c.name)}">zip</a>` : ''}</li>`).join('')
    : '<li class="empty">None yet.</li>';
}
$('f').onsubmit = async e => {
  e.preventDefault();
  const q = new URLSearchParams({url: $('url').value, pages: $('pages').value, browser: $('browser').checked ? '1' : '0'});
  $('go').disabled = true; $('log').textContent = '';
  try {
    const res = await fetch('/api/clone?' + q);
    const reader = res.body.getReader(), dec = new TextDecoder();
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      $('log').textContent += dec.decode(value, {stream: true});
      $('log').scrollTop = $('log').scrollHeight;
    }
  } catch (err) {
    $('log').textContent += '\\n[connection lost: ' + err + ']\\n';
  }
  $('go').disabled = false; loadClones();
};
loadClones();
</script>
"""


def clone_list():
    if not CLONES.is_dir():
        return []
    return [{"name": p.name, "zip": (p.parent / (p.name + ".zip")).exists()}  # not with_suffix: it would eat ".com"
            for p in sorted(CLONES.iterdir()) if p.is_dir()]


def clone_command(query):
    """argv for one clone run, from the form's query string. Returns None if no URL."""
    url = (query.get("url") or [""])[0].strip()
    if not url or urlsplit(url if "://" in url else "https://" + url).netloc == "":
        return None
    cmd = [sys.executable, str(ROOT / "clone_site.py"), url]
    pages = (query.get("pages") or [""])[0]
    if pages.isdigit() and int(pages) > 0:
        cmd += ["--max-pages", pages]
    if (query.get("browser") or ["1"])[0] != "1":
        cmd.append("--no-browser")
    return cmd


def viewer_port(name):
    """Serve one clone on its own port, the way RUN.md says to view it, so its service worker keeps root scope."""
    port, proc = viewers.get(name, (VIEW_PORT + len(viewers), None))
    if proc is None or proc.poll() is not None:
        proc = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--directory", str(CLONES / name)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        viewers[name] = (port, proc)
    return port


class Handler(BaseHTTPRequestHandler):
    server_version = "clone-webui"

    def log_message(self, fmt, *args):
        pass  # the clone's own output is the interesting log

    def do_GET(self):
        path, _, raw_query = self.path.partition("?")
        query = parse_qs(raw_query)
        if path == "/":
            self.send_bytes(200, "text/html; charset=utf-8", PAGE.encode())
        elif path == "/api/clones":
            self.send_bytes(200, "application/json", json.dumps(clone_list()).encode())
        elif path == "/api/clone":
            self.stream_clone(query)
        elif path.startswith("/zip/"):
            self.send_clone_file(path[len("/zip/"):], ".zip")
        elif path.startswith("/view/"):
            self.open_viewer(path[len("/view/"):])
        else:
            self.send_bytes(404, "text/plain; charset=utf-8", b"Not found\n")

    def known_clone(self, raw):
        """Only names that exist as clone folders, so a crafted path cannot reach other files."""
        from urllib.parse import unquote
        name = unquote(raw).strip("/")
        return name if any(c["name"] == name for c in clone_list()) else None

    def send_clone_file(self, raw, suffix):
        name = self.known_clone(raw)
        target = CLONES / (name + suffix) if name else None
        if not target or not target.is_file():
            return self.send_bytes(404, "text/plain; charset=utf-8", b"No such file\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(target.stat().st_size))
        self.send_header("Content-Disposition", f'attachment; filename="{name}{suffix}"')
        self.end_headers()
        with target.open("rb") as fh:
            while chunk := fh.read(1 << 16):
                self.wfile.write(chunk)

    def open_viewer(self, raw):
        name = self.known_clone(raw)
        if not name:
            return self.send_bytes(404, "text/plain; charset=utf-8", b"No such clone\n")
        self.send_response(302)
        self.send_header("Location", f"http://127.0.0.1:{viewer_port(name)}/")
        self.end_headers()

    def stream_clone(self, query):
        cmd = clone_command(query)
        if cmd is None:
            return self.send_bytes(400, "text/plain; charset=utf-8", b"Give a URL like https://example.com\n")
        if not running.acquire(blocking=False):
            return self.send_bytes(409, "text/plain; charset=utf-8", b"A clone is already running. Wait for it.\n")
        proc = None
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(f"$ {shlex.join(cmd[1:])}\n\n".encode())
            proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for line in proc.stdout:
                self.wfile.write(line)
                self.wfile.flush()
            self.wfile.write(f"\n[finished, exit {proc.wait()}]\n".encode())
        except (BrokenPipeError, ConnectionResetError):
            if proc:
                proc.kill()  # tab closed: do not leave a browser crawling
        finally:
            running.release()

    def send_bytes(self, status, ctype, body):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    server = ThreadingHTTPServer(("127.0.0.1", UI_PORT), Handler)
    print(f"Open http://127.0.0.1:{UI_PORT}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        for _, proc in viewers.values():
            proc.terminate()


if __name__ == "__main__":
    main()
