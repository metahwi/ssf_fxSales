"""추출 결과를 지표로 묶고, 사람이 원문과 대조할 체크리스트 엑셀을 만든다.

묶는 규칙
- 같은 범위·통화·충격률·세금기준·영향대상 안에서만 합친다. 통화 간 합산, 시나리오 상계는 하지 않는다.
- 표가 계정 항목별(item)이면 같은 표의 항목을 더해 통화 합계를 만들고 '항목합산(파생값)'으로 표시한다.
- 어떤 항목이 한 방향 값만 가지면(증가분/감소분을 따로 적은 표) 순영향을 추정하지 않고 계산을 보류한다.
- 단위·범위·버전이 맞지 않으면 비율을 계산하지 않는다. 결측은 0으로 채우지 않는다.
"""
from __future__ import annotations

import json
from collections import defaultdict

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import metrics, paths, validate

UNIT_WON = {"원": 1, "천원": 1e3, "백만원": 1e6, "억원": 1e8}


def _num(text: str | None) -> float | None:
    return float(text) if text not in (None, "") else None


def summarize(status_row: dict) -> tuple[list[dict], list[dict], dict | None]:
    """(통화·시나리오 묶음 요약 행, 대조용 원자료 행, 추출 JSON)"""
    stem = (status_row.get("packet_file") or "")[:-3]
    f = validate.latest_extract(stem) if stem else None
    base = {
        "회사명": status_row["corp_name"], "종목코드": status_row["stock_code"], "시장": status_row["market"],
        "업종": status_row["industry"], "접수번호": status_row.get("rcept_no", ""),
        "원문링크": status_row.get("viewer_url", ""), "재무범위": status_row.get("fin_scope", ""),
        "버전일치": status_row.get("versions_match", ""),
    }
    if f is None:
        return [{**base, "상태": status_row.get("packet_status") or "추출없음_검토대기"}], [], None
    ex = json.loads(f.read_text(encoding="utf-8"))
    pretax, op = _num(status_row.get("pretax_income")), _num(status_row.get("operating_income"))
    rev = _num(status_row.get("revenue"))
    hedges = "; ".join(sorted({h["instrument"] for h in ex["hedging"]})) or "미확인"

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for s in ex["sensitivities"]:
        groups[(s["fs_scope"], s["currency"], s["shock_pct"], s["tax_basis"], s["impact_target"], s["rate_base_currency"], s["unit"])].append(s)
    summary: list[dict] = []
    for (scope, ccy, shock, tax, target, rate_base, unit), rows in sorted(groups.items(), key=lambda kv: str(kv[0])):
        by_item: dict[str | None, dict[str, float]] = defaultdict(dict)
        for s in rows:
            by_item[s["item"]][s["direction"]] = s["impact"]
        mult = UNIT_WON.get(unit.replace(" ", ""))
        notes: list[str] = []
        up = down = None
        if shock is None:
            calc = "계산보류_충격률미확인"
            notes.append("원문에 변동률이 없음")
        elif any(len(d) == 1 for d in by_item.values()) and len(by_item) > 1:
            calc = "계산보류_행구조확인"
            notes.append("항목별로 한 방향 값만 있음(증가분·감소분 분리 표). 순영향 추정 안 함")
        elif mult is None:
            calc = "계산보류_단위확인"
            notes.append(f"단위 해석 불가: {unit}")
        else:
            up = sum(d["상승"] for d in by_item.values() if "상승" in d) * mult if any("상승" in d for d in by_item.values()) else None
            down = sum(d["하락"] for d in by_item.values() if "하락" in d) * mult if any("하락" in d for d in by_item.values()) else None
            calc = "항목합산(파생값)" if len(by_item) > 1 else "공시값"
            if up is None or down is None:
                notes.append("한 방향 시나리오만 공시")
        adverse = metrics.adverse_impact(up, down)
        scope_ok = scope == status_row.get("fin_scope")
        label, reasons = metrics.comparison_group(
            currency=ccy, shock_pct=shock, tax_basis=tax, impact_target=target, fs_scope=scope,
            versions_match=status_row.get("versions_match") == "Y", rate_base_currency=rate_base,
        )
        if calc.startswith("계산보류"):
            label = "검토대기"
        if not scope_ok:
            notes.append("주석 범위와 재무 API 범위가 다름: 비율 계산 안 함")
        # 비율은 당기손익 영향이고 범위가 맞을 때만. 세후 민감도는 세전이익으로 나누지 않는다.
        ratio_ok = scope_ok and target == "당기손익" and not calc.startswith("계산보류")
        if not ratio_ok:
            adverse_for_ratio = None
        else:
            adverse_for_ratio = adverse
        ratio = metrics.impact_ratio_pct(adverse_for_ratio, pretax) if tax == "세전" else None
        ratio_unknown_tax = metrics.impact_ratio_pct(adverse_for_ratio, pretax) if tax == "미확인" else None
        op_ratio = metrics.impact_ratio_pct(adverse_for_ratio, op) if tax != "세후" else None
        if tax == "세후":
            notes.append("세후 민감도: 세전이익 대비 비율 계산 안 함")
        if up is None or down is None:
            if adverse is None and not calc.startswith("계산보류"):
                notes.append("공시된 방향은 이익. 반대 방향 손실 규모는 미공시")
        thin = metrics.thin_profit_flags(pretax, rev, adverse_for_ratio)
        thin_any = any(v is True for v in (thin["margin_below_1pct"], thin["ratio_over_100pct"]))
        if label == "기본비교군" and metrics.profit_state(pretax) == "흑자" and not thin_any:
            comparable = "Y"
        else:
            comparable = "N"
        summary.append({
            **base, "상태": ex["note_status"], "통화": "전통화합산" if ccy == "ALL" else ccy, "충격률(%)": shock,
            "세금기준": tax, "영향대상": target, "주석범위": scope, "상승시영향(원)": up, "하락시영향(원)": down,
            "불리한영향금액(원)": adverse, "불리한방향": {"up": "환율상승", "down": "환율하락", "none": "손실시나리오없음"}.get(metrics.adverse_direction(up, down) or "", ""),
            "산출방식": calc, "세전이익(원)": pretax, "이익상태": metrics.profit_state(pretax),
            "세전이익대비(%)": ratio, "세전이익대비_세금기준미확인(%)": ratio_unknown_tax, "비교가능": comparable, "영업이익(원)": op, "영업이익대비_규모비교(%)": op_ratio,
            "근소이익_이익률1%미만": thin["margin_below_1pct"], "근소이익_비율100%초과": thin["ratio_over_100pct"],
            "비교군": label, "비교군제외사유": "; ".join(reasons), "공시된관리방식": hedges,
            "파생포함여부": "/".join(sorted({s["derivatives_included"] for s in rows})),
            "비고": "; ".join(notes), "추출메모": ex.get("extractor_notes") or "",
        })
    if not summary:
        summary.append({**base, "상태": ex["note_status"], "공시된관리방식": hedges, "세전이익(원)": pretax,
                        "이익상태": metrics.profit_state(pretax), "비교군": "민감도없음", "추출메모": ex.get("extractor_notes") or ""})

    detail: list[dict] = []
    for kind, items in (("민감도", ex["sensitivities"]), ("노출", ex["exposures"]), ("관리방식", ex["hedging"])):
        for it in items:
            ev = it.get("evidence") or {}
            detail.append({
                "회사명": base["회사명"], "구분": kind, "범위": it.get("fs_scope"), "통화": it.get("currency", ""),
                "항목": it.get("item") or it.get("instrument") or "", "방향": it.get("direction", ""),
                "충격률(%)": it.get("shock_pct"), "값(원문숫자)": it.get("impact", it.get("amount")), "단위": it.get("unit", ""),
                "세금기준": it.get("tax_basis", ""), "영향대상": it.get("impact_target", ""),
                "금액종류": it.get("amount_kind", ""), "설명": it.get("coverage") or it.get("description") or "",
                "가정": it.get("assumptions") or "", "절": ev.get("section_title", ""), "블록": ev.get("table_id") or "",
                "원문인용": ev.get("quote", ""), "원문링크": base["원문링크"], "패킷파일": status_row.get("packet_file", ""),
                "대조결과(일치/불일치)": "", "대조메모": "",
            })
    return summary, detail, ex


def _sheet(wb: Workbook, title: str, rows: list[dict], wide: tuple[str, ...] = ()) -> None:
    ws = wb.create_sheet(title)
    if not rows:
        return
    fields: list[str] = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    ws.append(fields)
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="DDDDDD")
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for r in rows:
        ws.append([r.get(k) for k in fields])
    for i, k in enumerate(fields, 1):
        letter = get_column_letter(i)
        ws.column_dimensions[letter].width = 60 if k in wide else (14 if "(" in k else 16)
        for cell in ws[letter][1:]:
            if k.endswith("(원)") or k == "값(원문숫자)":
                cell.number_format = "#,##0;[Red]-#,##0"
            elif k.endswith("(%)"):
                cell.number_format = "0.0"
            if k in wide:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            if k == "원문링크" and cell.value:
                cell.hyperlink = cell.value
                cell.font = Font(color="0563C1", underline="single")
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions


def build_checklist(status_rows: list[dict], out_path) -> list[dict]:
    summary: list[dict] = []
    detail: list[dict] = []
    for r in status_rows:
        s, d, _ = summarize(r)
        summary += s
        detail += d
    wb = Workbook()
    wb.remove(wb.active)
    _sheet(wb, "요약(통화·시나리오별)", summary, wide=("비고", "추출메모", "비교군제외사유"))
    _sheet(wb, "원문대조(행별)", detail, wide=("원문인용", "설명"))
    notes = [
        {"항목": "기준", "내용": "FY2025 사업보고서, 2025-12-31 기준 공시 수치. 현재의 실제 노출이 아니다."},
        {"항목": "불리한영향금액", "내용": "MAX(0, -상승 시 영향, -하락 시 영향). 통화별·시나리오별로 따로 계산하며 통화 간 합산·시나리오 상계는 하지 않는다."},
        {"항목": "세전이익대비(%)", "내용": "불리한 영향금액 ÷ 같은 기간·같은 범위의 세전이익. 세전이익이 양수일 때만 계산. 공시상 시나리오 금액을 이익 규모와 비교한 선별지표이며 손실 예측이나 확률이 아니다."},
        {"항목": "영업이익대비_규모비교(%)", "내용": "규모 비교용 보조지표. 영업이익 자체의 환율 민감도가 아니다."},
        {"항목": "비교군", "내용": "기본비교군 = USD, 10%, 세전, 당기손익, 연결, 접수번호 버전 일치. 그 밖은 '별도구분'으로 두고 환산하지 않는다. 계산을 보류한 건은 '검토대기'."},
        {"항목": "산출방식", "내용": "공시값 = 원문이 통화 합계를 직접 제시. 항목합산(파생값) = 같은 표의 계정 항목별 값을 더한 것."},
        {"항목": "대조 방법", "내용": "'원문대조(행별)' 시트의 원문인용을 DART 뷰어에서 찾아 통화·단위·부호·충격률·세전/세후·연결/별도·표의 대상을 확인하고 대조결과 열에 기록한다."},
    ]
    _sheet(wb, "지표설명", notes, wide=("내용",))
    paths.ensure(out_path.parent)
    wb.save(out_path)
    return summary
