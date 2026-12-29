# Restarting the NexOps Stream Worker Without Replaying Backlog

When the GCP worker VM (`scripts/nexops-worker.service`) has been stopped for an extended period, old entries may remain in `nexops:events` — either unread (`>`) or pending/unacknowledged (`PEL`) in consumer group `nexops-workers`.

Production Redis is **Render Key Value**. Follow these steps **in order** so the old worker does not replay the backlog when the VM boots.

## 1. Before the VM boots: reset the consumer group from outside the VM

From your laptop or Render Key Value dashboard (using the **External Key Value URL** from Render — never commit or print credentials):

```bash
# Inspect the backlog (read-only)
redis-cli -u "$RENDER_REDIS_URL" XLEN nexops:events
redis-cli -u "$RENDER_REDIS_URL" XINFO GROUPS nexops:events
redis-cli -u "$RENDER_REDIS_URL" XPENDING nexops:events nexops-workers

# Reset the consumer group past all unread and pending entries
redis-cli -u "$RENDER_REDIS_URL" XGROUP DESTROY nexops:events nexops-workers
redis-cli -u "$RENDER_REDIS_URL" XGROUP CREATE nexops:events nexops-workers '$' MKSTREAM

# Verify pending=0 and lag=0 (or null when empty)
redis-cli -u "$RENDER_REDIS_URL" XINFO GROUPS nexops:events
redis-cli -u "$RENDER_REDIS_URL" XPENDING nexops:events nexops-workers
```

*(Alternatively, run the same commands in the Render Key Value CLI/shell from the Render dashboard.)*

## 2. Boot the VM, then stop and disable the worker service at once

As soon as you can SSH into the VM:

```bash
sudo systemctl stop nexops-worker.service
sudo systemctl disable nexops-worker.service
sudo systemctl status nexops-worker.service
```

Confirm the service is `inactive (dead)` and `disabled`.

## 3. Update the worker VM to current `main`

```bash
cd /opt/nexops/backend
git fetch origin
git checkout main
git pull --ff-only origin main
/opt/nexops/backend/venv/bin/pip install -r requirements.txt
git log -1 --oneline
```

## 4. Reset the consumer group again (before starting the updated worker)

Load `REDIS_URL` from `/opt/nexops/backend/.env` (never print or commit it) — or run from Render Key Value dashboard / laptop again:

```bash
set -a
source /opt/nexops/backend/.env
set +a

redis-cli -u "$REDIS_URL" XGROUP DESTROY nexops:events nexops-workers
redis-cli -u "$REDIS_URL" XGROUP CREATE nexops:events nexops-workers '$' MKSTREAM
redis-cli -u "$REDIS_URL" XINFO GROUPS nexops:events
redis-cli -u "$REDIS_URL" XPENDING nexops:events nexops-workers
```

Confirm `pending` is `0` and `lag` is `0` (or `null` when empty).

## 5. Re-enable and start the worker

```bash
sudo systemctl enable --now nexops-worker.service
sudo journalctl -u nexops-worker.service -n 50 --no-pager
```

On boot, `init_consumer_group()` (`app/worker/stream_consumer.py`) sees `BUSYGROUP`, keeps the `'$'` cursor, and begins publishing `nexops:worker:heartbeat` every 15s (`ex=45`), allowing `dispatch_event()` to resume enqueuing new events.
