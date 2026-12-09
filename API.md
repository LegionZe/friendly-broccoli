# Local API

Every feature of DTRPG Manager is available as a JSON API over HTTP, so other programs on this computer (scripts, a VTT module, a launcher, a Discord bot running locally) can search the library, tag books, get random picks, start syncs and downloads, and open files. The browser UI uses this same API.

- **Base URL:** `http://127.0.0.1:8642` (or `http://localhost:8642`), while `dtrpg-manager serve` is running.
- **Endpoint list:** `GET /api` returns every endpoint with its methods and a one-line description. It is generated from the code, so it is always current.

**For Claude in other projects:** [integrations/claude/dtrpg-manager/SKILL.md](integrations/claude/dtrpg-manager/SKILL.md) is a Claude Code skill that teaches Claude this API: conventions, the common calls, and which calls need the user's permission. Install it for every project:

```bash
mkdir -p ~/.claude/skills/dtrpg-manager
cp integrations/claude/dtrpg-manager/SKILL.md ~/.claude/skills/dtrpg-manager/
```

To install it for one project only, copy it to that project's `.claude/skills/dtrpg-manager/` instead. Other AI tools can be given the file as plain instructions.

## Running it in the background

`dtrpg-manager serve --no-browser` starts the server without opening a browser. To keep it running on Linux, add a systemd user service at `~/.config/systemd/user/dtrpg-manager.service`:

```ini
[Unit]
Description=DTRPG Manager

[Service]
ExecStart=%h/dtrpg-manager/friendly-broccoli/.venv/bin/dtrpg-manager serve --no-browser
Restart=on-failure

[Install]
WantedBy=default.target
```

Adjust the path in `ExecStart`, then run `systemctl --user enable --now dtrpg-manager`. Use `--port` to change the port.

## Conventions

- **Requests:** a POST must send `Content-Type: application/json`. The body may be empty, which counts as `{}`. PATCH and PUT take a JSON body. DELETE needs no body.
- **Responses** are JSON. Errors are `{"error": "message"}` with a 4xx status:
  - 400: bad input
  - 403: Host or Origin not allowed
  - 404: no such product or job
  - 409: a job of that kind is already running
  - 415: the POST is not JSON
- **Product ids** are DriveThruRPG `orderProductId`s, as strings. Local books have ids that start with `local-`.
- **Tag filters** take a tag id or `kind:name`, for example `tag=genre:Horror` or `tag=system:Fate`. A bare name means kind `tag`. Names are case-insensitive. `GET /api/tags` lists tags with their ids. Tag kinds are `genre`, `category`, `system`, `setting` and `tag`.

## Long-running jobs

Sync, download, local scan, PDF reading and OCR run in the background. Each of these endpoints returns `{"job": "<id>"}` at once.

- `GET /api/jobs/<id>` returns the job's `state` (`running`, `done`, `failed` or `cancelled`), its full `log`, and its `result` when finished.
- `GET /api/jobs/<id>?wait=60` waits up to 60 seconds (maximum 300) and answers as soon as the job finishes, so there's no need to poll in a tight loop.
- `POST /api/jobs/<id>/cancel` stops a job.
- Only one job of each kind runs at a time. Starting another returns 409.
- Jobs are kept in memory and are lost when the server restarts.

## Endpoints

### Library

| Method | Path | What it does |
|---|---|---|
| GET | `/api/products` | Search. Query parameters: `q` (searches name, publisher, notes and description), `publisher`, `status` (repeatable), `product_type`, `tag` (repeatable, AND), `any_tag` (repeatable, OR), `filter` / `any_filter` (DriveThruRPG category ids), `favourite=1`, `min_rating`, `players` (fits this many), `downloaded=yes\|no`, `source=dtrpg\|local`, `untagged=1`, `hide_duplicates=1`, `include_archived=1`, `sort=name\|publisher\|purchased\|updated\|rating`, `limit` (≤ 500, default 60), `offset`. Returns `{"total", "items"}`. |
| GET | `/api/products/<id>` | One product: metadata, tags, files (with `local_path` once downloaded), duplicate copies, page count and the raw DriveThruRPG JSON. |
| PATCH | `/api/products/<id>` | Change `status`, `rating` (0–5), `favourite`, `exclude_random`, `product_type`, `min_players`, `max_players` or `notes`. |
| PATCH | `/api/products/<id>/info` | Local books only: change `name`, `publisher` or `description`. |
| POST | `/api/products/<id>/tags` | `{"kind": "genre", "name": "Horror"}`. Returns the product's tags. |
| DELETE | `/api/products/<id>/tags/<tag_id>` | Remove a tag. The removal is remembered, so the auto-tag passes don't add it back. |
| POST | `/api/bulk/tag` | `{"ids": [...], "kind": ..., "name": ...}` |
| POST | `/api/bulk/meta` | `{"ids": [...], "changes": {"status": "played"}}` |
| GET | `/api/tags` | All tags, with product counts. |
| PATCH / DELETE | `/api/tags/<tag_id>` | Rename (`{"name": ...}`) or delete a tag. |
| GET | `/api/meta` | Everything the UI needs at once: vocabularies (statuses, product types, link kinds), tags, DriveThruRPG categories, publishers, stats and settings. |
| GET | `/api/stats` | Counts only. |

Statuses: `unread`, `reading`, `read`, `want-to-play`, `playing`, `played`, `shelved`.

### Random pick and related products

| Method | Path | What it does |
|---|---|---|
| GET | `/api/suggest` | Takes the same filters as `/api/products`, plus `count` (≤ 20), `weighted=0` for a uniform pick, `avoid_recent` (default 10), and `like=<id>` to pick among products similar to that one. |
| GET | `/api/products/<id>/related` | Linked, same-line and similar products (`n`, default 12). |
| POST | `/api/products/<id>/links` | `{"target": "<id>", "kind": "sequel-of", "note": "..."}`. Kinds: `related`, `same-line`, `supplement-of`, `requires`, `sequel-of`. |
| DELETE | `/api/products/<id>/links/<target>/<kind>` | Remove a link. |

### Files

| Method | Path | What it does |
|---|---|---|
| GET | `/files/<id>/<idx>` | The file itself (PDF and so on). `idx` comes from the product's `files` list. Only files inside the download folder or a configured local folder are served. |
| GET | `/covers/<name>` | A local book's cover. The product's `cover_url` points here. |
| GET | `/ocr/<name>` | A searchable copy saved by full-mode OCR. |

### DriveThruRPG sync and downloads

| Method | Path | What it does |
|---|---|---|
| POST | `/api/sync` | Starts a sync job. |
| POST | `/api/download` | `{"ids": [...]}` or `{"all": true}`. Optional: `idx` (a list of file indexes), `force`, and `dry_run` (lists the files without downloading them). Starts a download job. |
| GET | `/api/download-holds` | Files held back after a failed check. |
| POST | `/api/download-holds/clear` | Release held files: `{"all": true}` or `{"order_product_id", "idx"}`. |
| POST | `/api/reparse` | Re-run the parser over stored raw JSON. No network access. |
| GET | `/api/diagnose?count=3` | Raw DriveThruRPG API JSON, for debugging. |

### Local books and OCR

| Method | Path | What it does |
|---|---|---|
| POST | `/api/local/scan` | `{}` scans the configured folders. `{"folders": [...], "save": true}` scans the given folders and adds them to the settings. Starts a scan job. |
| GET | `/api/enrich/ocr` | Whether OCR is available, and how many scans are waiting. |
| POST | `/api/enrich/ocr` | `{"mode": "quick"\|"full", "force": false, "limit": N}`. Starts an OCR job. |

### Auto-tagging and the review queue

| Method | Path | What it does |
|---|---|---|
| POST | `/api/enrich/dtrpg` | Pass 1: DriveThruRPG categories → tags. |
| POST | `/api/enrich/rules` | Pass 2: keyword rules. `{"preview": true}` counts matches only. |
| POST | `/api/enrich/pdf` | Pass 3: read PDFs. Starts a pdf job. |
| POST | `/api/enrich/classify` | Re-run the content classifier on PDFs already read. Accepts `{"preview": true}`. |
| GET | `/api/enrich/llm/estimate?scope=thin\|all&pdf=1` | Pass 4 cost estimate. |
| POST | `/api/enrich/llm/submit` | Pass 4. **Costs money**, so it needs `{"confirm": true}`. Also takes `scope`, `pdf` and `limit`. |
| GET | `/api/enrich/llm/batches` | Submitted batches. |
| POST | `/api/enrich/llm/batches/<bid>/collect` | Import a finished batch. |
| GET / PUT | `/api/enrich/config` | Category mapping and keyword rules. |
| GET | `/api/suggestions` | Review queue: `status`, `source`, `kind`, `min_confidence`, `order_product_id`, `limit`, `offset`. |
| POST | `/api/suggestions/accept` and `/api/suggestions/reject` | `{"ids": [...]}`, or `{"all_matching": true, "source": "rule", ...}`. |

### Settings and backup

| Method | Path | What it does |
|---|---|---|
| GET / PATCH | `/api/config` | Settings. API keys are masked on read. PATCH accepts any subset of the keys. |
| GET | `/api/export.json` and `/api/export.csv` | Metadata backup. |
| POST | `/api/import` | Restore from `export.json`. |

## Examples

```bash
# A random unplayed horror one-shot for 3 players
curl 'http://127.0.0.1:8642/api/suggest?tag=genre:horror&tag=one-shot&status=unread&players=3'

# Mark a book as played and favourite it
curl -X PATCH --json '{"status": "played", "favourite": 1}' http://127.0.0.1:8642/api/products/12345

# Sync, then wait for it to finish
job=$(curl -s --json '{}' http://127.0.0.1:8642/api/sync | jq -r .job)
curl "http://127.0.0.1:8642/api/jobs/$job?wait=300" | jq .state
```

`curl --json` needs curl 7.82 or newer. With an older curl, use `-H 'Content-Type: application/json' -d '{}'` instead.

```python
import httpx

api = httpx.Client(base_url="http://127.0.0.1:8642", timeout=330)
pick = api.get("/api/suggest", params={"tag": ["system:Fate"], "count": 1}).json()[0]
print(pick["name"], pick["publisher"])
api.post(f"/api/products/{pick['order_product_id']}/tags", json={"kind": "tag", "name": "next-session"})

job = api.post("/api/download", json={"ids": [pick["order_product_id"]]}).json()["job"]
print(api.get(f"/api/jobs/{job}", params={"wait": 300}).json()["state"])
```

## Calling from a web page (CORS)

A web page served from another address can't call the API unless you allow its origin. An example is a VTT module running at `http://localhost:30000`. To allow one, add it under **Settings › API access**, or:

```bash
curl -X PATCH --json '{"api_cors_origins": ["http://localhost:30000"]}' http://127.0.0.1:8642/api/config
```

Programs that aren't web pages (scripts, desktop apps, curl) don't need this.

## Security

- The server listens on `127.0.0.1` only. The API has no password, so any program running on this computer can use it, just as it can open the UI.
- **DNS rebinding:** requests are refused unless the `Host` header is `127.0.0.1`, `localhost` or `[::1]` (or the host given to `--host`). This stops a malicious website from pointing its own domain at your computer to reach the API.
- **Cross-site requests:** POSTs must be JSON. When a browser sends an `Origin` header, it must be this server or an origin you have allowed. Other websites therefore can't change anything, even while the server is running.
- `serve --host 0.0.0.0` exposes the API, including your settings and files, to your whole network, and turns the Host check off. Don't do this on an untrusted network.
