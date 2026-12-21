"""主动筛选 v2：全市场快照初筛 + 东财 F10 富化 + 设计文档权重评分 + 一票否决。

红利池在估值初筛后接入已实施现金分红：近 12 个月股息率、近 3 年分红连续性。
治理分在缺少质押率/审计意见前不再给固定分，红利/价值得分按剩余权重归一到 100。
中长期财务以最近年报为主，最新一期只作为净利恶化的附加否决。
财务评分样本扩大到约 60 只，预排序不再只取最低 PE/PB；ST、*ST、退市名称与北交所代码不进入候选。
分数仅代表研究优先级，低PE/高股息不等于买入信号。
"""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.debt_safety import debt_safety_score
from app.domain.dividends import (
    DividendMetrics,
    compute_dividend_metrics,
    dividend_screen_reject_reason,
)
from app.domain.screening_financials import ScreeningFinancials, build_screening_financials
from app.domain.screening_universe import (
    DIVIDEND_FETCH_CAP,
    FINANCIAL_ENRICH_N,
    filter_screening_universe,
    select_dividend_fetch_universe,
    select_fallback_enrichment_candidates,
    select_value_enrichment_candidates,
)
from app.providers.dividends import fetch_dividend_history
from app.providers.fundamentals import fetch_financial_summary, fetch_last_prices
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


DIVIDEND_PRESCREEN_N = DIVIDEND_FETCH_CAP
DIVIDEND_SOURCE_MIN_SUCCESS = 0.5

SCREEN_CRITERIA: dict[str, dict[str, Any]] = {
    "dividend": {
        "label": "红利候选池",
        "where": [
            Security.pe > 0, Security.pe < 15,
            Security.pb > 0, Security.pb < 2.0,
            Security.mktcap_yi >= 300,
        ],
        "note": (
            "初筛：0<PE<15、PB<2.0、总市值≥300亿，排除 ST/*ST/退市与北交所；"
            "估值合格样本优先全部补分红（超过 120 只时按 PB/PE/市值综合截断）。"
            "再要求近12个月已实施现金股息率≥3%、近3年至少2年分红。"
            "支付率可计算且>100%或年报EPS≤0时剔除。通过后最多 60 只进入财务评分。"
            "财务评分以最近年报为主，最新一期仅作恶化否决。"
        ),
    },
    "value": {
        "label": "优质价值候选池",
        "where": [
            Security.pe > 2, Security.pe < 20,
            Security.mktcap_yi >= 100,
        ],
        "note": (
            "初筛：2<PE<20、总市值≥100亿，排除 ST/*ST/退市与北交所；"
            "按低估值、大市值与综合预排序分层取约 60 只做财务评分。"
            "财务评分以最近年报为主，最新一期仅作恶化否决。"
        ),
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
    report_date: str | None = None
    report_basis: str | None = None
    latest_report_date: str | None = None
    latest_profit_yoy: float | None = None
    dividend_yield_pct: float | None = None
    dps_ttm: float | None = None
    dividend_years_3y: int | None = None
    payout_ratio_pct: float | None = None
    components: dict = field(default_factory=dict)


def normalize_score(raw: float, raw_max: float) -> float:
    if raw_max <= 0:
        return 0.0
    return round(max(0.0, raw) * 100.0 / raw_max, 1)


def score_dividend_components(
    *,
    pb: float | None,
    profit_yoy: float | None,
    rev_yoy: float | None,
    ocf: float | None,
    metrics: DividendMetrics | None,
    dividend_data_used: bool,
) -> tuple[float, dict[str, int]]:
    """红利评分，满分 100。治理未评分，不计入总分。"""
    safe = 20.0 if (ocf is not None and ocf > 0) else 0.0
    stable = 10.0 if (rev_yoy is not None and rev_yoy > 0) else 0.0
    val = max(0.0, 10 * (1 - min(pb or 2.0, 2.0) / 2.0)) if pb else 0.0

    if dividend_data_used and metrics is not None and metrics.fetch_ok:
        yld = metrics.dividend_yield_pct or 0.0
        yield_s = max(0.0, min(30.0, 30.0 * yld / 6.0))
        years = metrics.years_paid_3y or 0
        cont_s = 20.0 * min(years, 3) / 3.0
        payout = metrics.payout_ratio_pct
        if payout is None:
            pay_s = 0.0
        elif 20.0 <= payout <= 80.0:
            pay_s = 10.0
        elif 0.0 < payout < 20.0 or 80.0 < payout <= 100.0:
            pay_s = 5.0
        else:
            pay_s = 0.0
        raw = yield_s + cont_s + pay_s + safe + stable + val
        components = {
            "股息率": round(yield_s),
            "分红连续性": round(cont_s),
            "支付率": round(pay_s),
            "财务安全(现金流)": round(safe),
            "经营稳定": round(stable),
            "估值": round(val),
        }
        return normalize_score(raw, 100.0), components

    sus = 30.0 if (profit_yoy is not None and profit_yoy > 0) else (
        15.0 if profit_yoy is not None and profit_yoy > -5 else 0.0
    )
    safe_fb = 25.0 if (ocf is not None and ocf > 0) else 0.0
    stable_fb = 20.0 if (rev_yoy is not None and rev_yoy > 0) else 0.0
    val_fb = max(0.0, 15 * (1 - min(pb or 2.0, 2.0) / 2.0)) if pb else 0.0
    raw = sus + safe_fb + stable_fb + val_fb
    components = {
        "分红可持续(代理)": round(sus),
        "财务安全(现金流)": round(safe_fb),
        "经营稳定": round(stable_fb),
        "估值": round(val_fb),
    }
    return normalize_score(raw, 90.0), components


def score_value_components(
    *,
    pe: float | None,
    roe: float | None,
    profit_yoy: float | None,
    rev_yoy: float | None,
    ocf: float | None,
) -> tuple[float, dict[str, int]]:
    """价值评分，去掉固定治理分后按 90 分归一到 100。"""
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
    raw = moat + cash + val + grow
    components = {
        "质量(ROE代理)": round(moat),
        "现金流": round(cash),
        "估值安全边际": round(val),
        "增长": round(grow),
    }
    return normalize_score(raw, 90.0), components


def _debt_safe(debt: float | None, symbol: str) -> float:
    return debt_safety_score(debt, symbol)


async def _enrich_and_score(
    kind: str,
    picks: list[Security],
    note: str,
    dividend_metrics: dict[str, DividendMetrics] | None = None,
    dividend_data_used: bool = False,
) -> tuple[str, list[ScreenRow], str]:
    labels = {"dividend": "红利候选池", "value": "优质价值候选池", "cyclical": "行业周期候选池"}
    sem = asyncio.Semaphore(4)

    async def enrich(sym: str) -> ScreeningFinancials:
        async with sem:
            try:
                annuals, latest = await asyncio.gather(
                    fetch_financial_summary(sym, periods=5, annual_only=True),
                    fetch_financial_summary(sym, periods=1, annual_only=False),
                )
                return build_screening_financials(annuals, latest)
            except Exception:  # noqa: BLE001
                return ScreeningFinancials.empty()

    fins = await asyncio.gather(*(enrich(p.symbol) for p in picks))

    rows: list[ScreenRow] = []
    for sec, fin in zip(picks, fins):
        pe = float(sec.pe) if sec.pe else None
        pb = float(sec.pb) if sec.pb else None
        profit_yoy = fin.profit_yoy
        rev_yoy = fin.revenue_yoy
        roe = fin.roe
        debt = fin.debt_ratio
        ocf = fin.ocf_per_share
        metrics = (dividend_metrics or {}).get(sec.symbol)
        row = ScreenRow(symbol=sec.symbol, name=sec.name, score=0.0, pe=pe, pb=pb,
                        profit_yoy=profit_yoy, revenue_yoy=rev_yoy, roe=roe,
                        debt_ratio=debt, ocf_per_share=ocf,
                        report_date=fin.report_date, report_basis=fin.report_basis,
                        latest_report_date=fin.latest_report_date,
                        latest_profit_yoy=fin.latest_profit_yoy)
        if metrics is not None and metrics.fetch_ok:
            row.dividend_yield_pct = metrics.dividend_yield_pct
            row.dps_ttm = metrics.dps_ttm
            row.dividend_years_3y = metrics.years_paid_3y
            row.payout_ratio_pct = metrics.payout_ratio_pct
        if fin.veto:
            row.veto = True
            row.veto_reason = fin.veto_reason

        if kind == "dividend":
            row.score, row.components = score_dividend_components(
                pb=pb,
                profit_yoy=profit_yoy,
                rev_yoy=rev_yoy,
                ocf=ocf,
                metrics=metrics,
                dividend_data_used=dividend_data_used,
            )
        elif kind == "value":
            row.score, row.components = score_value_components(
                pe=pe, roe=roe, profit_yoy=profit_yoy, rev_yoy=rev_yoy, ocf=ocf
            )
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


async def load_dividend_metrics(
    symbols: list[str], as_of: date | None = None
) -> tuple[dict[str, DividendMetrics], int, int]:
    """拉取分红记录与现价。返回 (metrics, fetch_ok_count, attempted)。"""
    as_of = as_of or date.today()
    attempted = len(symbols)
    if not symbols:
        return {}, 0, 0
    try:
        prices = await fetch_last_prices(symbols)
    except Exception:  # noqa: BLE001
        log.exception("dividend last prices failed")
        prices = {}

    sem = asyncio.Semaphore(4)

    async def one(sym: str) -> tuple[str, DividendMetrics]:
        async with sem:
            try:
                ok, rows = await fetch_dividend_history(sym)
            except Exception:  # noqa: BLE001
                ok, rows = False, []
            price = prices.get(sym)
            if ok and price is None:
                metrics = compute_dividend_metrics(
                    rows, None, as_of, fetch_ok=False, reason="现价获取失败，无法计算股息率"
                )
            else:
                metrics = compute_dividend_metrics(
                    rows, price, as_of, fetch_ok=ok, reason="" if ok else "分红记录获取失败"
                )
            return sym, metrics

    pairs = await asyncio.gather(*(one(sym) for sym in symbols))
    metrics_by_sym = dict(pairs)
    ok_count = sum(1 for item in metrics_by_sym.values() if item.fetch_ok)
    return metrics_by_sym, ok_count, attempted


def select_dividend_candidates(
    picks: list[Security], metrics_by_sym: dict[str, DividendMetrics]
) -> tuple[list[Security], dict[str, int]]:
    passed: list[tuple[Security, float]] = []
    stats = {"passed": 0, "rejected": 0, "fetch_failed": 0}
    for sec in picks:
        metrics = metrics_by_sym.get(sec.symbol)
        if metrics is None or not metrics.fetch_ok:
            stats["fetch_failed"] += 1
            continue
        reason = dividend_screen_reject_reason(metrics)
        if reason:
            stats["rejected"] += 1
            continue
        stats["passed"] += 1
        passed.append((sec, metrics.dividend_yield_pct or 0.0))
    passed.sort(key=lambda item: item[1], reverse=True)
    return [sec for sec, _yield in passed], stats


async def _load_pool_rows(session: AsyncSession, pool_key: str) -> list[Security]:
    stmt = select(Security).where(*SCREEN_CRITERIA[pool_key]["where"])
    rows = list((await session.execute(stmt)).scalars().all())
    return list(filter_screening_universe(rows))


async def screen_dividend(
    session: AsyncSession, enrich_n: int = FINANCIAL_ENRICH_N
) -> tuple[str, list[ScreenRow], str]:
    eligible = await _load_pool_rows(session, "dividend")
    picks = select_dividend_fetch_universe(eligible, DIVIDEND_PRESCREEN_N)
    base_note = SCREEN_CRITERIA["dividend"]["note"]
    if not picks:
        return await _enrich_and_score("dividend", [], base_note)

    metrics_by_sym, ok_count, attempted = await load_dividend_metrics([p.symbol for p in picks])
    success_ratio = (ok_count / attempted) if attempted else 0.0
    if success_ratio < DIVIDEND_SOURCE_MIN_SUCCESS:
        fallback = select_fallback_enrichment_candidates(picks, enrich_n)
        note = (
            f"{base_note} 本次分红数据源可用率 {ok_count}/{attempted}，"
            "低于一半，已降级为仅按估值与财务代理评分，结果未使用股息率和分红连续性。"
        )
        return await _enrich_and_score(
            "dividend", fallback, note, metrics_by_sym, dividend_data_used=False
        )

    qualified, stats = select_dividend_candidates(picks, metrics_by_sym)
    selected = qualified[:enrich_n]
    note = (
        f"{base_note} 估值合格 {len(eligible)} 只，补分红 {len(picks)} 只，"
        f"分红数据成功 {ok_count} 只，通过股息/连续性条件 {stats['passed']} 只，"
        f"财务评分 {len(selected)} 只"
    )
    if stats["fetch_failed"]:
        note += f"，{stats['fetch_failed']} 只分红或现价获取失败未纳入"
    note += "。"
    return await _enrich_and_score(
        "dividend", selected, note, metrics_by_sym, dividend_data_used=True
    )


async def screen_value(
    session: AsyncSession, enrich_n: int = FINANCIAL_ENRICH_N
) -> tuple[str, list[ScreenRow], str]:
    eligible = await _load_pool_rows(session, "value")
    picks = select_value_enrichment_candidates(eligible, enrich_n)
    note = (
        f"{SCREEN_CRITERIA['value']['note']} 估值合格 {len(eligible)} 只，"
        f"进入财务评分 {len(picks)} 只。"
    )
    return await _enrich_and_score("value", picks, note)


async def screen_cyclical(
    session: AsyncSession, enrich_n: int = FINANCIAL_ENRICH_N
) -> tuple[str, list[ScreenRow], str]:
    note = (
        "预设周期代表池（行业分类数据源未接入，暂无法全市场自动扩池）。"
        "财务评分以最近年报为主，最新一期仅作恶化否决。排除 ST/*ST/退市与北交所。"
    )
    from app.services.portfolio_service import normalize_symbol

    syms = [normalize_symbol(s) for s in PRESET_CYCLICAL]
    picks = filter_screening_universe(
        (await session.execute(select(Security).where(Security.symbol.in_([s for s in syms if s]))))
        .scalars()
        .all()
    )
    return await _enrich_and_score("cyclical", picks[:enrich_n], note)


async def run_screening(
    pool_key: str, limit: int = FINANCIAL_ENRICH_N
) -> tuple[str, list[ScreenRow], str]:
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
