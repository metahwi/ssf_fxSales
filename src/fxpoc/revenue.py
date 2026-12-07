"""규모 기준(연결 매출)을 DART 다중회사 주요계정 API로 받는다. 호출당 최대 100개사."""
from __future__ import annotations

from .dart_client import DartClient

CHUNK = 100
REVENUE_NAMES = {"매출액"}


def parse_amount(text: str | None) -> int | None:
    """'1,234' -> 1234. 빈 값과 '-' 는 None (0 으로 채우지 않는다)."""
    if text is None:
        return None
    s = text.replace(",", "").strip()
    if s in ("", "-"):
        return None
    try:
        return int(s)
    except ValueError:
        try:
            return int(float(s))
        except ValueError:
            return None


def fetch_revenue(client: DartClient, corp_codes: list[str], year: int) -> dict[str, dict]:
    """corp_code -> {revenue, revenue_scope(CFS/OFS), revenue_rcept_no}. 없으면 항목 자체가 없다."""
    result: dict[str, dict] = {}
    for i in range(0, len(corp_codes), CHUNK):
        chunk = corp_codes[i : i + CHUNK]
        body = client.get_json(
            "fnlttMultiAcnt",
            {"corp_code": ",".join(chunk), "bsns_year": str(year), "reprt_code": "11011"},
        )
        found: dict[str, dict[str, dict]] = {}
        for item in body.get("list", []):
            if item.get("sj_div") != "IS" or item.get("account_nm") not in REVENUE_NAMES:
                continue
            amount = parse_amount(item.get("thstrm_amount"))
            if amount is None:
                continue
            found.setdefault(item["corp_code"], {})[item.get("fs_div", "")] = {
                "revenue": amount,
                "revenue_scope": item.get("fs_div", ""),
                "revenue_rcept_no": item.get("rcept_no", ""),
            }
        for corp, by_scope in found.items():
            # 연결 우선, 없으면 별도(범위를 함께 기록)
            result[corp] = by_scope.get("CFS") or by_scope.get("OFS") or next(iter(by_scope.values()))
            result[corp]["revenue_source"] = "주요계정API"
    return result


REVENUE_ACCOUNT_IDS = ("ifrs-full_Revenue", "ifrs_Revenue")
REVENUE_FALLBACK_NAMES = ("매출액", "영업수익", "매출", "수익(매출액)", "매출 및 지분법손익")


def fetch_revenue_fallback(client: DartClient, corp_code: str, year: int) -> dict | None:
    """주요계정 API에 매출액이 없는 기업: 전체 재무제표 API에서 매출 계정을 찾는다.

    표준계정 ID가 있으면 그것을, 없으면 계정명 목록으로 찾고 출처를 기록한다.
    """
    for scope in ("CFS", "OFS"):
        body = client.get_json(
            "fnlttSinglAcntAll",
            {"corp_code": corp_code, "bsns_year": str(year), "reprt_code": "11011", "fs_div": scope},
        )
        items = [i for i in body.get("list", []) if i.get("sj_div") in ("IS", "CIS")]
        for source, match in (
            ("전체재무API:표준계정ID", lambda i: i.get("account_id") in REVENUE_ACCOUNT_IDS),
            ("전체재무API:계정명", lambda i: (i.get("account_nm") or "").strip() in REVENUE_FALLBACK_NAMES),
        ):
            for item in items:
                amount = parse_amount(item.get("thstrm_amount"))
                if match(item) and amount is not None:
                    return {
                        "revenue": amount,
                        "revenue_scope": scope,
                        "revenue_rcept_no": item.get("rcept_no", ""),
                        "revenue_source": f"{source}({(item.get('account_nm') or '').strip()})",
                    }
    return None
