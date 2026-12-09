---
name: dtrpg-manager
description: Use the user's local tabletop RPG library (DTRPG Manager) through its JSON API at http://127.0.0.1:8642. Use whenever a task involves their RPG books, PDFs, DriveThruRPG purchases, game systems, tags, play status, ratings, or picking a game to run, or when writing code that should read or update that library.
---

# DTRPG Manager local API

DTRPG Manager is a program running on this computer that manages the user's tabletop RPG library: DriveThruRPG purchases plus local PDFs. Every feature is exposed as a JSON API.

- **Base URL:** `http://127.0.0.1:8642`
- **Full, current endpoint list:** `GET /api`. Read it when you need an endpoint this page doesn't cover.

## Before you start

Check that the server is up with `curl -s http://127.0.0.1:8642/api`. If the connection is refused, stop and ask the user to start it with `dtrpg-manager serve --no-browser`. Don't try to start it yourself unless they say so, and don't read its SQLite database directly.

## Rules

- **Reading is always fine:** searching, products, tags, suggestions, related products, stats.
- **Ask the user before changing anything.** That covers tags, status, ratings, notes and settings. Before bulk changes, show what will change and how many products are affected.
- **Never call these without explicit permission:**
  - `POST /api/enrich/llm/submit`: costs money and needs `"confirm": true`.
  - `POST /api/sync`, `POST /api/download`, `GET /api/diagnose`: contact DriveThruRPG, which rate-limits.
  - `PATCH /api/config`: changes settings.
  - `DELETE /api/tags/<id>`: removes a tag from every product.
- **Don't fetch whole files by mistake.** `GET /api/products/<id>` includes `raw` (large DriveThruRPG JSON); ignore it. `/files/...` returns whole PDFs, so only fetch one when the task needs the file.

## Conventions

- **POST:** send `Content-Type: application/json`. `{}` or an empty body is fine.
- **PATCH and PUT** take JSON. **DELETE** needs no body.
- **Errors** are `{"error": "..."}` with a status code:
  - 400: bad input
  - 404: unknown product or job
  - 409: a job of that kind is already running
- **Product ids** (`order_product_id`) are strings. Local books look like `local-<16 hex>`.
- **Tag filters** accept an id or `kind:name`, case-insensitive. A bare name means kind `tag`. Examples: `tag=genre:Horror`, `tag=system:Fate`, `tag=solo`.
  - Repeat `tag` for AND, `any_tag` for OR.
  - Tag kinds are `genre`, `category`, `system`, `setting` and `tag`.
  - An unknown tag name is a 400. Call `GET /api/tags` to see what exists.
- **Statuses:** `unread`, `reading`, `read`, `want-to-play`, `playing`, `played`, `shelved`.
- **Product types:** `core-rules`, `supplement`, `adventure`, `campaign`, `setting`, `bestiary`, `map`, `art`, `character-sheet`, `tool`, `fiction`, `other`.

## Common calls

| Goal | Call |
|---|---|
| Search | `GET /api/products?q=…&tag=…&status=…&publisher=…&product_type=…&players=4&min_rating=3&favourite=1&source=dtrpg\|local&downloaded=yes\|no&hide_duplicates=1&sort=name\|publisher\|purchased\|updated\|rating&limit=60&offset=0` → `{"total", "items": [...]}` |
| One product | `GET /api/products/<id>`: adds `files`, `copies` and `pages` to the search fields |
| Random pick | `GET /api/suggest?` with the same filters, plus `count=3`, `weighted=0` (uniform), and `like=<id>` (pick among similar). Returns a list of products. |
| Similar or same line | `GET /api/products/<id>/related` → `{"links", "same_line", "similar"}` |
| All tags | `GET /api/tags` → `[{"id", "kind", "name", "count"}]` |
| Library counts | `GET /api/stats` |
| Everything for a UI | `GET /api/meta`: vocabularies, tags, categories, publishers, stats |
| Set status, rating, etc. | `PATCH /api/products/<id>` with any of `status`, `rating` (0–5), `favourite` (0/1), `exclude_random`, `product_type`, `min_players`, `max_players`, `notes` |
| Add a tag | `POST /api/products/<id>/tags` `{"kind": "genre", "name": "Horror"}` |
| Remove a tag | `DELETE /api/products/<id>/tags/<tag_id>` |
| Bulk changes | `POST /api/bulk/tag` `{"ids", "kind", "name"}` · `POST /api/bulk/meta` `{"ids", "changes": {...}}` |
| Open a book file | `GET /files/<id>/<idx>`, where `idx` is from the product's `files[]`. A file is available once its `local_path` is set. |
| Backup | `GET /api/export.json` |

**Product fields:**

- `order_product_id`, `name`, `publisher`, `description`, `status`, `rating`, `favourite`, `product_type`, `min_players`, `max_players`, `notes`, `source`, `cover_url`
- `tags`: a list of `{"id", "kind", "name", "source", "confidence"}`. A tag's `source` is one of `manual`, `dtrpg`, `rule` or `llm`.
- `files[]` (detail only): `idx`, `filename`, `local_path` and `size`.

## Background jobs

These endpoints return `{"job": "<id>"}` immediately:

- `POST /api/sync`
- `POST /api/download`
- `POST /api/local/scan`
- `POST /api/enrich/pdf`
- `POST /api/enrich/ocr`

To wait for a job, call `GET /api/jobs/<id>?wait=300`. It returns as soon as the job finishes (or after 300 s) with `state` (`running`, `done`, `failed` or `cancelled`), `log` (a list of lines) and `result`. To stop a job, call `POST /api/jobs/<id>/cancel`. `POST /api/download` with `"dry_run": true` lists the files without downloading them, so use it first.

## Examples

```bash
B=http://127.0.0.1:8642
curl -s "$B/api/suggest?tag=genre:horror&status=unread&players=3&count=3" | jq '.[] | {order_product_id, name, publisher}'
curl -s "$B/api/products?tag=system:Fate&limit=500" | jq '.total'
curl -s -X PATCH -H 'Content-Type: application/json' -d '{"status":"played","rating":4}' "$B/api/products/12345"
```

```python
import httpx
api = httpx.Client(base_url="http://127.0.0.1:8642", timeout=330)
picks = api.get("/api/suggest", params={"tag": ["genre:horror", "one-shot"], "count": 3}).json()
api.post(f"/api/products/{picks[0]['order_product_id']}/tags", json={"kind": "tag", "name": "next-session"})
```

Browser JavaScript served from another origin can call the API only if the user adds that origin under **Settings › API access** (`api_cors_origins`). Scripts and server-side code need no setup.
