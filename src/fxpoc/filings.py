"""FY 사업보고서 식별(정정 사슬 포함), 재무 API 수집, 원문 ZIP 수집."""
from __future__ import annotations

import random
import zipfile
from pathlib import Path

from . import paths, revenue, sampling
from .dart_client import DartClient

VIEWER = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={}"

# 표준계정 ID -> 내부 키. 여기 없는 계정은 계정명 규칙으로 후보를 잡고 '매핑확인필요'로 둔다.
STANDARD_IDS = {
    "revenue": ("ifrs-full_Revenue", "ifrs_Revenue"),
    "operating_income": ("dart_OperatingIncomeLoss",),
    "pretax_income": ("ifrs-full_ProfitLossBeforeTax", "ifrs_ProfitLossBeforeTax"),
}
NAME_RULES = {
    "revenue": ("매출액", "영업수익", "매출", "수익(매출액)"),
    "operating_income": ("영업이익", "영업이익(손실)", "영업손익", "영업손실"),
    "pretax_income": (
        "법인세비용차감전순이익", "법인세비용차감전순이익(손실)", "법인세차감전순이익",
        "법인세비용차감전계속사업이익", "법인세비용차감전순손익", "법인세비용차감전계속사업이익(손실)",
    ),
}


def pick_pilot(selected: list[dict], n: int, seed: int) -> list[dict]:
    """100개 중 검증 표본 n개. 업종그룹x시장 비례, 층마다 대형 1개를 우선 포함한다."""
    strata: dict[str, list[dict]] = {}
    for r in selected:
        strata.setdefault(f"{r['industry_group']}|{r['market']}", []).append(r)
    alloc = sampling.largest_remainder(n, {k: float(len(v)) for k, v in strata.items()})
    pilot: list[dict] = []
    for key in sorted(strata):
        rows = sorted(strata[key], key=lambda r: r["stock_code"])
        rng = random.Random(f"{seed}|pilot|{key}")
        rng.shuffle(rows)
        k = alloc[key]
        larges = [r for r in rows if r["size_band"] == "large"]
        chosen = larges[:1] if (k >= 2 and larges) else []
        chosen += [r for r in rows if r not in chosen][: k - len(chosen)]
        pilot.extend(chosen)
    return pilot


def find_annual_report(client: DartClient, corp_code: str, year: int, as_of: str) -> dict:
    """해당 사업연도 사업보고서와 정정본을 모두 찾아 기준일 현재 최종본을 고른다.

    [기재정정]은 본문 전체를 다시 제출하지만 [첨부정정]·[첨부추가]는 첨부(감사보고서 등)만
    들어 있다. 그래서 본문 최종본(rcept_no)은 첨부정정을 뺀 것 중 가장 최근 건으로 잡고,
    사슬 전체(chain_rcept_nos)를 함께 돌려줘 첨부는 가장 최근에 제출된 것을 쓰게 한다.
    """
    body = client.get_json(
        "list",
        {
            "corp_code": corp_code, "bgn_de": f"{year + 1}0101", "end_de": as_of.replace("-", ""),
            "pblntf_detail_ty": "A001", "last_reprt_at": "N", "page_count": "100",
        },
    )
    tag = f"({year}.12)"
    chain = sorted(
        (i for i in body.get("list", []) if "사업보고서" in i.get("report_nm", "") and tag in i.get("report_nm", "")),
        key=lambda i: i["rcept_no"],
    )
    if not chain:
        return {"filing_status": "자료없음", "rcept_no": "", "filing_chain": ""}
    body_chain = [i for i in chain if "첨부" not in i["report_nm"]] or chain
    final = body_chain[-1]
    return {
        "filing_status": "확인",
        "rcept_no": final["rcept_no"],
        "chain_rcept_nos": ";".join(i["rcept_no"] for i in chain),
        "attachment_amended": "Y" if chain[-1]["rcept_no"] != final["rcept_no"] else "N",
        "report_nm": final["report_nm"].strip(),
        "rcept_dt": final["rcept_dt"],
        "has_amendment": "Y" if len(chain) > 1 else "N",
        "filing_chain": " > ".join(f"{i['rcept_no']}:{i['report_nm'].strip()}" for i in chain),
        "viewer_url": VIEWER.format(final["rcept_no"]),
        "period_end": f"{year}-12-31",
        "pnl_period": f"{year}-01-01~{year}-12-31",
    }


def fetch_financials(client: DartClient, corp_code: str, year: int) -> dict:
    """연결(CFS) 우선, 없으면 별도(OFS). 매출·영업이익·세전이익을 표준계정 ID로 찾고,
    없으면 계정명 규칙으로 후보를 잡아 mapping 을 '매핑확인필요'로 둔다. 값은 원 단위."""
    for scope, label in (("CFS", "연결"), ("OFS", "별도")):
        body = client.get_json(
            "fnlttSinglAcntAll",
            {"corp_code": corp_code, "bsns_year": str(year), "reprt_code": "11011", "fs_div": scope},
        )
        items = [i for i in body.get("list", []) if i.get("sj_div") in ("IS", "CIS")]
        if not items:
            continue
        out: dict = {"fin_scope": label, "fin_rcept_no": items[0].get("rcept_no", ""), "fin_status": "확인"}
        for key in STANDARD_IDS:
            hit, mapping = None, ""
            for item in items:
                if item.get("account_id") in STANDARD_IDS[key] and revenue.parse_amount(item.get("thstrm_amount")) is not None:
                    hit, mapping = item, "표준계정ID"
                    break
            if hit is None:
                for item in items:
                    name = (item.get("account_nm") or "").replace(" ", "")
                    if name in NAME_RULES[key] and revenue.parse_amount(item.get("thstrm_amount")) is not None:
                        hit, mapping = item, "매핑확인필요"
                        break
            out[key] = revenue.parse_amount(hit.get("thstrm_amount")) if hit else None
            out[f"{key}_account"] = f"{hit.get('account_id')}|{(hit.get('account_nm') or '').strip()}" if hit else ""
            out[f"{key}_mapping"] = mapping if hit else "미확인"
        return out
    return {"fin_scope": "", "fin_rcept_no": "", "fin_status": "자료없음"}


DOC_KINDS = {"사업보고서": "main", "연결감사보고서": "cons_audit", "감사보고서": "audit"}


def collect_docs(client: DartClient, chain_rcept_nos: list[str], main_rcept_no: str) -> dict[str, Path]:
    """사슬의 모든 접수 건을 받아 종류별로 쓸 파일을 고른다.
    본문은 main_rcept_no 것, 첨부는 가장 최근 접수 건에 들어 있는 것."""
    from .packets import doc_name, parse_xml

    docs: dict[str, Path] = {}
    for rcept_no in sorted(chain_rcept_nos, reverse=True):
        folder = fetch_document(client, rcept_no)
        if folder is None:
            continue
        for f in sorted(folder.glob("*.xml")):
            kind = DOC_KINDS.get(doc_name(parse_xml(f)))
            if kind is None or kind in docs:
                continue
            if kind == "main" and rcept_no != main_rcept_no:
                continue
            docs[kind] = f
    return docs


def fetch_document(client: DartClient, rcept_no: str) -> Path | None:
    """원문 ZIP 을 data/raw/dart/doc/{rcept_no}/ 에 풀어 두고 폴더를 돌려준다."""
    dest = paths.RAW / "dart" / "doc" / rcept_no
    if dest.exists() and any(dest.iterdir()):
        return dest
    zpath = client.get_zip("document", {"rcept_no": rcept_no})
    if zpath is None:
        return None
    paths.ensure(dest)
    with zipfile.ZipFile(zpath) as zf:
        for info in zf.infolist():
            # 압축 내부 경로를 믿지 않고 파일명만 쓴다
            name = Path(info.filename).name
            if name:
                (dest / name).write_bytes(zf.read(info))
    return dest
