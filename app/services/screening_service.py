"""主动筛选 v2：全市场快照初筛 + 东财 F10 富化 + 设计文档权重评分 + 一票否决。

评分权重对齐设计文档 7.2 节（部分维度用可获取数据代理，已在卡片标注）。
分数仅代表研究优先级，低PE/高股息不等于买入信号。
"""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.providers.fundamentals import fetch_financial_summary
from app.services.market_context import gather_price_context
from app.storage.db import Session
from app.storage.models import Security

log = logging.getLogger(__name__)
_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}

SNAPSHOT_STALE_HOURS = 12


async def refresh_market_snapshot(session: AsyncSession, force: bool = False) -> int:
    """新浪 hs_a 列表 → 全市场 PE/PB/市值快照。新鲜度 = PE 已填充且 12h 内刷新。"""
    if not force:
        populated = (
            await session.execute(
                select(func.count()).select_from(Security).where(Security.pe.is_not(None))
            )
        ).scalar()
        latest = (await session.execute(select(func.max(Security.updated_at)))).scalar()
        if (
            populated
            and populated > 3000
            and latest
            and datetime.now(timezone.utc).replace(tzinfo=None) - latest
            < timedelta(hours=SNAPSHOT_STALE_HOURS)
        ):
            return 0
    total = 0
    page = 1
    async with httpx.AsyncClient(timeout=15, headers=_HEADERS) as client:
        while page <= 80:
            resp = await client.get(
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData",
                params={"page": str(page), "num": "100", "sort": "symbol", "asc": "1", "node": "hs_a"},
            )
            resp.raise_for_status()
            rows = resp.json()
            if not rows:
                break
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            for d in rows:
                raw = (d.get("symbol") or "").strip().lower()
                name = (d.get("name") or "").strip()
                if raw.startswith("sh"):
                    market, code = "SH", raw[2:]
                elif raw.startswith("sz"):
                    market, code = "SZ", raw[2:]
                elif raw.startswith("bj"):
                    market, code = "BJ", raw[2:]
                else:
                    continue
                if not (code.isdigit() and len(code) == 6):
                    continue
                symbol = f"{code}.{market}"

                def _f(key: str) -> Decimal | None:
                    try:
                        v = float(d.get(key))
                        return Decimal(str(v)) if v > 0 else None
                    except (TypeError, ValueError):
                        return None

                pe, pb = _f("per"), _f("pb")
                mktcap_yi = None
                try:
                    if d.get("mktcap") not in (None, "", 0, "0"):
                        mktcap_yi = Decimal(str(float(d["mktcap"]) / 10000)).quantize(Decimal("0.01"))
                except (TypeError, ValueError):
                    pass
                stmt = mysql_insert(Security).values(
                    symbol=symbol, name=name, market=market,
                    pe=pe, pb=pb, mktcap_yi=mktcap_yi, updated_at=now,
                )
                stmt = stmt.on_duplicate_key_update(
                    name=stmt.inserted.name, pe=stmt.inserted.pe,
                    pb=stmt.inserted.pb, mktcap_yi=stmt.inserted.mktcap_yi,
                    updated_at=now,
                )
                await session.execute(stmt)
                total += 1
            page += 1
    await session.flush()
    log.info("market snapshot refreshed: %s rows", total)
    return total


SCREEN_CRITERIA: dict[str, dict[str, Any]] = {
    "dividend": {
        "label": "红利候选池",
        "where": [
            Security.pe > 0, Security.pe < 15,
            Security.pb > 0, Security.pb < 1.5,
            Security.mktcap_yi >= 300,
        ],
        "order": Security.pb.asc(),
        "note": "初筛标准：0<PE<15、PB<1.5、总市值≥300亿，按 PB 升序取前 20",
    },
    "value": {
        "label": "优质价值候选池",
        "where": [
            Security.pe > 2, Security.pe < 20,
            Security.mktcap_yi >= 100,
        ],
        "order": Security.pe.asc(),
        "note": "初筛标准：2<PE<20、总市值≥100亿，按 PE 升序取前 20",
    },
}

PRESET_CYCLICAL = [
    "601088.SH", "601225.SH", "601899.SH", "600019.SH", "600585.SH",
    "600309.SH", "601857.SH", "601600.SH", "600111.SH", "002714.SZ",
    "600028.SH", "601168.SH", "000898.SZ", "601633.SH", "601225.SH",
]


@dataclass
class ScreenRow:
    symbol: str
    name: str
    score: float
    veto: bool = False
    veto_reason: str = ""
    pe: float | None = None
    pb: float | None = None
    profit_yoy: float | None = None
    revenue_yoy: float | None = None
    roe: float | None = None
    debt_ratio: float | None = None
    ocf_per_share: float | None = None
    components: dict = field(default_factory=dict)


def _debt_safe(debt: float | None, symbol: str) -> float:
    if debt is None:
        return 0.0
    bankish = symbol.startswith(("6013", "6019", "600016", "601166", "600036"))
    threshold = 95.0 if (bankish or debt > 80) else 70.0
    return max(0.0, 15 * (1 - debt / threshold))


async def _enrich_and_score(kind: str, picks: list[Security], note: str) -> tuple[str, list[ScreenRow], str]:
    labels = {"dividend": "红利候选池", "value": "优质价值候选池", "cyclical": "行业周期候选池"}
    sem = asyncio.Semaphore(4)

    async def enrich(sym: str) -> dict:
        async with sem:
            try:
                async with Session() as session:
                    fin = await fetch_financial_summary(sym, periods=1)
                    return fin[0] if fin else {}
            except Exception:  # noqa: BLE001
                return {}

    fins = await asyncio.gather(*(enrich(p.symbol) for p in picks))

    rows: list[ScreenRow] = []
    for sec, fin in zip(picks, fins):
        pe = float(sec.pe) if sec.pe else None
        pb = float(sec.pb) if sec.pb else None
        profit_yoy = fin.get("net_profit_yoy_pct")
        rev_yoy = fin.get("revenue_yoy_pct")
        roe = fin.get("weighted_roe_pct")
        debt = fin.get("debt_ratio_pct")
        ocf = fin.get("ocf_per_share")
        row = ScreenRow(symbol=sec.symbol, name=sec.name, score=0.0, pe=pe, pb=pb,
                        profit_yoy=profit_yoy, revenue_yoy=rev_yoy, roe=roe,
                        debt_ratio=debt, ocf_per_share=ocf)
        if profit_yoy is not None and profit_yoy < -50:
            row.veto = True
            row.veto_reason = f"净利同比 {profit_yoy:+.1f}%（一票否决）"

        if kind == "dividend":
            sus = 30.0 if (profit_yoy is not None and profit_yoy > 0) else (15.0 if profit_yoy is not None and profit_yoy > -5 else 0.0)
            safe = 25.0 if (ocf is not None and ocf > 0) else 0.0
            stable = 20.0 if (rev_yoy is not None and rev_yoy > 0) else 0.0
            val = max(0.0, 15 * (1 - min(pb or 2.0, 2.0) / 2.0)) if pb else 0.0
            gov = 5.0
            row.score = round(sus + safe + stable + val + gov, 1)
            row.components = {"分红可持续(代理)": round(sus), "财务安全(现金流)": round(safe), "经营稳定": round(stable), "估值": round(val), "治理(未评分)": 5}
        elif kind == "value":
            moat = 25.0 * min(roe or 0, 20) / 20
            cash = 25.0 if (ocf is not None and ocf > 0) else 0.0
            val = max(0.0, 25 * (1 - min(pe or 20, 20) / 20)) if pe else 0.0
            grow = 0.0
            if rev_yoy is not None and rev_yoy > 5:
                grow += 8.0
            elif rev_yoy is not None and rev_yoy > 0:
                grow += 4.0
            if profit_yoy is not None and profit_yoy > 0:
                grow += 7.0
            gov = 5.0
            row.score = round(moat + cash + val + grow + gov, 1)
            row.components = {"质量(ROE代理)": round(moat), "现金流": round(cash), "估值安全边际": round(val), "增长": round(grow), "治理(未评分)": 5}
        else:  # cyclical
            async with Session() as session:
                ctx = await gather_price_context(session, sec.symbol, days=420)
            pos = 0.5
            if ctx and ctx.get("high_250d") and ctx["high_250d"] > ctx["low_250d"] and ctx.get("last_close"):
                pos = max(0.0, min(1.0, (ctx["last_close"] - ctx["low_250d"]) / (ctx["high_250d"] - ctx["low_250d"])))
            pos_s = 25 * (1 - pos)
            mom = 0.0
            if ctx and ctx.get("chg_60d_pct") is not None:
                mom = max(0.0, min(25.0, 12.5 + ctx["chg_60d_pct"] / 4))
            earn = 20.0 if (profit_yoy is not None and profit_yoy > 0) else (10.0 if profit_yoy is not None and profit_yoy > -10 else 0.0)
            safe = _debt_safe(debt, sec.symbol)
            val = max(0.0, 15 * (1 - min(pe or 15, 15) / 15)) if pe else 0.0
            row.score = round(pos_s + mom + earn + safe + val, 1)
            row.components = {"周期位置": round(pos_s), "供需改善(动量代理)": round(mom), "盈利改善": round(earn), "负债安全": round(safe), "周期估值": round(val)}

        rows.append(row)

    rows.sort(key=lambda r: (r.veto, -r.score))
    return labels[kind], rows, note


async def screen_dividend(session: AsyncSession, enrich_n: int = 20) -> tuple[str, list[ScreenRow], str]:
    stmt = select(Security).where(*SCREEN_CRITERIA["dividend"]["where"]).order_by(
        SCREEN_CRITERIA["dividend"]["order"], Security.mktcap_yi.desc()
    ).limit(enrich_n)
    picks = (await session.execute(stmt)).scalars().all()
    return await _enrich_and_score("dividend", picks, SCREEN_CRITERIA["dividend"]["note"])


async def screen_value(session: AsyncSession, enrich_n: int = 20) -> tuple[str, list[ScreenRow], str]:
    stmt = select(Security).where(*SCREEN_CRITERIA["value"]["where"]).order_by(
        SCREEN_CRITERIA["value"]["order"], Security.mktcap_yi.desc()
    ).limit(enrich_n)
    picks = (await session.execute(stmt)).scalars().all()
    return await _enrich_and_score("value", picks, SCREEN_CRITERIA["value"]["note"])


async def screen_cyclical(session: AsyncSession, enrich_n: int = 20) -> tuple[str, list[ScreenRow], str]:
    note = "预设周期代表池（行业分类数据源未接入，暂无法全市场自动扩池）"
    from app.services.portfolio_service import normalize_symbol

    syms = [normalize_symbol(s) for s in PRESET_CYCLICAL]
    picks = (
        (await session.execute(select(Security).where(Security.symbol.in_([s for s in syms if s]))))
        .scalars()
        .all()
    )
    return await _enrich_and_score("cyclical", picks, note)


async def run_screening(pool_key: str, limit: int = 20) -> tuple[str, list[ScreenRow], str]:
    async with Session() as session:
        await refresh_market_snapshot(session)
        await session.commit()
        if pool_key == "dividend":
            return await screen_dividend(session, limit)
        if pool_key == "value":
            return await screen_value(session, limit)
        return await screen_cyclical(session, limit)


def score_tier(score: float) -> str:
    if score >= 85:
        return "🥇 优先研究"
    if score >= 75:
        return "🥈 重点观察"
    if score >= 60:
        return "🥉 储备"
    return "观察"
