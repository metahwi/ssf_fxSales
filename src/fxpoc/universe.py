"""KRX KIND 상장법인목록으로 모집단을 만들고 포함·제외 사유를 기록한다.

KIND 다운로드 파일은 확장자와 달리 EUC-KR HTML 표다. 원본을 그대로 보존한다.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import httpx
from lxml import html

from . import paths

KIND_URL = "https://kind.krx.co.kr/corpgeneral/corpList.do"
REQUIRED_COLUMNS = ["회사명", "시장구분", "종목코드", "업종", "주요제품", "상장일", "결산월", "지역"]


def download_kind(as_of: str | None = None) -> Path:
    as_of = as_of or dt.date.today().isoformat()
    dest = paths.ensure(paths.RAW / "kind") / f"kind_corplist_{as_of}.html"
    if dest.exists():
        return dest
    resp = httpx.get(
        KIND_URL,
        params={"method": "download", "searchType": "13"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=60.0,
    )
    resp.raise_for_status()
    dest.write_bytes(resp.content)
    return dest


def parse_kind(path: Path) -> list[dict]:
    text = path.read_bytes().decode("euc-kr", errors="replace")
    doc = html.fromstring(text)
    trs = doc.xpath("//table//tr")
    if not trs:
        raise ValueError("KIND 파일에서 표를 찾지 못했습니다.")
    header = [c.text_content().strip() for c in trs[0].xpath("./th|./td")]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        raise ValueError(f"KIND 열 구성이 예상과 다릅니다. 없는 열: {missing}, 실제 열: {header}")
    rows = []
    for tr in trs[1:]:
        cells = [c.text_content().strip() for c in tr.xpath("./td")]
        if len(cells) != len(header):
            continue
        row = dict(zip(header, cells))
        # 종목코드는 영숫자가 섞일 수 있으므로 문자열로 유지한다
        row["종목코드"] = row["종목코드"].strip().zfill(6)
        rows.append(row)
    return rows


def _has(text: str, needles: list[str]) -> bool:
    return any(n in text for n in needles)


def classify(row: dict, cfg: dict) -> dict:
    """한 기업의 시장·업종그룹·제외 사유를 판정한다. 해당하는 사유를 모두 기록한다."""
    name, industry, product = row["회사명"], row["업종"], row["주요제품"]
    region, market_raw = row["지역"], row["시장구분"]
    ex, mk, ind = cfg["exclude"], cfg["market"], cfg["industry"]

    if _has(market_raw, mk["kospi"]):
        market = "KOSPI"
    elif _has(market_raw, mk["kosdaq"]):
        market = "KOSDAQ"
    elif _has(market_raw, mk["konex"]):
        market = "KONEX"
    else:
        market = "UNKNOWN"

    reasons: list[str] = []
    if market == "KONEX":
        reasons.append("OUT_KONEX")
    if market == "UNKNOWN":
        reasons.append("OUT_MARKET_UNKNOWN")
    if _has(name, ex["spac_name"]) or _has(product, ex["spac_product"]):
        reasons.append("OUT_SPAC")
    if _has(name, ex["vehicle_name"]) and _has(industry, ex["vehicle_industry"]):
        reasons.append("OUT_INVESTMENT_VEHICLE")
    if region and region not in ex["domestic_regions"]:
        reasons.append("OUT_FOREIGN")
    is_fin = _has(industry, ex["financial_industry"])
    if is_fin and _has(industry, ex["holding_industry"]) and _has(name, ex["holding_name"]):
        reasons.append("OUT_HOLDING")
    elif is_fin:
        reasons.append("OUT_FINANCIAL")
    month = row["결산월"].replace("월", "").strip()
    if month != str(cfg["fiscal_month"]):
        reasons.append("OUT_FISCAL_MONTH")
    listed = row["상장일"].strip()
    if not listed or listed > cfg["listed_on_or_before"]:
        reasons.append("OUT_LISTED_AFTER_CUTOFF")

    if _has(industry, ind["manufacturing"]):
        group = "manufacturing"
    elif _has(industry, ind["trade_logistics"]):
        group = "trade_logistics"
    elif is_fin:
        group = "financial"
    else:
        group = "other_nonfinancial"

    return {
        "stock_code": row["종목코드"],
        "corp_name": name,
        "market": market,
        "industry": industry,
        "main_product": product,
        "listed_date": listed,
        "fiscal_month": month,
        "region": region,
        "region_unknown": "Y" if not region else "",
        "industry_group": group,
        "eligible": "Y" if not reasons else "N",
        "exclusion_reasons": ";".join(reasons),
    }


def build_universe(kind_path: Path, cfg: dict) -> list[dict]:
    return [classify(r, cfg) for r in parse_kind(kind_path)]


def attach_corp_codes(universe: list[dict], corp_codes: list[dict]) -> None:
    """DART corp_code 를 종목코드로 붙인다. 같은 종목코드가 여럿이면 최근 변경 건을 쓴다."""
    by_stock: dict[str, list[dict]] = {}
    for c in corp_codes:
        if c["stock_code"]:
            by_stock.setdefault(c["stock_code"].zfill(6), []).append(c)
    for u in universe:
        matches = sorted(by_stock.get(u["stock_code"], []), key=lambda c: c["modify_date"], reverse=True)
        u["corp_code"] = matches[0]["corp_code"] if matches else ""
        u["dart_corp_name"] = matches[0]["corp_name"] if matches else ""
        u["dart_match_count"] = len(matches)
        if not matches and u["eligible"] == "Y":
            u["eligible"] = "N"
            u["exclusion_reasons"] = "OUT_NO_DART_MATCH"
