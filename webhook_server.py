"""
webhook_server.py
A minimal webhook receiver: accepts POST requests, stores the raw payload
(plus headers and source IP) into a SQLite database, and returns immediately.
A separate process (processor.py) later picks up unprocessed rows and
handles them on a schedule.

Run:
    python webhook_server.py --host 0.0.0.0 --port 8000

Environment variables:
    WEBHOOK_DB_PATH     Path to the SQLite file (default: webhook_data.db)
    WEBHOOK_SECRET      Optional shared secret. If set, incoming requests must
                         include a header 'X-Webhook-Secret: <secret>' OR a
                         valid HMAC-SHA256 signature header 'X-Hub-Signature-256'
                         (GitHub-style: 'sha256=<hexdigest>' over the raw body).
                         If unset, no verification is performed (open endpoint).

Endpoints:
    POST /webhook          Accepts any JSON or raw body, stores it, returns 202.
                           Reachable from anywhere (that's the point of a webhook).
    GET  /health           Returns {"status": "ok"} plus pending/processed counts.
                           Reachable from anywhere (no sensitive data).
    GET  /payloads         List stored payloads (?status=all|pending|processed&limit=50).
                           LOCALHOST ONLY -- returns 403 for any non-loopback caller.
    GET  /payloads/<id>    Fetch one payload by id. LOCALHOST ONLY.
"""

import hashlib
import hmac
import json
import logging
import os
from argparse import ArgumentParser
from functools import wraps

from flask import Flask, abort, jsonify, request

import db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("webhook_server")

DB_PATH = os.environ.get("WEBHOOK_DB_PATH", db.DEFAULT_DB_PATH)
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")

# Initialize the DB at import time, not just in main(), so this also works
# when the app is served by a production WSGI server (e.g. gunicorn
# webhook_server:app) rather than via `python webhook_server.py`.
db.init_db(db_path=DB_PATH)

app = Flask(__name__)

# Loopback addresses only. This intentionally does NOT trust
# X-Forwarded-For / X-Real-IP for this check -- those headers are
# attacker-controllable unless you fully control and trust a reverse proxy
# in front of this app. request.remote_addr reflects the actual TCP peer
# (or the immediate proxy's IP if one sits in front), which is what we want
# to gate on here.
LOCAL_ADDRESSES = {"127.0.0.1", "::1"}


def local_only(f):
    """Restrict a route to requests originating from localhost.

    If this app is deployed behind a reverse proxy on the same machine
    (e.g. nginx on 127.0.0.1 proxying to this app), requests forwarded by
    that proxy will still show up as coming from 127.0.0.1/::1 and will be
    allowed. If the proxy runs on a different host, front that route at
    the proxy layer instead, or tighten this check further.
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        remote_addr = request.remote_addr
        if remote_addr not in LOCAL_ADDRESSES:
            log.warning(
                "Blocked non-local request to %s from %s", request.path, remote_addr
            )
            abort(403, description="This endpoint is only accessible from localhost.")
        return f(*args, **kwargs)

    return wrapper


def _verify_signature(raw_body: bytes) -> bool:
    """Return True if the request is authorized to post a webhook.

    If no secret is configured, verification is skipped (returns True).
    Otherwise accepts either:
      - a plain 'X-Webhook-Secret' header matching WEBHOOK_SECRET, or
      - a GitHub-style 'X-Hub-Signature-256: sha256=<hmac hex digest>' header.
    """
    if not WEBHOOK_SECRET:
        return True

    plain = request.headers.get("X-Webhook-Secret")
    if plain and hmac.compare_digest(plain, WEBHOOK_SECRET):
        return True

    sig_header = request.headers.get("X-Hub-Signature-256", "")
    if sig_header.startswith("sha256="):
        expected = hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
        provided = sig_header.split("=", 1)[1]
        if hmac.compare_digest(expected, provided):
            return True

    return False


@app.route("/webhook", methods=["POST"])
def webhook():
    raw_body = request.get_data()  # bytes, before any parsing

    if not _verify_signature(raw_body):
        log.warning("Rejected webhook: signature/secret verification failed")
        return jsonify({"error": "unauthorized"}), 401

    # Store the payload as text. Pretty-print if it's valid JSON so it's
    # easy to read later; otherwise store the raw decoded body as-is.
    try:
        parsed = request.get_json(force=True, silent=False)
        payload_text = json.dumps(parsed)
    except Exception:
        payload_text = raw_body.decode("utf-8", errors="replace")

    headers_text = json.dumps(dict(request.headers))
    source_ip = request.headers.get("X-Forwarded-For", request.remote_addr) or ""

    row_id = db.insert_payload(
        payload_text=payload_text,
        headers_text=headers_text,
        source_ip=source_ip,
        db_path=DB_PATH,
    )

    log.info("Stored payload id=%s from %s", row_id, source_ip)
    return jsonify({"status": "accepted", "id": row_id}), 202


@app.route("/health", methods=["GET"])
def health():
    stats = db.counts(db_path=DB_PATH)
    return jsonify({"status": "ok", **stats})


@app.route("/payloads", methods=["GET"])
@local_only
def list_payloads():
    """Fetch stored payloads. LOCAL ACCESS ONLY (see local_only decorator).

    Query params:
        status: 'all' (default) | 'pending' | 'processed'
        limit:  max rows to return (default 50)
    """
    status = request.args.get("status", "all")
    if status not in ("all", "pending", "processed"):
        return jsonify({"error": "status must be one of: all, pending, processed"}), 400
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400

    rows = db.fetch_payloads(status=status, limit=limit, db_path=DB_PATH)
    return jsonify({"count": len(rows), "payloads": rows})


@app.route("/payloads/<int:payload_id>", methods=["GET"])
@local_only
def get_payload(payload_id):
    """Fetch a single stored payload by id. LOCAL ACCESS ONLY."""
    row = db.fetch_payload_by_id(payload_id, db_path=DB_PATH)
    if not row:
        return jsonify({"error": "not found"}), 404
    return jsonify(row)


def main():
    global DB_PATH
    parser = ArgumentParser(description="Webhook receiver -> SQLite")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default=DB_PATH, help="SQLite file path")
    args = parser.parse_args()

    DB_PATH = args.db
    db.init_db(db_path=args.db)

    log.info("Starting webhook server on %s:%s (db=%s)", args.host, args.port, args.db)
    if not WEBHOOK_SECRET:
        log.warning(
            "WEBHOOK_SECRET is not set — the /webhook endpoint is UNAUTHENTICATED. "
            "Set the WEBHOOK_SECRET env var for production use."
        )
    app.run(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
