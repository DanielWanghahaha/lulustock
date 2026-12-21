"""持仓行业分类缓存：F10 拉取后写入 securities，缺分类时再补。"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.industry import canonical_industry, industry_from_institution_list
from app.domain.industry_exposure import HoldingIndustry, classify_holding
from app.providers.industry import fetch_industry_profile
from app.storage.models import Security

log = logging.getLogger(__name__)

INDUSTRY_CACHE_DAYS = 30
_FETCH_CONCURRENCY = 4


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fresh(row: Security | None, now: datetime) -> bool:
    if row is None or not row.industry_name or row.industry_updated_at is None:
        return False
    return now - row.industry_updated_at < timedelta(days=INDUSTRY_CACHE_DAYS)


def _market_of(symbol: str) -> str:
    _, _, suffix = symbol.partition(".")
    return suffix if suffix in {"SH", "SZ", "BJ"} else ""


async def _upsert_industry(
    session: AsyncSession,
    symbol: str,
    *,
    name: str | None,
    em2016: str | None,
    csrc: str | None,
    industry_name: str | None,
    source: str,
    updated_at: datetime,
) -> None:
    market = _market_of(symbol)
    display_name = (name or "").strip() or symbol
    stmt = mysql_insert(Security).values(
        symbol=symbol,
        name=display_name[:32],
        market=market,
        industry_name=industry_name,
        industry_em2016=(em2016 or None),
        industry_csrc=(csrc or None),
        industry_source=source,
        industry_updated_at=updated_at,
        updated_at=updated_at,
    )
    stmt = stmt.on_duplicate_key_update(
        industry_name=stmt.inserted.industry_name,
        industry_em2016=stmt.inserted.industry_em2016,
        industry_csrc=stmt.inserted.industry_csrc,
        industry_source=stmt.inserted.industry_source,
        industry_updated_at=stmt.inserted.industry_updated_at,
    )
    await session.execute(stmt)


async def ensure_industries(session: AsyncSession, symbols: list[str]) -> dict[str, HoldingIndustry]:
    """确保给定代码有行业分类；返回每只股票的归一结果（未知则为 industry=None）。"""
    uniq = [s for s in dict.fromkeys(symbols) if s]
    if not uniq:
        return {}
    now = _utcnow()
    rows = (
        (await session.execute(select(Security).where(Security.symbol.in_(uniq))))
        .scalars()
        .all()
    )
    by_symbol = {r.symbol: r for r in rows}
    stale = [s for s in uniq if not _fresh(by_symbol.get(s), now)]

    sem = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def _one(symbol: str) -> tuple[str, dict[str, str] | None]:
        async with sem:
            try:
                profile = await fetch_industry_profile(symbol)
            except Exception:  # noqa: BLE001
                log.exception("industry fetch failed %s", symbol)
                profile = None
            return symbol, profile

    fetched = dict(await asyncio.gather(*(_one(s) for s in stale))) if stale else {}

    for symbol in stale:
        profile = fetched.get(symbol)
        existing = by_symbol.get(symbol)
        if profile:
            industry_name = canonical_industry(profile.get("em2016")) or industry_from_institution_list(symbol)
            await _upsert_industry(
                session,
                symbol,
                name=profile.get("name") or (existing.name if existing else None),
                em2016=profile.get("em2016"),
                csrc=profile.get("csrc"),
                industry_name=industry_name,
                source=profile.get("source") or "eastmoney_f10_em2016",
                updated_at=now,
            )
            continue
        fallback = industry_from_institution_list(symbol)
        if fallback:
            await _upsert_industry(
                session,
                symbol,
                name=existing.name if existing else None,
                em2016=existing.industry_em2016 if existing else None,
                csrc=existing.industry_csrc if existing else None,
                industry_name=fallback,
                source="financial_institutions",
                updated_at=now,
            )
            continue
        # 拉取失败且无名单兜底：保留旧缓存；没有旧值则保持未知，下次再试。
        if existing and existing.industry_name:
            log.warning("industry refresh failed, keep cached %s=%s", symbol, existing.industry_name)

    await session.flush()
    rows = (
        (await session.execute(select(Security).where(Security.symbol.in_(uniq))))
        .scalars()
        .all()
    )
    by_symbol = {r.symbol: r for r in rows}
    result: dict[str, HoldingIndustry] = {}
    for symbol in uniq:
        row = by_symbol.get(symbol)
        result[symbol] = classify_holding(
            symbol,
            industry_name=row.industry_name if row else None,
            em2016=row.industry_em2016 if row else None,
        )
    return result
