"""Local web UI + JSON API (Flask). Bind to 127.0.0.1 only.

The browser UI uses the same JSON API that other programs on this computer
can call; ``GET /api`` lists every endpoint and API.md describes them."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Any

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException

from . import __version__, enrich, llm
from .api import DtrpgApi
from .related import RelatedIndex, related
from .config import Config
from . import local as local_books
from . import ocr as ocr_mod
from .db import LINK_KINDS, PRODUCT_TYPES, STATUSES, TAG_KINDS, Library
from .suggest import suggest
from .sync import JobManager, download_many, reparse, sync_library

STATIC = Path(__file__).parent / "static"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ORIGIN_RE = re.compile(r"https?://[^/\s]+")


def _hostname(host: str) -> str:
    """Host header without the port: ``localhost:8642`` → ``localhost``, ``[::1]:8642`` → ``::1``."""
    if host.startswith("["):
        return host[1:host.find("]")].lower()
    return host.rsplit(":", 1)[0].lower() if host.count(":") == 1 else host.lower()


def _resolve_tags(lib: Library, values: list[str]) -> list[str]:
    """Tag filters accept ids or ``kind:name`` (``genre:Horror``; a bare name means kind ``tag``)."""
    out, tags = [], None
    for v in values:
        if v.isdigit():
            out.append(v)
            continue
        kind, _, name = v.partition(":") if ":" in v else ("tag", "", v)
        tags = tags if tags is not None else lib.tags()
        match = [t for t in tags if t["kind"] == kind.strip().lower() and t["name"].lower() == name.strip().lower()]
        if not match:
            raise ValueError(f"No such tag {kind}:{name}")
        out.append(str(match[0]["id"]))
    return out


def _filters_from_args(args: Any, lib: Library | None = None) -> dict[str, Any]:
    tags, any_tags = args.getlist("tag"), args.getlist("any_tag")
    if lib is not None:
        tags, any_tags = _resolve_tags(lib, tags), _resolve_tags(lib, any_tags)
    return {
        "q": args.get("q"),
        "publisher": args.get("publisher"),
        "status": args.getlist("status") or None,
        "product_type": args.get("product_type"),
        "favourite": args.get("favourite") in ("1", "true"),
        "min_rating": args.get("min_rating"),
        "players": args.get("players"),
        "downloaded": args.get("downloaded"),
        "tag_ids": tags,
        "filter_ids": args.getlist("filter"),
        "any_tag_ids": any_tags,
        "any_filter_ids": args.getlist("any_filter"),
        "untagged": args.get("untagged") in ("1", "true"),
        "source": args.get("source"),
        "hide_duplicates": args.get("hide_duplicates") in ("1", "true"),
        "include_archived": args.get("include_archived") in ("1", "true"),
        "sort": args.get("sort"),
    }


def _body() -> Any:
    """The request's JSON body; an empty body counts as ``{}``."""
    data = request.get_json(silent=True)
    if data is None:
        if request.get_data():
            raise ValueError("Request body must be valid JSON")
        return {}
    return data


def create_app(cfg: Config, lib: Library | None = None, allowed_hosts: frozenset[str] | None = LOOPBACK_HOSTS) -> Flask:
    """``allowed_hosts``: host names accepted in the Host header (blocks DNS rebinding);
    ``None`` disables the check, for a server deliberately bound to every interface."""
    app = Flask(__name__, static_folder=None)
    app.config["cfg"] = cfg
    lib = lib or Library(cfg.db_path)
    jobs = JobManager()
    rel_index = RelatedIndex(lib)
    cfg_dir = Path(cfg._path).parent if cfg._path else Path(cfg.db_path).parent

    def _cors_ok(origin: str) -> bool:
        return origin.rstrip("/") in {o.rstrip("/") for o in cfg.api_cors_origins}

    @app.before_request
    def request_guard() -> None:
        # DNS rebinding: a web page whose domain resolves to 127.0.0.1 would be
        # "same origin" with this server, so only accept the local host names.
        if allowed_hosts is not None and _hostname(request.host) not in allowed_hosts:
            abort(403, "Host not allowed: use http://127.0.0.1 or http://localhost")
        # CSRF: POSTs must be JSON (a foreign page can't send that without a CORS
        # preflight), and when a browser sends Origin it must be this host or an
        # origin listed in api_cors_origins. PATCH/PUT/DELETE always preflight.
        if request.method in ("POST", "PATCH", "PUT", "DELETE"):
            if request.method == "POST" and not request.is_json:
                abort(415, "Send Content-Type: application/json (an empty body is fine)")
            origin = request.headers.get("Origin")
            if origin and origin.rstrip("/") != request.host_url.rstrip("/") and not _cors_ok(origin):
                abort(403, f"Origin {origin} not allowed; add it under Settings › API access")

    @app.after_request
    def cors_headers(resp: Response) -> Response:
        origin = request.headers.get("Origin")
        if origin and _cors_ok(origin):
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, PUT, DELETE, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
            resp.headers["Access-Control-Max-Age"] = "600"
            resp.vary.add("Origin")
        return resp

    @app.errorhandler(ValueError)
    def bad_value(e: ValueError):
        return jsonify(error=str(e)), 400

    @app.errorhandler(RuntimeError)
    def runtime_error(e: RuntimeError):
        return jsonify(error=str(e)), 400

    @app.errorhandler(HTTPException)
    def http_error(e: HTTPException):
        if request.path.startswith("/api"):  # JSON errors for API clients; HTML pages elsewhere
            return jsonify(error=e.description), e.code
        return e

    def _product_or_404(opid: str) -> dict:
        p = lib.product(opid)
        if not p:
            abort(404, f"No product {opid}")
        return p

    # -- static -----------------------------------------------------------
    @app.get("/")
    def index():
        """The browser UI."""
        return send_from_directory(STATIC, "index.html")

    @app.get("/static/<path:name>")
    def static_file(name: str):
        """UI assets."""
        return send_from_directory(STATIC, name)

    # -- discovery --------------------------------------------------------
    @app.get("/api")
    def api_index():
        """This list: every endpoint with its methods and a one-line description."""
        routes = []
        for rule in sorted(app.url_map.iter_rules(), key=lambda r: r.rule):
            if rule.endpoint in ("index", "static_file"):
                continue
            doc = (app.view_functions[rule.endpoint].__doc__ or "").strip().splitlines()
            routes.append({"path": rule.rule, "methods": sorted(rule.methods - {"HEAD", "OPTIONS"}),
                           "description": doc[0] if doc else ""})
        return jsonify(name="dtrpg-manager", version=__version__, docs="See API.md in the project folder",
                       endpoints=routes)

    # -- reference data ---------------------------------------------------
    @app.get("/api/meta")
    def meta():
        """Vocabularies (statuses, tag kinds, product types, link kinds), all tags, DTRPG categories, publishers, stats, settings."""
        return jsonify(
            statuses=STATUSES, tag_kinds=TAG_KINDS, product_types=PRODUCT_TYPES, link_kinds=LINK_KINDS,
            tags=lib.tags(), dtrpg_filters=lib.dtrpg_filters(), publishers=lib.publishers(),
            stats=lib.stats(), config=cfg.public(), duplicates=lib.duplicate_stats(),
        )

    @app.get("/api/tags")
    def list_tags():
        """All tags with their kind, name, id and product count."""
        return jsonify(lib.tags())

    @app.get("/api/stats")
    def api_stats():
        """Library counts (products, archived, downloaded, …) and duplicate statistics."""
        return jsonify(stats=lib.stats(), duplicates=lib.duplicate_stats())

    # -- products ---------------------------------------------------------
    @app.get("/api/products")
    def products():
        """Search the library: ?q, publisher, status, tag (id or kind:name, AND), any_tag, filter, sort, limit, offset, …"""
        limit = min(int(request.args.get("limit", 60)), 500)
        offset = int(request.args.get("offset", 0))
        return jsonify(lib.search(_filters_from_args(request.args, lib), limit, offset))

    @app.get("/api/products/<opid>")
    def product(opid: str):
        """One product with its metadata, tags, files, copies and raw DriveThruRPG JSON."""
        return jsonify(_product_or_404(opid))

    @app.patch("/api/products/<opid>")
    def update_product(opid: str):
        """Change status, rating, favourite, exclude_random, product_type, min_players, max_players, notes."""
        _product_or_404(opid)
        lib.update_meta(opid, _body())
        return jsonify(lib.product(opid))

    @app.patch("/api/products/<opid>/info")
    def update_info(opid: str):
        """Local books: edit name, publisher and description."""
        _product_or_404(opid)
        lib.update_info(opid, _body())
        return jsonify(lib.product(opid))

    @app.post("/api/products/<opid>/tags")
    def add_tag(opid: str):
        """Add a tag: {"kind": "genre", "name": "Horror"}. Returns the product's tags."""
        _product_or_404(opid)
        body = _body()
        lib.add_tag(opid, body.get("kind", "tag"), body.get("name", ""))
        return jsonify(lib.product(opid)["tags"])

    @app.delete("/api/products/<opid>/tags/<int:tag_id>")
    def remove_tag(opid: str, tag_id: int):
        """Remove a tag from a product (remembered, so automatic passes won't re-add it)."""
        _product_or_404(opid)
        lib.remove_tag(opid, tag_id)
        return jsonify(lib.product(opid)["tags"])

    @app.post("/api/bulk/tag")
    def bulk_tag():
        """Tag many products: {"ids": [...], "kind": "genre", "name": "Horror"}."""
        body = _body()
        ids = [str(i) for i in body.get("ids", [])]
        lib.bulk_tag(ids, body.get("kind", "tag"), body.get("name", ""))
        return jsonify(ok=True, count=len(ids))

    @app.post("/api/bulk/meta")
    def bulk_meta():
        """Change metadata on many products: {"ids": [...], "changes": {"status": "played"}}."""
        body = _body()
        for i in body.get("ids", []):
            lib.update_meta(str(i), body.get("changes", {}))
        return jsonify(ok=True)

    # -- tags -------------------------------------------------------------
    @app.patch("/api/tags/<int:tag_id>")
    def rename_tag(tag_id: int):
        """Rename a tag: {"name": "..."}. Returns all tags."""
        lib.rename_tag(tag_id, _body().get("name", ""))
        return jsonify(lib.tags())

    @app.delete("/api/tags/<int:tag_id>")
    def delete_tag(tag_id: int):
        """Delete a tag everywhere. Returns all tags."""
        lib.delete_tag(tag_id)
        return jsonify(lib.tags())

    # -- suggestion -------------------------------------------------------
    @app.get("/api/suggest")
    def api_suggest():
        """Random pick: the /api/products filters plus count, weighted (1/0), avoid_recent, like (similar to a product id)."""
        f = _filters_from_args(request.args, lib)
        like = request.args.get("like")
        picks = suggest(
            lib, f,
            similarity=rel_index.scores_for(like) if like else None,
            count=min(int(request.args.get("count", 1)), 20),
            weighted=request.args.get("weighted", "1") != "0",
            avoid_recent=int(request.args.get("avoid_recent", 10)),
        )
        return jsonify(picks)

    # -- sync & downloads ---------------------------------------------------
    def _need_key():
        if not cfg.api_key:
            raise ValueError("Set your API key in Settings first")

    @app.post("/api/sync")
    def api_sync():
        """Start a library sync from DriveThruRPG. Returns {"job": id}."""
        _need_key()
        if jobs.running("sync"):
            return jsonify(error="A sync is already running"), 409

        def run(log, cancel):
            with DtrpgApi(cfg.api_key, read_timeout=cfg.request_timeout) as api:
                return sync_library(api, lib, cfg, log, cancel)

        return jsonify(job=jobs.start("sync", run))

    @app.post("/api/download")
    def api_download():
        """Download files: {"ids": [...]} or {"all": true}; optional idx, force, dry_run. Returns {"job": id}."""
        body = _body()
        ids = {str(i) for i in body.get("ids", [])}
        files = [f for f in lib.all_files() if body.get("all") or f["order_product_id"] in ids]
        if idx := body.get("idx"):
            files = [f for f in files if f["idx"] in idx]
        if body.get("dry_run"):
            return jsonify(count=len(files), files=files)
        _need_key()
        if not files:
            return jsonify(error="Nothing to download"), 400
        if jobs.running("download"):
            return jsonify(error="A download is already running; stop it first or wait"), 409
        force = bool(body.get("force"))
        return jsonify(job=jobs.start("download", lambda log, cancel: download_many(cfg, lib, files, log, force, cancel)))

    @app.get("/api/jobs")
    def api_jobs():
        """The 20 most recent background jobs (sync, download, scan, pdf, ocr) with their last log lines."""
        return jsonify(jobs.list())

    @app.get("/api/jobs/<jid>")
    def api_job(jid: str):
        """One job with its full log; ?wait=N blocks up to N seconds (max 300) for it to finish."""
        job = jobs.get(jid, wait=min(max(float(request.args.get("wait", 0)), 0), 300))
        if job is None:
            abort(404, f"No job {jid}")
        return jsonify(job)

    @app.post("/api/jobs/<jid>/cancel")
    def cancel_job(jid: str):
        """Stop a running job."""
        if not jobs.cancel(jid):
            abort(404, f"No job {jid}")
        return jsonify(ok=True)

    @app.get("/api/download-holds")
    def download_holds():
        """Files skipped by "download all" after failing a check, and when they'll be retried."""
        from .sync import on_hold
        out = []
        for f in lib.held_files():
            until = on_hold(f, cfg.hold_failed_hours)
            out.append({**f, "retry_after": until.isoformat(timespec="minutes") if until else None})
        return jsonify(hours=cfg.hold_failed_hours, items=out)

    @app.post("/api/download-holds/clear")
    def clear_holds():
        """Release held files: {"all": true} or {"order_product_id": ..., "idx": ...}."""
        body = _body()
        if body.get("all"):
            return jsonify(cleared=lib.clear_failed())
        if "order_product_id" not in body or "idx" not in body:
            raise ValueError("Pass all=true, or order_product_id and idx")
        return jsonify(cleared=lib.clear_failed(str(body["order_product_id"]), int(body["idx"])))

    @app.get("/api/diagnose")
    def api_diagnose():
        """Raw DriveThruRPG API JSON for the first ?count products (default 3, max 50), for debugging the parser."""
        _need_key()
        count = min(max(int(request.args.get("count", 3)), 1), 50)
        with DtrpgApi(cfg.api_key, read_timeout=cfg.request_timeout) as api:
            auth = api.authenticate()
            page = api.products_page(1, count, archived=False, filters=True)
        return jsonify(auth_response_keys=sorted(auth.keys()), products_page_1=page)

    @app.post("/api/reparse")
    def api_reparse():
        """Re-normalise every product's stored raw JSON (after parser changes). No network access."""
        return jsonify(reparsed=reparse(lib))

    # -- files ----------------------------------------------------------------
    @app.get("/files/<opid>/<int:idx>")
    def open_file(opid: str, idx: int):
        """A downloaded or local book file (only from the download folder or a configured local folder)."""
        row = next((f for f in lib.files_for(opid) if f["idx"] == idx), None)
        if not row or not row["local_path"]:
            abort(404)
        path = Path(row["local_path"]).resolve()
        roots = [Path(r).expanduser().resolve() for r in [cfg.library_path, *cfg.local_folders] if r]
        if not any(r in path.parents for r in roots) or not path.exists():
            abort(404)  # only serve files inside the download folder or a configured local folder
        return send_file(path)

    cover_dir = cfg_dir / "covers"

    @app.get("/covers/<name>")
    def cover(name: str):
        """Cover image of a local book (the product's cover_url points here)."""
        if not re.fullmatch(r"local-[0-9a-f]{16}\.jpg", name):
            abort(404)
        return send_from_directory(cover_dir, name)

    @app.get("/ocr/<name>")
    def ocr_copy(name: str):
        """Searchable PDF copy kept by full-mode OCR."""
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.pdf", name):
            abort(404)
        return send_from_directory(cfg_dir / "ocr", name)

    # -- local books & OCR ------------------------------------------------------
    @app.post("/api/local/scan")
    def api_local_scan():
        """Scan local book folders: {} for the configured ones, or {"folders": [...], "save": true}. Returns {"job": id}."""
        body = _body()
        folders = body.get("folders") or cfg.local_folders
        if not isinstance(folders, list) or not all(isinstance(x, str) for x in folders):
            raise ValueError("folders must be a list of folder paths")
        if not folders:
            raise ValueError("Add at least one local folder in Settings first")
        if jobs.running("local scan"):
            return jsonify(error="A scan is already running"), 409
        if body.get("folders") and body.get("save"):
            cfg.local_folders = sorted(set(cfg.local_folders) | {f.strip() for f in folders if f.strip()})
            cfg.save()
        return jsonify(job=jobs.start("local scan", lambda log, cancel: local_books.scan(
            lib, folders, exclude=[cfg.library_path], cover_dir=cover_dir, log=log, cancel=cancel)))

    @app.get("/api/enrich/ocr")
    def api_ocr_status():
        """Whether ocrmypdf is installed and how many scanned PDFs are waiting for OCR."""
        return jsonify(ocr_mod.status(lib, cfg))

    @app.post("/api/enrich/ocr")
    def api_ocr_run():
        """OCR scanned PDFs: {"mode": "quick"|"full", "force": false, "limit": N}. Returns {"job": id}."""
        if jobs.running("ocr"):
            return jsonify(error="OCR is already running"), 409
        if not ocr_mod.command(cfg):
            raise ValueError("OCR needs ocrmypdf: sudo apt install ocrmypdf — then restart the app")
        body = _body()
        mode = "full" if body.get("mode") == "full" else "quick"
        return jsonify(job=jobs.start("ocr", lambda log, cancel: ocr_mod.run(
            lib, cfg, log, mode=mode, force=bool(body.get("force")), cancel=cancel, ocr_dir=cfg_dir / "ocr",
            limit=body.get("limit"))))

    # -- settings ---------------------------------------------------------
    @app.get("/api/config")
    def get_config():
        """Settings (API keys are masked)."""
        return jsonify(cfg.public())

    @app.patch("/api/config")
    def set_config():
        """Change settings: any subset of the keys GET /api/config returns (except *_set and db_path)."""
        body = _body()
        allowed = {"api_key", "library_path", "omit_publisher", "validate_checksums",
                   "include_archived", "threads", "page_size", "fetch_filters", "request_timeout", "download_delay",
                   "anthropic_api_key", "verify_existing", "hold_failed_hours", "local_folders",
                   "ocr_command", "ocr_language", "ocr_keep_pdf", "api_cors_origins"}
        for k, v in body.items():
            if k not in allowed:
                raise ValueError(f"Unknown setting {k}")
            if k in ("api_key", "anthropic_api_key") and (not v or v.startswith("••••")):
                continue
            if k in ("local_folders", "api_cors_origins"):
                if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    raise ValueError(f"{k} must be a list of strings")
                v = [x.strip().rstrip("/") if k == "api_cors_origins" else x.strip() for x in v if x.strip()]
                if k == "api_cors_origins" and (bad := [o for o in v if not _ORIGIN_RE.fullmatch(o)]):
                    raise ValueError(f"Not an origin (scheme://host[:port], no path): {bad[0]}")
            if k == "threads" and not 1 <= int(v) <= 8:
                raise ValueError("threads must be between 1 and 8")
            setattr(app.config["cfg"], k, type(getattr(cfg, k))(v))
        cfg.save()
        return jsonify(cfg.public())

    # -- export / import ----------------------------------------------------
    @app.get("/api/export.json")
    def export_json():
        """Your metadata (status, rating, tags, notes, …) for every product, as JSON."""
        return Response(
            json.dumps(lib.export_metadata(), indent=2, ensure_ascii=False),
            mimetype="application/json",
            headers={"Content-Disposition": "attachment; filename=dtrpg-metadata.json"},
        )

    @app.get("/api/export.csv")
    def export_csv():
        """The library as CSV, one column per tag kind."""
        rows = lib.export_metadata()
        buf = io.StringIO()
        fields = [k for k in rows[0] if k != "tags"] + list(TAG_KINDS) if rows else ["name"]
        w = csv.DictWriter(buf, fieldnames=fields)
        w.writeheader()
        for r in rows:
            out = {k: v for k, v in r.items() if k != "tags"}
            for kind in TAG_KINDS:
                out[kind] = "; ".join(t["name"] for t in r["tags"] if t["kind"] == kind)
            w.writerow(out)
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=dtrpg-library.csv"})

    @app.post("/api/import")
    def import_json():
        """Import metadata in the /api/export.json format."""
        return jsonify(imported=lib.import_metadata(_body()))

    # -- relationships ---------------------------------------------------------
    @app.get("/api/products/<opid>/related")
    def api_related(opid: str):
        """Linked, same-line and similar products (?n, default 12)."""
        _product_or_404(opid)
        return jsonify(related(lib, rel_index, opid, int(request.args.get("n", 12))))

    @app.post("/api/products/<opid>/links")
    def add_link(opid: str):
        """Link two products: {"target": id, "kind": "related"|"same-line"|…, "note": "..."}."""
        body = _body()
        if "target" not in body:
            raise ValueError("target is required")
        lib.add_link(opid, str(body["target"]), body.get("kind", "related"), body.get("note"))
        return jsonify(lib.links(opid))

    @app.delete("/api/products/<opid>/links/<target>/<kind>")
    def remove_link(opid: str, target: str, kind: str):
        """Remove a link between two products."""
        lib.remove_link(opid, target, kind)
        return jsonify(lib.links(opid))

    # -- enrichment ---------------------------------------------------------------
    @app.get("/api/enrich/config")
    def get_enrich_config():
        """Category mapping and keyword rules used by the auto-tag passes."""
        return jsonify(enrich.load_config(cfg_dir))

    @app.put("/api/enrich/config")
    def put_enrich_config():
        """Replace the category mapping and keyword rules."""
        enrich.save_config(cfg_dir, _body())
        return jsonify(enrich.load_config(cfg_dir))

    @app.post("/api/enrich/dtrpg")
    def api_enrich_dtrpg():
        """Pass 1: turn DriveThruRPG categories into tags and product types."""
        return jsonify(enrich.apply_dtrpg(lib, enrich.load_config(cfg_dir)))

    @app.post("/api/enrich/rules")
    def api_enrich_rules():
        """Pass 2: keyword rules → suggestions to review. {"preview": true} only counts matches."""
        return jsonify(enrich.run_rules(lib, enrich.load_config(cfg_dir), preview=bool(_body().get("preview"))))

    @app.post("/api/enrich/pdf")
    def api_enrich_pdf():
        """Pass 3: read PDFs (text, bookmarks, pages) and suggest types. {"force": true} re-reads. Returns {"job": id}."""
        if jobs.running("pdf"):
            return jsonify(error="PDF reading is already running"), 409
        force = bool(_body().get("force"))
        return jsonify(job=jobs.start("pdf", lambda log, cancel: enrich.extract_pdfs(lib, log, force=force, cancel=cancel)))

    @app.post("/api/enrich/classify")
    def api_enrich_classify():
        """Re-run the content classifier over PDFs already read. {"preview": true} doesn't queue suggestions."""
        return jsonify(enrich.classify_from_content(lib, preview=bool(_body().get("preview"))))

    @app.get("/api/enrich/llm/estimate")
    def api_llm_estimate():
        """Pass 4 cost estimate: ?scope=thin|all, pdf=1|0."""
        return jsonify(llm.estimate(lib, request.args.get("scope", "thin"), request.args.get("pdf", "1") == "1"))

    @app.post("/api/enrich/llm/submit")
    def api_llm_submit():
        """Pass 4: submit a Claude batch. Costs money: {"confirm": true, "scope": "thin", "pdf": true, "limit": N}."""
        body = _body()
        if not body.get("confirm"):
            raise ValueError("Submitting costs money: send confirm=true after reviewing the estimate")
        client = llm.make_client(cfg.anthropic_api_key)
        return jsonify(llm.submit(lib, client, body.get("scope", "thin"), bool(body.get("pdf", True)), body.get("limit")))

    @app.get("/api/enrich/llm/batches")
    def api_llm_batches():
        """Submitted Claude batches and their status."""
        return jsonify(llm.batches(lib))

    @app.post("/api/enrich/llm/batches/<bid>/collect")
    def api_llm_collect(bid: str):
        """Fetch a finished Claude batch's results into the review queue."""
        return jsonify(llm.collect(lib, llm.make_client(cfg.anthropic_api_key), bid))

    # -- review queue -------------------------------------------------------------
    def _sugg_filters(src) -> dict:
        return {k: src.get(k) for k in ("status", "source", "kind", "min_confidence", "order_product_id")}

    @app.get("/api/suggestions")
    def api_suggestions():
        """Review queue: ?status, source, kind, min_confidence, order_product_id, limit, offset."""
        f = _sugg_filters(request.args)
        return jsonify(lib.suggestions(f, min(int(request.args.get("limit", 100)), 500), int(request.args.get("offset", 0))))

    @app.post("/api/suggestions/<action>")
    def api_decide(action: str):
        """accept or reject suggestions: {"ids": [...]}, or {"all_matching": true, ...filters}."""
        if action not in ("accept", "reject"):
            abort(404)
        body = _body()
        f = _sugg_filters(body)
        if body.get("ids"):
            f["ids"] = body["ids"]
        elif not body.get("all_matching"):
            raise ValueError("Pass ids, or all_matching=true with filters")
        return jsonify(decided=lib.decide_suggestions(f, accept=action == "accept"))

    return app
