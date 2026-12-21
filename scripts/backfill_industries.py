"""回填持仓与观察池的行业分类缓存。部署迁移后可手动执行一次。"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from app.services.industry_classification import ensure_industries
from app.storage.db import Session
from app.storage.models import Position, WatchlistItem

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


async def main() -> None:
    async with Session() as session:
        pos = set((await session.execute(select(Position.symbol).distinct())).scalars().all())
        watch = set((await session.execute(select(WatchlistItem.symbol).distinct())).scalars().all())
        symbols = sorted(pos | watch)
        log.info("backfill industries for %s symbols", len(symbols))
        result = await ensure_industries(session, symbols)
        await session.commit()
    known = sum(1 for item in result.values() if item.industry)
    unknown = [s for s, item in result.items() if not item.industry]
    log.info("classified %s / %s; unknown=%s", known, len(result), unknown)


if __name__ == "__main__":
    asyncio.run(main())
