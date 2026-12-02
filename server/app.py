#!/usr/bin/env python3
"""lavish-share server: a self-hosted backend for `lavish-axi share`.

Implements the ht-ml.app contract lavish-axi speaks (POST /v1/sites, PUT /v1/sites/<id>)
plus two admin routes that need SHARE_TOKEN (GET /v1/sites, DELETE /v1/sites/<id>), and serves each published
page read-only at /<site_id>.

Standard library only. Configuration comes from the environment:

  SHARE_TOKEN      required; bearer token for creating, listing and deleting pages
  PUBLIC_BASE_URL  required; e.g. https://share.example.com (no trailing slash)
  DATA_DIR         where pages live (default /data)
  MAX_HTML_BYTES   largest page accepted, in bytes (default 10 MiB)
  PORT             listen port (default 8080)
"""

import hashlib
import hmac
import html as htmlmod
import json
import os
import re
import secrets
import sys
import tempfile
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SITE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
HEAD_RE = re.compile(r"<head(\s[^>]*)?>", re.IGNORECASE)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
ROBOTS_META = '<meta name="robots" content="noindex, nofollow, noarchive">'
# Published pages run their own JavaScript. The sandbox gives them an opaque origin, so a
# page can never read cookies or storage of this host, nor of another published page.
PAGE_CSP = (
    "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox "
    "allow-forms allow-modals allow-downloads"
)
COMMON_HEADERS = {
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.token = env.get("SHARE_TOKEN", "")
        if len(self.token) < 24:
            raise SystemExit("SHARE_TOKEN is missing or shorter than 24 characters")
        self.base_url = env.get("PUBLIC_BASE_URL", "").rstrip("/")
        if not self.base_url.startswith(("https://", "http://")):
            raise SystemExit("PUBLIC_BASE_URL must be an http(s) URL")
        self.data_dir = env.get("DATA_DIR", "/data")
        self.max_html = int(env.get("MAX_HTML_BYTES", str(10 * 1024 * 1024)))
        # JSON escaping can grow a page; allow some headroom on the raw request body.
        self.max_body = self.max_html * 3 + 4096
        self.port = int(env.get("PORT", "8080"))
        self.sites_dir = os.path.join(self.data_dir, "sites")
        os.makedirs(self.sites_dir, exist_ok=True)
        key_file = os.path.join(self.data_dir, "cookie.key")
        if not os.path.exists(key_file):
            write_atomic(key_file, secrets.token_bytes(32))
        with open(key_file, "rb") as fh:
            self.cookie_key = fh.read()


def write_atomic(path, data):
    folder = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode(), n=2**14, r=8, p=1).hex()
    return f"scrypt${salt}${digest}"


def check_password(password, stored):
    try:
        _, salt, _ = stored.split("$", 2)
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def add_noindex(page):
    """Put a robots meta tag right after <head>, or in front of the page if it has none."""
    match = HEAD_RE.search(page)
    if match:
        return page[: match.end()] + ROBOTS_META + page[match.end():]
    return ROBOTS_META + page


def page_title(page):
    match = TITLE_RE.search(page)
    if not match:
        return ""
    return htmlmod.unescape(re.sub(r"\s+", " ", match.group(1))).strip()[:200]


class Store:
    def __init__(self, cfg):
        self.cfg = cfg

    def _paths(self, site_id):
        base = os.path.join(self.cfg.sites_dir, site_id)
        return base + ".html", base + ".json"

    def get_meta(self, site_id):
        if not SITE_ID_RE.match(site_id or ""):
            return None
        _, meta_path = self._paths(site_id)
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def get_html(self, site_id):
        html_path, _ = self._paths(site_id)
        with open(html_path, "rb") as fh:
            return fh.read()

    def save(self, site_id, page, meta):
        html_path, meta_path = self._paths(site_id)
        write_atomic(html_path, add_noindex(page).encode("utf-8"))
        write_atomic(meta_path, json.dumps(meta).encode("utf-8"))

    def delete(self, site_id):
        found = False
        for path in self._paths(site_id):
            try:
                os.unlink(path)
                found = True
            except FileNotFoundError:
                pass
        return found

    def all(self):
        out = []
        for name in sorted(os.listdir(self.cfg.sites_dir)):
            if name.endswith(".json"):
                meta = self.get_meta(name[:-5])
                if meta:
                    out.append(meta)
        return out


def make_handler(cfg):
    store = Store(cfg)

    class Handler(BaseHTTPRequestHandler):
        server_version = "lavish-share"
        sys_version = ""

        def log_message(self, fmt, *args):  # one line per request, no query strings or bodies
            path = urllib.parse.urlsplit(self.path).path
            sys.stderr.write(f"{self.log_date_time_string()} {self.command} {path[:80]} {args[1] if len(args) > 1 else ''}\n")

        # ---------- helpers ----------
        def send(self, status, body=b"", ctype="text/plain; charset=utf-8", headers=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(status)
            for key, value in COMMON_HEADERS.items():
                self.send_header(key, value)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def send_json(self, status, obj):
            self.send(status, json.dumps(obj), "application/json")

        def not_found(self):
            self.send(404, "Not found\n")

        def bearer(self):
            value = self.headers.get("Authorization", "")
            return value[7:].strip() if value.startswith("Bearer ") else ""

        def is_admin(self):
            return hmac.compare_digest(self.bearer().encode(), cfg.token.encode())

        def read_body(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.send_json(411, {"error": "Content-Length required"})
                return None
            if length < 0:
                self.send_json(400, {"error": "bad Content-Length"})
                return None
            if length > cfg.max_body:
                self.send_json(413, {"error": f"page too large (limit {cfg.max_html} bytes)"})
                return None
            return self.rfile.read(length)

        def read_page(self):
            raw = self.read_body()
            if raw is None:
                return None
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                self.send_json(400, {"error": "body must be JSON"})
                return None
            page = data.get("html_content") if isinstance(data, dict) else None
            if not isinstance(page, str) or not page.strip():
                self.send_json(400, {"error": "html_content is required"})
                return None
            if len(page.encode("utf-8")) > cfg.max_html:
                self.send_json(413, {"error": f"page too large (limit {cfg.max_html} bytes)"})
                return None
            password = data.get("password")
            password = password.strip() if isinstance(password, str) else ""
            return page, password

        def url_for(self, site_id):
            return f"{cfg.base_url}/{site_id}"

        def public_meta(self, meta):
            return {
                "site_id": meta["site_id"],
                "url": self.url_for(meta["site_id"]),
                "title": meta.get("title", ""),
                "bytes": meta.get("bytes", 0),
                "created": meta.get("created"),
                "updated": meta.get("updated"),
                "password": bool(meta.get("password")),
            }

        def site_from_api_path(self, path):
            rest = path[len("/v1/sites/"):]
            return rest if SITE_ID_RE.match(rest) else None

        def cookie_value(self, site_id, meta):
            msg = f"{site_id}|{meta.get('password', '')}".encode()
            return hmac.new(cfg.cookie_key, msg, hashlib.sha256).hexdigest()

        def has_unlock_cookie(self, site_id, meta):
            raw = self.headers.get("Cookie", "")
            want = self.cookie_value(site_id, meta)
            for part in raw.split(";"):
                name, _, value = part.strip().partition("=")
                if name == f"u_{site_id}" and hmac.compare_digest(value.encode("utf-8", "replace"), want.encode()):
                    return True
            return False

        def password_form(self, site_id, wrong=False):
            note = "<p class=e>Wrong password.</p>" if wrong else ""
            body = (
                "<!doctype html><html lang=en><head><meta charset=utf-8>"
                '<meta name=viewport content="width=device-width,initial-scale=1">'
                f"{ROBOTS_META}<title>Password required</title><style>"
                "html{color-scheme:light dark}body{margin:0;min-height:100vh;display:grid;place-items:center;"
                "font:16px/1.5 system-ui,sans-serif;background:Canvas;color:CanvasText}"
                "form{display:grid;gap:.6rem;padding:1.5rem;max-width:20rem;width:100%}"
                "input,button{font:inherit;padding:.5rem}.e{color:#c00;margin:0}</style></head><body>"
                f'<form method=post action="/{site_id}"><label for=p>This page is password protected.</label>'
                f"{note}<input id=p name=password type=password autofocus required>"
                "<button>Open</button></form></body></html>"
            )
            self.send(401 if wrong else 200, body, "text/html; charset=utf-8")

        # ---------- routes ----------
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/healthz":
                return self.send(200, "ok\n")
            if path == "/robots.txt":
                return self.send(200, "User-agent: *\nDisallow: /\n")
            if path == "/v1/sites":
                if not self.is_admin():
                    return self.send_json(401, {"error": "unauthorized"})
                return self.send_json(200, {"sites": [self.public_meta(m) for m in store.all()]})
            site_id = path.strip("/")
            meta = store.get_meta(site_id) if "/" not in site_id else None
            if not meta:
                return self.not_found()
            if path != f"/{site_id}":
                return self.send(301, "", headers={"Location": f"/{site_id}"})
            if meta.get("password") and not self.has_unlock_cookie(site_id, meta):
                return self.password_form(site_id)
            try:
                body = store.get_html(site_id)
            except FileNotFoundError:
                return self.not_found()
            self.send(200, body, "text/html; charset=utf-8", {"Content-Security-Policy": PAGE_CSP})

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/v1/sites":
                return self.create()
            site_id = path.strip("/")
            meta = store.get_meta(site_id) if "/" not in site_id else None
            if not meta or not meta.get("password"):
                return self.not_found()
            raw = self.read_body()
            if raw is None:
                return
            form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"))
            password = (form.get("password") or [""])[0].strip()
            if not check_password(password, meta["password"]):
                time.sleep(0.5)
                return self.password_form(site_id, wrong=True)
            secure = "; Secure" if cfg.base_url.startswith("https://") else ""
            cookie = (
                f"u_{site_id}={self.cookie_value(site_id, meta)}; Path=/{site_id}; "
                f"HttpOnly; SameSite=Lax; Max-Age=2592000{secure}"
            )
            self.send(303, "", headers={"Location": f"/{site_id}", "Set-Cookie": cookie})

        def create(self):
            if not self.is_admin():
                return self.send_json(401, {"error": "unauthorized"})
            parsed = self.read_page()
            if parsed is None:
                return
            page, password = parsed
            site_id = secrets.token_urlsafe(24)  # 32 characters, 192 random bits
            update_key = secrets.token_urlsafe(32)
            now = int(time.time())
            meta = {
                "site_id": site_id,
                "update_key_sha256": sha256(update_key),
                "password": hash_password(password) if password else "",
                "title": page_title(page),
                "bytes": len(page.encode("utf-8")),
                "created": now,
                "updated": now,
            }
            store.save(site_id, page, meta)
            self.send_json(201, {
                "url": self.url_for(site_id),
                "update_key": update_key,
                "site_id": site_id,
                "status": "published",
            })

        def authorized_for(self, meta):
            if self.is_admin():
                return True
            given = sha256(self.bearer()) if self.bearer() else ""
            return bool(given) and hmac.compare_digest(given, meta.get("update_key_sha256", ""))

        def do_PUT(self):
            path = urllib.parse.urlsplit(self.path).path
            site_id = self.site_from_api_path(path) if path.startswith("/v1/sites/") else None
            meta = store.get_meta(site_id) if site_id else None
            # Same answer for "no such page" and "wrong key", so ids cannot be probed.
            if not meta or not self.authorized_for(meta):
                return self.send_json(401, {"error": "unauthorized (unknown site or wrong update_key)"})
            parsed = self.read_page()
            if parsed is None:
                return
            page, password = parsed
            meta.update({
                "title": page_title(page),
                "bytes": len(page.encode("utf-8")),
                "updated": int(time.time()),
            })
            if password:  # absent keeps the stored one; present sets or rotates it
                meta["password"] = hash_password(password)
            store.save(site_id, page, meta)
            self.send_json(200, {"url": self.url_for(site_id), "site_id": site_id, "status": "published"})

        def do_DELETE(self):
            path = urllib.parse.urlsplit(self.path).path
            site_id = self.site_from_api_path(path) if path.startswith("/v1/sites/") else None
            if not self.is_admin():
                return self.send_json(401, {"error": "unauthorized"})
            if not site_id or not store.delete(site_id):
                return self.send_json(404, {"error": "no such site"})
            self.send_json(200, {"site_id": site_id, "status": "deleted"})

    return Handler


def serve(cfg):
    server = ThreadingHTTPServer(("0.0.0.0", cfg.port), make_handler(cfg))
    server.daemon_threads = True
    sys.stderr.write(f"lavish-share listening on :{cfg.port}, pages at {cfg.base_url}/<id>\n")
    server.serve_forever()


if __name__ == "__main__":
    serve(Config())
