"""
Queue Service
Enqueues events into the Redis Stream for asynchronous processing,
with heartbeat-gated single dispatch to in-process BackgroundTasks when
no healthy worker is running.
"""
import logging
from fastapi import BackgroundTasks
from app.core import redis as redis_mod

logger = logging.getLogger("nexops.queue")

STREAM_NAME = "nexops:events"
STREAM_MAXLEN = 10000
HEARTBEAT_KEY = "nexops:worker:heartbeat"


async def enqueue_event(event_id: str, workspace_id: str) -> bool:
    """
    Push event_id and workspace_id into Redis Stream (capped with approximate maxlen).
    Returns False if Redis is unavailable or xadd fails.
    """
    client = redis_mod.redis_client
    if not client:
        logger.warning("Redis client is not available. Queue fallback triggered.")
        return False

    try:
        await client.xadd(
            STREAM_NAME,
            {"event_id": event_id, "workspace_id": workspace_id, "retry_count": "0"},
            maxlen=STREAM_MAXLEN,
            approximate=True,
        )
        logger.info(f"Successfully enqueued event {event_id} for workspace {workspace_id}")
        return True
    except Exception as e:
        logger.error(f"Failed to enqueue event {event_id} to Redis Stream: {e}")
        return False


async def dispatch_event(
    background_tasks: BackgroundTasks,
    event_id: str,
    workspace_id: str,
) -> str:
    """
    Single dispatch path for automation events:
    - If Redis is unavailable or `nexops:worker:heartbeat` is missing/unreadable:
      skip `xadd` and run `_run_automation` in-process.
    - If heartbeat is present: call `enqueue_event` (capped `xadd`); fall back
      to `_run_automation` in-process only if `xadd` fails.
    """
    from app.api.routes.events import _run_automation

    client = redis_mod.redis_client
    worker_healthy = False
    if client:
        try:
            worker_healthy = bool(await client.get(HEARTBEAT_KEY))
        except Exception as hb_err:
            logger.warning(f"Failed to read worker heartbeat from Redis: {hb_err}")

    if not worker_healthy:
        logger.warning(f"Worker heartbeat missing/unreadable or Redis down. Running event {event_id} in-process.")
        background_tasks.add_task(_run_automation, event_id)
        return "in_process"

    enqueued = await enqueue_event(event_id, workspace_id)
    if not enqueued:
        logger.warning(f"Redis xadd failed. Falling back to in-process execution for event {event_id}.")
        background_tasks.add_task(_run_automation, event_id)
        return "in_process"

    return "enqueued"
