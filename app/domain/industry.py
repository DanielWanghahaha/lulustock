"""行业分类归一与周期仓映射。

集中度口径使用东方财富 F10 `EM2016`（如 `化石能源-煤炭-煤炭开采洗选`），
再归到可比较的行业桶。金融拆成银行 / 保险 / 证券，避免银行+保险被合成一个“金融”。
周期仓按评审建议覆盖煤炭、钢铁、有色、化工、石油石化、航运、养殖，并纳入水泥。
"""
from __future__ import annotations

from app.domain.financial_institutions import classify_institution

UNKNOWN_INDUSTRY = "未知"

# 归入周期仓的行业桶（浓度口径）。航运 / 养殖 / 水泥不是独立 L1，需看 EM2016 细类。
CYCLICAL_INDUSTRY_BUCKETS = frozenset(
    {
        "煤炭",
        "钢铁",
        "有色金属",
        "基础化工",
        "石油石化",
        "航运",
        "养殖",
        "水泥",
    }
)

_EMPTY_MARKERS = frozenset({"", "--", "-", "none", "null", "n/a"})


def split_em2016(raw: str | None) -> tuple[str, str, str]:
    text = (raw or "").strip()
    if text.lower() in _EMPTY_MARKERS:
        return "", "", ""
    parts = [p.strip() for p in text.replace("—", "-").split("-") if p.strip()]
    l1 = parts[0] if parts else ""
    l2 = parts[1] if len(parts) > 1 else ""
    l3 = parts[2] if len(parts) > 2 else ""
    return l1, l2, l3


def canonical_industry(em2016: str | None) -> str | None:
    """把 EM2016 归到组合集中度使用的行业桶；无法识别时返回 None。"""
    l1, l2, l3 = split_em2016(em2016)
    if not l1:
        return None
    if l1 == "金融":
        joined = f"{l2}-{l3}"
        # 「非银行金融」含“银行”二字，必须先排除保险/证券再匹配银行。
        if "保险" in joined:
            return "保险"
        if "证券" in joined or "券商" in joined:
            return "证券"
        if l2 == "银行" or ("非银行" not in joined and "银行" in joined):
            return "银行"
        return l3 or l2 or "非银行金融"
    if l1 == "化石能源":
        if "煤炭" in l2 or "煤炭" in l3:
            return "煤炭"
        if "石油" in l2 or "天然气" in l2 or "石油" in l3:
            return "石油石化"
        return l2 or l1
    if l1 == "钢铁":
        return "钢铁"
    if l1 == "有色金属":
        return "有色金属"
    if l1 in {"基础化工", "化工"}:
        return "基础化工"
    if l1 == "交通运输":
        if l3 == "航运":
            return "航运"
        if l3 == "港口":
            return "港口"
        if l2:
            return l2
        return "交通运输"
    if l1 == "建材" and (l2 == "水泥" or l3 == "水泥"):
        return "水泥"
    if l1 == "农林牧渔" and (l3 == "养殖" or (l2 == "畜牧业" and "养殖" in l3)):
        return "养殖"
    return l1


def industry_from_institution_list(symbol: str) -> str | None:
    """F10 失败时，银行 / 保险 / 券商可用已核对的显式名单兜底。"""
    kind = classify_institution(symbol)
    if kind == "bank":
        return "银行"
    if kind == "insurer":
        return "保险"
    if kind == "broker":
        return "证券"
    return None


def resolve_industry(
    symbol: str,
    *,
    em2016: str | None = None,
    stored_name: str | None = None,
) -> str | None:
    """优先用已缓存的行业桶，其次 EM2016，最后金融机构名单。"""
    stored = (stored_name or "").strip()
    if stored and stored != UNKNOWN_INDUSTRY:
        return stored
    mapped = canonical_industry(em2016)
    if mapped:
        return mapped
    return industry_from_institution_list(symbol)


def is_cyclical(
    *,
    em2016: str | None = None,
    industry_name: str | None = None,
) -> bool:
    """周期仓：煤炭/钢铁/有色/化工/石油石化，以及航运、养殖、水泥。"""
    name = (industry_name or "").strip() or (canonical_industry(em2016) or "")
    if name in CYCLICAL_INDUSTRY_BUCKETS:
        return True
    l1, l2, l3 = split_em2016(em2016)
    if l3 == "航运":
        return True
    if l3 == "养殖" or (l2 == "畜牧业" and "养殖" in (l3 or l2)):
        return True
    if l2 == "水泥" or l3 == "水泥":
        return True
    if l1 in {"钢铁", "有色金属", "基础化工"}:
        return True
    if l1 == "化石能源" and ("煤炭" in f"{l2}{l3}" or "石油" in f"{l2}{l3}" or "天然气" in f"{l2}{l3}"):
        return True
    return False


def cyclical_sleeve(
    *,
    em2016: str | None = None,
    industry_name: str | None = None,
) -> str | None:
    """周期仓内部的展示分组；非周期返回 None。"""
    if not is_cyclical(em2016=em2016, industry_name=industry_name):
        return None
    name = (industry_name or "").strip() or (canonical_industry(em2016) or "")
    if name:
        return name
    l1, l2, l3 = split_em2016(em2016)
    return l3 or l2 or l1 or None
