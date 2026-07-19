# Webhook → SQLite → Scheduled Processor

Two small, independent scripts sharing one SQLite database:

- **`webhook_server.py`** — a Flask app that receives POST requests at
  `/webhook`, stores the payload (plus headers + source IP) into SQLite,
  and responds immediately (HTTP 202). It never blocks on processing.
- **`processor.py`** — runs on a timer (default every 30 minutes) or on
  demand, pulls every unprocessed row, runs your "agent" logic against it
  (`process_payload()`), and marks each row as processed.

They only communicate through the SQLite file, so you can restart, redeploy,
or scale either one independently.

## Files

```
db.py               shared SQLite access layer (schema, insert, fetch, mark-processed)
webhook_server.py    Flask webhook receiver + local-only fetch endpoints
processor.py         scheduled/on-demand processor ("the agent")
requirements.txt     Python dependencies (flask, gunicorn)
setup.sh             one-time setup: venv, secret, systemd services (daemonized)
```

## Endpoints

| Method | Path              | Access          | Purpose                                            |
|--------|-------------------|-----------------|-----------------------------------------------------|
| POST   | `/webhook`        | Anyone          | Receive and store a payload                        |
| GET    | `/health`         | Anyone          | `{"status":"ok", total, pending, processed}`        |
| GET    | `/payloads`       | **Localhost only** | List stored payloads (`?status=all\|pending\|processed&limit=50`) |
| GET    | `/payloads/<id>`  | **Localhost only** | Fetch one payload by id                             |

`/payloads` and `/payloads/<id>` return **403** for any request whose real
TCP peer isn't `127.0.0.1`/`::1` — this check is on `request.remote_addr`,
not on headers like `X-Forwarded-For`, so it can't be spoofed by a client
claiming to be local. If you put a reverse proxy in front of this app on
the *same* machine, requests it forwards will still appear as local and
will be allowed; if your proxy runs elsewhere, restrict access to these
paths at the proxy instead.

## Quickest path: one-time automated setup

```bash
chmod +x setup.sh
./setup.sh
```

This creates a virtualenv, generates a random `WEBHOOK_SECRET` into `.env`,
and installs + starts two daemonized systemd services:
- `webhook-server.service` — runs the app under `gunicorn`, survives reboots,
  restarts automatically on failure.
- `payload-processor.service` — runs `processor.py` in its default loop mode
  (every 30 minutes), same restart guarantees.

Customize before running:
```bash
WEBHOOK_PORT=9000 PROCESSOR_INTERVAL=3600 ./setup.sh   # hourly instead of every 30 min
```

Manage afterward:
```bash
sudo systemctl status webhook-server payload-processor
journalctl -u webhook-server -f
journalctl -u payload-processor -f
sudo systemctl restart webhook-server
sudo systemctl stop webhook-server payload-processor
```

The generated secret lives in `.env` (`chmod 600`) — that's the value
senders must put in the `X-Webhook-Secret` header.

## Manual setup (if you'd rather not use systemd)

```bash
pip install -r requirements.txt --break-system-packages   # or use a venv
```

**1. Start the webhook receiver:**

```bash
export WEBHOOK_SECRET="some-long-random-string"   # optional but recommended
python webhook_server.py --host 0.0.0.0 --port 8000 --db webhook_data.db
```

Test it:
```bash
curl -X POST http://localhost:8000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Secret: some-long-random-string" \
  -d '{"event": "example", "value": 42}'

curl http://localhost:8000/health
```

**2. Start the processor** (in a separate terminal / separate process manager):

```bash
python processor.py --db webhook_data.db --interval 1800   # every 30 min
# or
python processor.py --db webhook_data.db --interval 3600   # every hour
```

To run it as a one-shot instead (e.g. driven by system cron rather than an
internal loop):

```bash
python processor.py --db webhook_data.db --once
```
Cron example (every 30 minutes):
```
*/30 * * * * cd /path/to/project && /usr/bin/python3 processor.py --once >> processor.log 2>&1
```

## Customizing what "processing" does

Open `processor.py` and edit `process_payload(row)`. Each `row` is a dict:

```python
{
    "id": 42,
    "received_at": "2026-07-19T12:00:00+00:00",
    "source_ip": "1.2.3.4",
    "headers": "{...json string...}",
    "payload": "{...json string, or raw text if not JSON...}",
}
```

That's the hook point for your agent: call an LLM, forward to Slack, write
to another data store, trigger a workflow — whatever "processed" means for
your use case. If it raises an exception, the row is still marked processed
but the error message is stored in the `error` column so you can audit
failures later (it won't retry forever by default).

## Security notes

- Set `WEBHOOK_SECRET` in production. Without it, `/webhook` accepts
  unauthenticated requests from anyone who can reach the port.
- The server checks either a plain `X-Webhook-Secret` header or a
  GitHub-style HMAC signature in `X-Hub-Signature-256: sha256=<hex>`.
- Put this behind a reverse proxy (nginx/Caddy) with TLS if it's
  internet-facing. `setup.sh` already serves the app via `gunicorn` rather
  than Flask's dev server; for manual runs, do the same:
  ```bash
  gunicorn -w 2 -b 0.0.0.0:8000 webhook_server:app
  ```
- `/payloads` and `/payloads/<id>` are locked to loopback requests only —
  see the Endpoints table above.

## Scaling notes

- SQLite handles this workload comfortably at low/medium volume. The shared
  `threading.Lock` in `db.py` serializes writes within the receiver process;
  if you run multiple receiver processes/workers behind a load balancer,
  consider switching to Postgres for true multi-process write safety.
- `fetch_unprocessed()` takes a `limit`, so a processor run never tries to
  load an unbounded backlog into memory at once.
