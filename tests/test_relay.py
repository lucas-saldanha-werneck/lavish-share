import json
import os
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler

from helpers import TOKEN, request, start

import app
import relay

PAGES = {"k1": "<html><head><title>A</title></head><body>page A v1</body></html>"}


class FakeLavish(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        key = self.path.split("/")[2]
        body = PAGES.get(key, "").encode()
        self.send_response(200 if body else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class RelayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cfg = app.Config({"SHARE_TOKEN": TOKEN, "PUBLIC_BASE_URL": "https://share.test",
                          "DATA_DIR": os.path.join(cls.tmp, "data")})
        cls.upstream = start(app.make_handler(cfg))
        cls.lavish = start(FakeLavish)
        lport = cls.lavish.server_address[1]
        state = os.path.join(cls.tmp, "state.json")
        with open(state, "w") as fh:
            json.dump({"sessions": {
                "k1": {"key": "k1", "file": "/pages/a.html", "status": "open",
                       "url": f"http://127.0.0.1:{lport}/session/k1", "updated_at": "2026-12-02"},
                "k2": {"key": "k2", "file": "/pages/old.html", "status": "ended",
                       "url": f"http://127.0.0.1:{lport}/session/k2", "updated_at": "2026-12-01"},
            }}, fh)
        token_file = os.path.join(cls.tmp, "token")
        with open(token_file, "w") as fh:
            fh.write(TOKEN)
        os.environ.update({
            "LAVISH_SHARE_UPSTREAM": f"http://127.0.0.1:{cls.upstream.server_address[1]}",
            "LAVISH_SHARE_TOKEN_FILE": token_file,
            "LAVISH_SHARE_STATE": os.path.join(cls.tmp, "sites.json"),
            "LAVISH_STATE_FILE": state,
        })
        cls.relay = start(relay.make_handler(relay.Settings()))
        cls.port = cls.relay.server_address[1]

    @classmethod
    def tearDownClass(cls):
        for s in (cls.relay, cls.lavish, cls.upstream):
            s.shutdown()

    def post(self, page, headers=None):
        hdrs = {"Host": "127.0.0.1"}
        hdrs.update(headers or {})
        return request(self.port, "POST", "/v1/sites", {"html_content": page}, hdrs)

    def test_same_page_keeps_link(self):
        status, _, out = self.post(PAGES["k1"])
        self.assertEqual(status, 200, out)
        first = json.loads(out)
        self.assertIn("update_key", first)
        PAGES["k1"] = PAGES["k1"].replace("v1", "v2")
        status, _, out = self.post(PAGES["k1"])
        second = json.loads(out)
        self.assertEqual(second["url"], first["url"])
        self.assertEqual(second["status"], "republished")
        site_id = first["site_id"]
        _, _, body = request(self.upstream.server_address[1], "GET", "/" + site_id)
        self.assertIn(b"page A v2", body)
        # unpublished on the server -> the next click publishes a fresh copy
        request(self.upstream.server_address[1], "DELETE", "/v1/sites/" + site_id,
                headers={"Authorization": f"Bearer {TOKEN}"})
        status, _, out = self.post(PAGES["k1"])
        self.assertEqual(status, 200)
        self.assertNotEqual(json.loads(out)["site_id"], site_id)

    def test_unknown_page_gets_new_link_each_time(self):
        a = json.loads(self.post("<p>loose page</p>")[2])
        b = json.loads(self.post("<p>loose page</p>")[2])
        self.assertNotEqual(a["site_id"], b["site_id"])

    def test_upstream_down_gives_502(self):
        settings = relay.Settings()
        settings.upstream = "http://127.0.0.1:1"
        status, raw = relay.upstream_call(settings, "POST", "/v1/sites", {"html_content": "x"}, "t")
        self.assertEqual(status, 502)
        self.assertIn(b"unreachable", raw)

    def test_rejects_browser_and_rebinding(self):
        self.assertEqual(self.post("<p>x</p>", {"Origin": "https://evil.test"})[0], 403)
        self.assertEqual(self.post("<p>x</p>", {"Host": "evil.test"})[0], 403)
        status, _, _ = request(self.port, "POST", "/v1/sites", raw=b'{"html_content":"x"}',
                               headers={"Host": "127.0.0.1", "Content-Type": "text/plain"})
        self.assertEqual(status, 415)


if __name__ == "__main__":
    unittest.main()
