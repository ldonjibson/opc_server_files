"""
processor.py
Runs on a schedule (default: every 30 minutes) and processes any payload
rows in SQLite that haven't been handled yet. This is where your "agent"
logic goes -- customize `process_payload()` to call an LLM, hit another
API, write files, etc.

Run continuously (foreground loop, e.g. under systemd/supervisor):
    python processor.py --interval 1800          # every 30 minutes
    python processor.py --interval 3600          # every hour

Run once and exit (useful for cron instead of an internal loop):
    python processor.py --once

Environment variables:
    WEBHOOK_DB_PATH   Path to the SQLite file (must match webhook_server.py)
"""

import json
import logging
import os
import signal
import sys
import time
from argparse import ArgumentParser

import db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("processor")

DB_PATH = os.environ.get("WEBHOOK_DB_PATH", db.DEFAULT_DB_PATH)

_stop = False


def _handle_signal(signum, frame):
    global _stop
    log.info("Received signal %s, will stop after current batch", signum)
    _stop = True


def process_payload(row: dict) -> None:
    """
    Your "agent" logic goes here.

    `row` looks like:
        {
            "id": 42,
            "received_at": "2026-07-19T12:00:00+00:00",
            "source_ip": "1.2.3.4",
            "headers": "{...json string...}",
            "payload": "{...json string, or raw text...}",
        }

    Raise an exception if processing fails -- the row will be marked
    processed with the error message recorded, so it won't be retried
    forever, but you'll have a record of what went wrong.

    Example ideas for what to put here:
      - Parse row["payload"] as JSON and route it based on event type.
      - Call an LLM (e.g. Claude) with the payload as input and act on
        the response.
      - Forward a summary to Slack/email.
      - Write structured rows into another table or file.
    """
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = row["payload"]  # not JSON, use raw text

    log.info("Processing payload id=%s: %s", row["id"], _truncate(payload))

    # --- Replace this block with real processing/agent logic ---
    # e.g. result = my_agent.handle(payload)
    # ------------------------------------------------------------


def _truncate(obj, limit: int = 300) -> str:
    text = json.dumps(obj) if not isinstance(obj, str) else obj
    return text if len(text) <= limit else text[:limit] + "...(truncated)"


def run_once(db_path: str, batch_limit: int = 200) -> int:
    """Process all currently-pending rows (up to batch_limit). Returns count processed."""
    rows = db.fetch_unprocessed(limit=batch_limit, db_path=db_path)
    if not rows:
        log.info("No pending payloads.")
        return 0

    log.info("Found %d pending payload(s).", len(rows))
    done = 0
    for row in rows:
        error = None
        try:
            process_payload(row)
        except Exception as exc:  # noqa: BLE001 - we want to record any failure
            error = str(exc)
            log.exception("Error processing payload id=%s", row["id"])
        db.mark_processed(row["id"], error=error, db_path=db_path)
        done += 1
    log.info("Processed %d payload(s).", done)
    return done


def main():
    parser = ArgumentParser(description="Periodic processor for stored webhook payloads")
    parser.add_argument("--db", default=DB_PATH, help="SQLite file path")
    parser.add_argument(
        "--interval",
        type=int,
        default=1800,
        help="Seconds between processing runs when looping (default: 1800 = 30 min)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process pending rows once and exit (good for cron)",
    )
    parser.add_argument(
        "--batch-limit",
        type=int,
        default=200,
        help="Max rows to process per run",
    )
    args = parser.parse_args()

    db.init_db(db_path=args.db)

    if args.once:
        run_once(args.db, args.batch_limit)
        return

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    log.info("Starting processor loop: every %ds (db=%s)", args.interval, args.db)
    while not _stop:
        try:
            run_once(args.db, args.batch_limit)
        except Exception:
            log.exception("Unexpected error during processing run")

        # Sleep in small increments so SIGTERM/SIGINT are handled promptly.
        slept = 0
        while slept < args.interval and not _stop:
            time.sleep(min(5, args.interval - slept))
            slept += 5

    log.info("Processor loop stopped.")
    sys.exit(0)


if __name__ == "__main__":
    main()
