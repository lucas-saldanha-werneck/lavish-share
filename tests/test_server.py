import json
import os
import tempfile
import unittest

from helpers import TOKEN, request, start

import app

PAGE = "<!doctype html><html><head><title>Hello page</title></head><body><p>hello world</p></body></html>"


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cfg = app.Config({"SHARE_TOKEN": TOKEN, "PUBLIC_BASE_URL": "https://share.test",
                          "DATA_DIR": cls.tmp, "MAX_HTML_BYTES": "2000"})
        cls.srv = start(app.make_handler(cfg))
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def auth(self, tok=TOKEN):
        return {"Authorization": f"Bearer {tok}"}

    def create(self, page=PAGE, **extra):
        status, _, out = request(self.port, "POST", "/v1/sites", {"html_content": page, **extra}, self.auth())
        self.assertEqual(status, 201, out)
        return json.loads(out)

    def test_create_and_view(self):
        site = self.create()
        self.assertTrue(site["url"].startswith("https://share.test/"))
        self.assertGreaterEqual(len(site["site_id"]), 30)
        status, headers, out = request(self.port, "GET", "/" + site["site_id"])
        self.assertEqual(status, 200)
        body = out.decode()
        self.assertIn("hello world", body)
        self.assertIn('<meta name="robots" content="noindex', body)
        self.assertIn("noindex", headers["X-Robots-Tag"])
        self.assertIn("sandbox", headers["Content-Security-Policy"])
        self.assertNotIn(TOKEN, body)
        self.assertNotIn(site["update_key"], body)

    def test_publish_needs_token(self):
        for hdrs in ({}, self.auth("wrong" * 10)):
            status, _, _ = request(self.port, "POST", "/v1/sites", {"html_content": PAGE}, hdrs)
            self.assertEqual(status, 401)

    def test_no_listing(self):
        self.create()
        for path in ("/", "/v1/sites", "/sites/", "/data/", "/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"):
            status, _, out = request(self.port, "GET", path)
            self.assertIn(status, (401, 404), path)
            self.assertNotIn(b"hello", out)
        status, _, out = request(self.port, "GET", "/v1/sites", headers=self.auth())
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(out)["sites"])

    def test_update_keeps_url(self):
        site = self.create()
        new = PAGE.replace("hello world", "second version")
        path = "/v1/sites/" + site["site_id"]
        status, _, _ = request(self.port, "PUT", path, {"html_content": new}, self.auth("bad" * 15))
        self.assertEqual(status, 401)
        status, _, out = request(self.port, "PUT", path, {"html_content": new}, self.auth(site["update_key"]))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(out)["url"], site["url"])
        _, _, out = request(self.port, "GET", "/" + site["site_id"])
        self.assertIn(b"second version", out)

    def test_delete(self):
        site = self.create()
        status, _, _ = request(self.port, "DELETE", "/v1/sites/" + site["site_id"])
        self.assertEqual(status, 401)
        status, _, _ = request(self.port, "DELETE", "/v1/sites/" + site["site_id"], headers=self.auth())
        self.assertEqual(status, 200)
        status, _, _ = request(self.port, "GET", "/" + site["site_id"])
        self.assertEqual(status, 404)

    def test_size_limit(self):
        status, _, _ = request(self.port, "POST", "/v1/sites", {"html_content": "x" * 3000}, self.auth())
        self.assertEqual(status, 413)

    def test_password(self):
        site = self.create(password="s3cret")
        status, _, out = request(self.port, "GET", "/" + site["site_id"])
        self.assertEqual(status, 200)
        self.assertNotIn(b"hello world", out)
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        status, _, out = request(self.port, "POST", "/" + site["site_id"], raw=b"password=nope", headers=form)
        self.assertEqual(status, 401)
        status, headers, _ = request(self.port, "POST", "/" + site["site_id"], raw=b"password=s3cret", headers=form)
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"].split(";")[0]
        status, _, out = request(self.port, "GET", "/" + site["site_id"], headers={"Cookie": cookie})
        self.assertIn(b"hello world", out)

    def test_delete_needs_token_not_update_key(self):
        site = self.create()
        path = "/v1/sites/" + site["site_id"]
        status, _, _ = request(self.port, "DELETE", path, headers=self.auth(site["update_key"]))
        self.assertEqual(status, 401)
        status, _, _ = request(self.port, "DELETE", path, headers=self.auth())
        self.assertEqual(status, 200)
        status, _, _ = request(self.port, "DELETE", path, headers=self.auth())
        self.assertEqual(status, 404)

    def test_negative_length_and_odd_cookie(self):
        site = self.create(password="pw")
        status, _, _ = request(self.port, "POST", "/" + site["site_id"], raw=b"",
                               headers={"Content-Length": "-1"})
        self.assertEqual(status, 400)
        status, _, out = request(self.port, "GET", "/" + site["site_id"],
                                 headers={"Cookie": f"u_{site['site_id']}=\u00e9".encode().decode("unicode_escape").encode("latin-1").decode("latin-1")})
        self.assertEqual(status, 200)
        self.assertNotIn(b"hello world", out)

    def test_robots_txt(self):
        status, _, out = request(self.port, "GET", "/robots.txt")
        self.assertEqual(status, 200)
        self.assertIn(b"Disallow: /", out)

    def test_noindex_without_head(self):
        self.assertTrue(app.add_noindex("<p>x</p>").startswith('<meta name="robots"'))


if __name__ == "__main__":
    unittest.main()
