import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import webui


def get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


class CloneCommandTest(unittest.TestCase):
    def test_url_gets_scheme_checked_and_options_passed(self):
        cmd = webui.clone_command({"url": ["https://example.com"], "pages": ["25"], "browser": ["0"]})
        self.assertEqual(cmd[:3], [sys.executable, str(webui.ROOT / "clone_site.py"), "https://example.com"])
        self.assertIn("--max-pages", cmd)
        self.assertIn("25", cmd)
        self.assertIn("--no-browser", cmd)

    def test_browser_on_by_default_and_junk_pages_ignored(self):
        cmd = webui.clone_command({"url": ["example.com"], "pages": ["abc"]})
        self.assertNotIn("--no-browser", cmd)
        self.assertNotIn("--max-pages", cmd)

    def test_missing_url_rejected(self):
        self.assertIsNone(webui.clone_command({}))
        self.assertIsNone(webui.clone_command({"url": ["   "]}))


class CloneListTest(unittest.TestCase):
    def test_zip_is_found_for_a_dotted_folder_name(self):
        site = webui.CLONES / "unittest-example.com"
        zipped = webui.CLONES / "unittest-example.com.zip"
        site.mkdir(parents=True, exist_ok=True)
        zipped.write_bytes(b"PK")
        try:
            entry = next(c for c in webui.clone_list() if c["name"] == site.name)
            self.assertTrue(entry["zip"])
        finally:
            zipped.unlink()
            site.rmdir()


class RoutingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_page_and_clone_list(self):
        self.assertEqual(get(self.port, "/")[0], 200)
        self.assertEqual(get(self.port, "/api/clones")[0], 200)

    def test_zip_route_refuses_paths_outside_clones(self):
        for path in ("/zip/..%2fclone_site.py", "/zip/../../etc/hosts", "/zip/nope"):
            self.assertEqual(get(self.port, path)[0], 404, path)

    def test_clone_without_url_is_rejected_before_running_anything(self):
        status, body = get(self.port, "/api/clone")
        self.assertEqual(status, 400)
        self.assertIn(b"Give a URL", body)


if __name__ == "__main__":
    unittest.main()
