# lavish-share

[![CI](https://github.com/lucas-saldanha-werneck/lavish-share/actions/workflows/test.yml/badge.svg)](https://github.com/lucas-saldanha-werneck/lavish-share/actions/workflows/test.yml)
[![License](https://img.shields.io/github/license/lucas-saldanha-werneck/lavish-share)](LICENSE)

Self-hosted, read-only share links for [lavish-axi](https://github.com/kunchenguid/lavish-axi) pages.

Lavish already has a **Publish link** item in its editor menu (and a `lavish-axi share` command). By default it uploads the page to ht-ml.app, a third-party host. lavish-share points that same button at a server you run, so:

- the link opens without any login, read-only, at an address with 192 random bits (`https://share.example.com/<32 characters>`);
- clicking **Publish link** again on the same page updates the same link instead of making a new one;
- your Lavish editor (and whatever protects it, such as Cloudflare Access) stays exactly as it is: only a static copy of the page leaves your machine, never the editor, its notes or its scripts.

Nothing in lavish-axi is patched. It uses the documented `LAVISH_AXI_HTML_APP_API_URL` setting ([self-hosting contract](https://github.com/kunchenguid/lavish-axi/blob/main/docs/self-hosting-share.md)).

## How it fits together

```
browser ─ Publish link ─> Lavish server (your computer)
                              │  POST /v1/sites  (no secret)
                              v
                      lavish-share relay  127.0.0.1:4396   adds the publish token,
                              │                            recognises the page, reuses its link
                              v
                      lavish-share server  https://share.example.com
                              │
                              v
                      GET /<site_id>  -> the page, read-only, noindex
```

| Part | Where | What it does |
|---|---|---|
| `server/app.py` | a server (Docker + Traefik) | Stores pages, serves them at `/<site_id>`. Publishing, listing and deleting need the publish token; republishing needs the page's own `update_key`. |
| `relay/relay.py` | your computer, `127.0.0.1` only | Holds the token so neither Lavish nor the browser ever sees it. Asks the local Lavish server which open page exported exactly this HTML; if that page was published before, republishes it in place. |
| `bin/lavish-share` | your computer | `list`, `unpublish`, `status`. |

## What a published copy is

- The page as Lavish exports it (local images and CSS inlined), without the editor, the annotation scripts or any token.
- `<meta name="robots" content="noindex, nofollow, noarchive">` is added, and every response carries `X-Robots-Tag: noindex`. `/robots.txt` disallows everything.
- Served with `Content-Security-Policy: sandbox allow-scripts ...` (no `allow-same-origin`): the page's own JavaScript runs, but in an opaque origin that cannot read cookies or storage of the share host or of any other published page. Pages that rely on `localStorage` must already cope with it failing, as they do inside Lavish.
- `/`, unknown ids and anything else answer 404. There is no directory listing.
- `Cache-Control: no-store`, so an update or an unpublish shows at once.
- A password typed in the Publish dialog is honoured: the page then asks for it first.
- Largest page: 10 MiB (`MAX_HTML_BYTES`). Bigger requests get 413.

## Setup

### 1. Server

```
git clone https://github.com/lucas-saldanha-werneck/lavish-share && cd lavish-share
mkdir -p /opt/lavish-share/data && cp -r server deploy/docker-compose.yml /opt/lavish-share/
chown 10001 /opt/lavish-share/data
cat > /opt/lavish-share/.env <<EOF        # chmod 600
SHARE_TOKEN=<random, 32+ characters>
SHARE_HOST=share.example.com
EOF
cd /opt/lavish-share && docker compose up -d --build
```

The compose file assumes Traefik v2 with a `letsencrypt` resolver on an external `traefik-public` network, and Cloudflare in front (it only accepts Cloudflare's IP ranges; drop that middleware otherwise). Do not put an access gate on this host: the point is that anyone with a link can read it.

### 2. Relay (macOS)

```
mkdir -p ~/.config/lavish-share
echo 'LAVISH_SHARE_UPSTREAM=https://share.example.com' > ~/.config/lavish-share/env
# put the same SHARE_TOKEN in ~/.config/lavish-share/token, chmod 600
relay/install-macos.sh            # LaunchAgent, starts at login; --remove to undo
ln -s "$PWD/bin/lavish-share" ~/.local/bin/lavish-share
```

### 3. Point Lavish at the relay

Set `LAVISH_AXI_HTML_APP_API_URL=http://127.0.0.1:4396` in the environment that starts `lavish-axi` (for Claude Code: `env` in `~/.claude/settings.json`). Do **not** set `LAVISH_AXI_HTML_APP_TOKEN`: the relay adds the token.

The Lavish server reads this when it starts, and one server is shared by every page. A server that was already running keeps publishing to ht-ml.app until it restarts (it exits by itself after 30 idle minutes). `lavish-share status` tells you which one the running server uses.

## Use

1. In the Lavish page, open the **⋮** menu (top right) and choose **Publish link**.
2. Leave the password empty and press **Publish**. Copy the URL from the dialog. (The dialog's text still names ht-ml.app; that text is built into Lavish.)
3. Changed the page? Publish again: same URL, new content.

```
lavish-share list                       # every published copy, newest first
lavish-share unpublish <id|url|file>    # delete one; its link answers 404 from then on
lavish-share status                     # relay, server, and where Lavish publishes to
```

## Security notes

- Publishing requires the token, which lives only in the relay's token file and in the server's `.env`. Republishing a page requires that page's `update_key`, which the server stores only as a SHA-256 hash.
- The relay listens on `127.0.0.1` only and refuses requests that carry an `Origin` header, that are not `application/json`, or whose `Host` is not local. Those three checks stop a web page open in your browser from using the relay to publish under your domain (cross-site POST, HTML form, DNS rebinding).
- The relay reads Lavish's state file and the export of open pages; it never writes to Lavish.
- Same-page detection compares the exact exported HTML with each open Lavish page, so a page is only ever republished over its own earlier copy. A page Lavish does not have open (for example `lavish-axi share` on a file with no session) gets a new link each time.

## Tests

`bash tests/run.sh` (Python 3.10+, standard library only).

MIT licensed.
