"""Dedicated public mint observer; contains no private keys or vault mounts."""
import asyncio
from datetime import datetime, timezone
import logging
from pathlib import Path
import tempfile
from sqlalchemy import select
from app.database import AsyncSessionLocal
from app.models import CopyWatch
from app.services.copy_mints import enabled, scan_watch
from app.services import copy_mints, automatic
from app.config import settings


async def step(session_factory=AsyncSessionLocal):
    enabled()
    async with session_factory() as db:
        watches = (await db.scalars(select(CopyWatch).where(CopyWatch.archived_at.is_(None))
            .order_by(CopyWatch.updated_at, CopyWatch.id).limit(100))).all()
        pairs = [(watch.id, chain) for watch in watches for chain in watch.chains]
    slots = asyncio.Semaphore(settings.COPY_SCAN_CONCURRENCY)
    async def scan_pair(watch_id, chain):
        async with slots:
            try:
                async with session_factory() as db:
                    watch = await db.get(CopyWatch, watch_id)
                    if watch and not watch.archived_at:
                        await scan_watch(db, watch, chain)
                        await db.commit()
            except Exception:
                logging.error('Copy pair unavailable watch=%s chain=%s; durable observations retained.',
                              watch_id,chain,exc_info=True)
    await asyncio.gather(*(scan_pair(wid, chain) for wid, chain in pairs))
    return bool(pairs)


async def backfill():
    enabled()
    last_cleanup = datetime.min.replace(tzinfo=timezone.utc)
    while True:
        try:
            now = datetime.now(timezone.utc)
            if (now - last_cleanup).total_seconds() >= settings.COPY_EVENT_CLEANUP_INTERVAL_SECONDS:
                async with AsyncSessionLocal() as db:
                    await automatic.lock_copy_observation(db)
                    expired = await copy_mints.expire_stale_detected_events(db, now)
                    await db.commit()
                    if expired:
                        logging.info('Terminalized %s stale detected copy events.', expired)
                last_cleanup = now
            await step()
            (Path(tempfile.gettempdir()) / 'mintly-copy.heartbeat').touch()
        except Exception:
            logging.error('Public mint observation unavailable; cursor and spending records retained.',exc_info=True)
        await asyncio.sleep(5)


async def run():
    from app.services import fast_copy
    await asyncio.gather(backfill(),fast_copy.run())


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
