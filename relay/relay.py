#!/usr/bin/env python3
"""lavish-share relay: runs next to lavish-axi on your own computer, on 127.0.0.1 only.

lavish-axi's "Publish link" menu item (and `lavish-axi share`) posts the page to
$LAVISH_AXI_HTML_APP_API_URL. Point that at this relay. The relay:

  * adds the publish token, so the token never sits in lavish-axi's environment or in the
    browser;
  * recognises which open Lavish page the HTML came from (by asking the local Lavish server
    for each open page's export and comparing bytes) and, if that page was published
    before, republishes it in place, so the same page keeps the same link;
  * passes `PUT /v1/sites/<id>` (republish with an update_key) straight through.

Configuration (environment):
  LAVISH_SHARE_UPSTREAM    required; e.g. https://share.example.com
  LAVISH_SHARE_TOKEN_FILE  file holding the publish token (default ~/.config/lavish-share/token)
  LAVISH_SHARE_STATE       page -> site map (default ~/.local/state/lavish-share/sites.json)
  LAVISH_STATE_FILE        lavish-axi state (default ~/.lavish-axi/state.json)
  LAVISH_SHARE_RELAY_PORT  listen port (default 4396)
Unset values are also read from ~/.config/lavish-share/env (KEY=value lines).
"""

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
LOCAL_HOSTS = {"127.0.0.1", "localhost"}
MAX_BODY = 25 * 1024 * 1024


def env_path(name, default):
    return os.path.expanduser(os.environ.get(name, default))


def load_env_file(path="~/.config/lavish-share/env"):
    """KEY=value lines; real environment variables win."""
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as fh:
            for line in fh:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    os.environ.setdefault(key.strip(), value.strip())
    except FileNotFoundError:
        pass


class Settings:
    def __init__(self):
        load_env_file()
        self.upstream = os.environ.get("LAVISH_SHARE_UPSTREAM", "").rstrip("/")
        if not self.upstream.startswith(("https://", "http://")):
            raise SystemExit("LAVISH_SHARE_UPSTREAM must be an http(s) URL")
        self.token_file = env_path("LAVISH_SHARE_TOKEN_FILE", "~/.config/lavish-share/token")
        self.state_file = env_path("LAVISH_SHARE_STATE", "~/.local/state/lavish-share/sites.json")
        self.lavish_state = env_path("LAVISH_STATE_FILE", "~/.lavish-axi/state.json")
        self.port = int(os.environ.get("LAVISH_SHARE_RELAY_PORT", "4396"))

    def token(self):
        with open(self.token_file, "r", encoding="utf-8") as fh:
            return fh.read().strip()


_lock = threading.Lock()


def load_map(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_map(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def open_sessions(lavish_state):
    """Open Lavish sessions, most recently updated first: [(file, origin, key)]."""
    try:
        with open(lavish_state, "r", encoding="utf-8") as fh:
            sessions = (json.load(fh) or {}).get("sessions") or {}
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    rows = []
    for item in sessions.values():
        if not isinstance(item, dict) or item.get("status") == "ended":
            continue
        url = urllib.parse.urlsplit(str(item.get("url", "")))
        if url.hostname not in LOCAL_HOSTS and url.hostname != "::1":
            continue
        rows.append((item.get("updated_at", ""), item.get("file", ""), f"{url.scheme}://{url.netloc}", item.get("key", "")))
    rows.sort(reverse=True)
    return [(f, origin, key) for _, f, origin, key in rows if f and key]


def find_page_file(page, lavish_state):
    """Which open Lavish page exports to exactly this HTML? Returns its file path or None."""
    for file, origin, key in open_sessions(lavish_state):
        try:
            with urllib.request.urlopen(f"{origin}/api/{urllib.parse.quote(key)}/export", timeout=10) as resp:
                if resp.read().decode("utf-8", "replace") == page:
                    return file
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return None


def upstream_call(settings, method, path, body, bearer):
    req = urllib.request.Request(
        settings.upstream + path,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method=method,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bearer}",
            "User-Agent": "lavish-share-relay",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
    except (urllib.error.URLError, OSError) as err:  # down, unreachable, timed out
        reason = getattr(err, "reason", err)
        return 502, json.dumps({"error": f"share server unreachable: {reason}"}).encode("utf-8")


def make_handler(settings):
    class Handler(BaseHTTPRequestHandler):
        server_version = "lavish-share-relay"
        sys_version = ""

        def log_message(self, fmt, *args):
            sys.stderr.write(f"{self.log_date_time_string()} {self.command} {self.path[:60]} {args[1] if len(args) > 1 else ''}\n")

        def reply(self, status, raw, ctype="application/json"):
            if isinstance(raw, (dict, list)):
                raw = json.dumps(raw).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def guard(self):
            """Only local, non-browser callers. A web page in any browser on this machine could
            otherwise POST here and publish arbitrary HTML under your domain: browsers always
            send Origin on such requests (lavish-axi's Node fetch does not; it does send
            Sec-Fetch-Mode, so that header cannot be used), a form cannot send JSON, and the
            Host check stops DNS rebinding."""
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            if host not in LOCAL_HOSTS and host != "::1":
                self.reply(403, {"error": "bad host"})
                return None
            if self.headers.get("Origin"):
                self.reply(403, {"error": "browser requests are not accepted"})
                return None
            if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                self.reply(415, {"error": "application/json required"})
                return None
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.reply(411, {"error": "Content-Length required"})
                return None
            if length < 0 or length > MAX_BODY:
                self.reply(413, {"error": "page too large"})
                return None
            try:
                data = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self.reply(400, {"error": "body must be JSON"})
                return None
            if not isinstance(data, dict) or not isinstance(data.get("html_content"), str):
                self.reply(400, {"error": "html_content is required"})
                return None
            return data

        def do_GET(self):
            if self.path == "/healthz":
                return self.reply(200, b"ok\n", "text/plain")
            self.reply(404, {"error": "not found"})

        def do_POST(self):
            if urllib.parse.urlsplit(self.path).path != "/v1/sites":
                return self.reply(404, {"error": "not found"})
            data = self.guard()
            if data is None:
                return
            page = data["html_content"]
            body = {"html_content": page}
            if isinstance(data.get("password"), str) and data["password"].strip():
                body["password"] = data["password"]
            file = find_page_file(page, settings.lavish_state)
            with _lock:
                known = load_map(settings.state_file).get(file) if file else None
            if known:
                status, raw = upstream_call(settings, "PUT", f"/v1/sites/{known['site_id']}", body, known["update_key"])
                if status == 200:
                    with _lock:
                        sites = load_map(settings.state_file)
                        entry = sites.setdefault(file, dict(known))
                        entry["republished"] = entry.get("republished", 0) + 1
                        save_map(settings.state_file, sites)
                    return self.reply(200, {
                        "url": known["url"],
                        "update_key": known["update_key"],
                        "site_id": known["site_id"],
                        "status": "republished",
                    })
                if status not in (401, 404):
                    return self.reply(status, raw)
                # The copy was unpublished on the server: fall through and publish a new one.
            try:
                token = settings.token()
            except OSError:
                return self.reply(500, {"error": f"publish token not readable at {settings.token_file}"})
            status, raw = upstream_call(settings, "POST", "/v1/sites", body, token)
            if status in (200, 201) and file:
                try:
                    site = json.loads(raw)
                    with _lock:
                        sites = load_map(settings.state_file)
                        sites[file] = {k: site[k] for k in ("site_id", "url", "update_key")}
                        save_map(settings.state_file, sites)
                except (json.JSONDecodeError, KeyError, TypeError):
                    pass
            self.reply(200 if status == 201 else status, raw)

        def do_PUT(self):
            path = urllib.parse.urlsplit(self.path).path
            if not path.startswith("/v1/sites/"):
                return self.reply(404, {"error": "not found"})
            data = self.guard()
            if data is None:
                return
            auth = self.headers.get("Authorization", "")
            key = auth[7:].strip() if auth.startswith("Bearer ") else ""
            status, raw = upstream_call(settings, "PUT", path, data, key)
            self.reply(status, raw)

    return Handler


def main():
    settings = Settings()
    server = ThreadingHTTPServer(("127.0.0.1", settings.port), make_handler(settings))
    server.daemon_threads = True
    sys.stderr.write(f"lavish-share relay on http://127.0.0.1:{settings.port} -> {settings.upstream}\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
