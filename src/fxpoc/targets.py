"""분석 대상 목록 = 층화 추출분(selected_100.csv, 추가 추출분 포함) + 직접 지정분(config/extra_companies.csv).

직접 지정분도 공개 기준으로 정한 기업만 넣는다. 내부 고객명단을 옮겨 적지 않는다.
"""
from __future__ import annotations

import csv

from . import paths

SELECTED_CSV = paths.TABLES / "selected_100.csv"
EXTRA_CSV = paths.CONFIG / "extra_companies.csv"
UNIVERSE_CSV = paths.TABLES / "universe.csv"


def load() -> list[dict]:
    rows = paths.read_csv(SELECTED_CSV)
    for r in rows:
        r.setdefault("selection_round", "0")
        r["selection_basis"] = "층화 무작위추출" if r.get("selection_round") in ("", "0") else f"층화 무작위추출(추가 {r['selection_round']}차)"
    if not EXTRA_CSV.exists():
        return rows
    have = {r["stock_code"] for r in rows}
    universe = {u["stock_code"]: u for u in paths.read_csv(UNIVERSE_CSV)}
    with EXTRA_CSV.open("r", newline="", encoding="utf-8-sig") as f:
        for line in csv.DictReader(f):
            code = (line.get("종목코드") or "").strip().zfill(6)
            if not code.strip("0") or code in have:
                continue
            u = universe.get(code)
            if u is None or not u.get("corp_code"):
                raise ValueError(f"extra_companies.csv 의 종목코드 {code} 를 모집단(universe.csv)에서 찾지 못했습니다.")
            row = dict(u)
            row.update({
                "size_band": "", "stratum": "직접지정", "selection_round": "직접지정",
                "selection_basis": "직접 지정" + (f"({line['메모'].strip()})" if (line.get("메모") or "").strip() else ""),
                "eligibility_note": u.get("exclusion_reasons", ""),
            })
            rows.append(row)
            have.add(code)
    return rows
