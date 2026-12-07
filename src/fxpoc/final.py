"""최종 엑셀. 서식은 필터·틀 고정·숫자 표시만 쓴다(색·꾸밈 없음).

접촉 근거·현장 질문·주의사항은 검증기를 통과한 필드에서 정해진 문형으로 만든다.
LLM이 문장을 쓰지 않으므로 공시에 없는 사실이 들어가지 않는다.
"""
from __future__ import annotations

import collections

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from . import paths, review, targets

AS_OF_NOTE = "2025-12-31 기준 공시 수치이며 현재의 실제 노출이 아님"
HUMAN_CHECK = "사람 대조 전(자동 검증만 통과)"


def _won(v: float | None) -> str:
    if v is None:
        return ""
    return f"{v / 1e8:,.1f}억원" if abs(v) >= 1e7 else f"{v:,.0f}원"


def rank_table(row: dict) -> str:
    """비교조건 구분. 조건이 같은 기업끼리만 비교할 수 있다. 순위는 매기지 않는다."""
    if row.get("통화") != "USD" or row.get("영향대상") != "당기손익" or row.get("주석범위") != "연결":
        return ""
    if str(row.get("산출방식", "")).startswith("계산보류") or row.get("불리한영향금액(원)") is None or row.get("버전일치") != "Y":
        return ""
    shock, tax = row.get("충격률(%)"), row.get("세금기준")
    if tax == "세전" and shock == 10.0:
        return "A. USD 10% 세전(기본)"
    if tax == "세전" and shock == 5.0:
        return "B. USD 5% 세전"
    if tax == "미확인" and shock in (10.0, 5.0):
        return f"C. USD {shock:g}% 세금기준 미기재(참고)"
    return ""


def _eok(v: float) -> str:
    jo, eok = divmod(round(v / 1e8), 10000)
    return (f"{jo}조 " if jo else "") + (f"{eok:,}억" if eok or not jo else "").strip()


def size_thresholds(universe: list[dict]) -> tuple[float, float]:
    """적격 모집단 매출 기준의 (중간 대역 하한, 대형 하한). 선정 때와 같은 백분위 정의를 쓴다."""
    revs = sorted(float(u["revenue"]) for u in universe if u["eligible"] == "Y" and u.get("revenue"))
    n = len(revs)
    mid = next(v for i, v in enumerate(revs) if (i + 0.5) / n >= 0.20)
    large = next(v for i, v in enumerate(revs) if (i + 0.5) / n >= 0.90)
    return mid, large


def size_label(revenue: float | None, mid: float, large: float) -> str:
    """규모를 매출 금액으로 적는다. 제3자가 기준을 바로 알 수 있게 한다."""
    if revenue is None:
        return "매출 자료 없음"
    if revenue >= large:
        return f"대형(매출 {_eok(large)} 이상)"
    if revenue >= mid:
        return f"중간(매출 {_eok(mid)} 이상 ~ {_eok(large)} 미만)"
    return f"소형(매출 {_eok(mid)} 미만)"


def primary_row(rows: list[dict]) -> dict:
    """기업 대표 행: 당기손익 영향 중 USD 우선, 다음 전통화합산, 다음 불리한 영향금액이 큰 통화."""
    pl = [r for r in rows if r.get("영향대상") == "당기손익"] or rows
    for ccy in ("USD", "전통화합산"):
        cand = [r for r in pl if r.get("통화") == ccy]
        if cand:
            return max(cand, key=lambda r: (r.get("주석범위") == "연결", r.get("불리한영향금액(원)") or -1))
    return max(pl, key=lambda r: r.get("불리한영향금액(원)") or -1)


def narrative(p: dict, all_rows: list[dict]) -> tuple[str, str, str]:
    """(검토·접촉 근거 한 줄, 현장 확인 질문, 주의사항)"""
    status, ccy, adverse = p.get("상태"), p.get("통화"), p.get("불리한영향금액(원)")
    ratio = p.get("세전이익대비(%)")
    ratio_u = p.get("세전이익대비_세금기준미확인(%)")
    direction, hedge = p.get("불리한방향") or "", p.get("공시된관리방식") or "미확인"
    shock = p.get("충격률(%)")
    shock_txt = f"{shock:g}%" if shock is not None else "(변동률 미기재)"
    if status in (None, "") or status.startswith(("탐색", "추출없음")):
        reason = "환위험 관련 공시 구간을 자동으로 찾지 못함. 노출이 없다는 뜻이 아니며 원문 확인 필요."
    elif status == "관련주석없음_검토필요":
        reason = "공시에서 환위험 관련 수치를 확인하지 못함. 노출이 없다는 뜻이 아니며 사업상 외화거래 여부 확인 필요."
    elif status == "공시상중요하지않음":
        reason = "공시에 환위험이 중요하지 않다는 취지의 기재가 있음. 실제 외화거래 유무는 확인 필요."
    elif status == "노출만공시":
        reason = "외화자산·부채는 공시되나 환율 민감도 수치는 없음. 노출 규모는 '추출 원자료' 참조."
    elif str(p.get("산출방식", "")).startswith("계산보류"):
        reason = f"환율 민감도 공시는 있으나 영향금액을 계산하지 않음({p.get('비고') or p.get('산출방식')}). 원문 표 확인 필요."
    elif adverse is None:
        reason = f"공시상 {ccy} 환율 {shock_txt} 시나리오가 한 방향(이익)만 제시되어 불리한 영향금액을 알 수 없음. 원문 확인 필요."
    elif adverse == 0:
        reason = f"공시상 {ccy} 환율 {shock_txt} 변동 시 손실 시나리오가 없는 것으로 기재됨. 원문 확인 필요."
    else:
        head = f"공시상 {ccy} 환율 {shock_txt} {direction.replace('환율', '')} 시 손익영향이 {_won(adverse)}"
        if ratio is not None:
            reason = f"{head}(세전이익의 {ratio:.1f}%)으로 나타나, 현재 외화 결제 일정과 관리방식을 확인할 가치가 있음."
        elif ratio_u is not None:
            reason = f"{head}(세전이익의 {ratio_u:.1f}%, 민감도의 세전·세후 기준 미기재)으로 나타나, 현재 외화 결제 일정과 관리방식을 확인할 가치가 있음."
        elif p.get("이익상태") in ("적자", "0"):
            reason = f"{head}으로 나타남. 세전이익이 {p.get('이익상태')}({_won(p.get('세전이익(원)'))})여서 이익 대비 비율은 계산하지 않음."
        else:
            reason = f"{head}으로 나타남. 이익 대비 비율은 계산 조건이 맞지 않아 산출하지 않음({p.get('비교군제외사유') or p.get('비고') or '조건 불일치'})."

    q = ["현재 주요 결제통화와 월별 수취·지급 일정은 어떠한가?"]
    if direction == "환율하락":
        q.append("외화 수취(수출대금 등)의 환전 시점과 방식은? 공시된 외화 순자산이 영업거래에서 나온 것인가, 예금·대여금 등인가?")
    elif direction == "환율상승":
        q.append("외화 지급의 구성은? 수입대금 등 영업거래인가, 외화차입금인가? 만기는 언제인가?")
    else:
        q.append("외화 노출의 원인은 수출입 결제인가, 외화차입금·예금 등 재무거래인가?")
    instruments = [h for h in hedge.split("; ") if h not in ("미확인", "기타", "")]
    if instruments:
        q.append(f"공시된 관리수단({', '.join(instruments)})의 현재 잔액·만기와 운용 기준은? 기말 이후 달라진 점이 있는가?")
    else:
        q.append("환위험 관리수단을 쓰고 있는가? 쓰지 않는다면 그 이유(실수요 규모, 손익평가 부담, 증거금·정산 실무 등)는 무엇인가?")
    q.append("환위험 관련 의사결정 주체와 내부 기준(헤지 비율, 한도)은?")

    cautions = [AS_OF_NOTE, HUMAN_CHECK]
    if p.get("주석범위"):
        cautions.append(f"{p['주석범위']} 기준(실제 거래 법인은 종속회사일 수 있음)" if p["주석범위"] == "연결" else "별도 기준")
    if p.get("산출방식") == "항목합산(파생값)":
        cautions.append("영향금액은 같은 표의 계정 항목별 값을 더한 파생값")
    if p.get("세금기준") == "세후":
        cautions.append("세후 민감도라 세전이익 대비 비율을 계산하지 않음")
    if p.get("파생포함여부") in (None, "", "미확인"):
        cautions.append("민감도에 파생상품·헤지 효과가 포함됐는지 공시에서 확인되지 않음")
    if p.get("근소이익_이익률1%미만") or p.get("근소이익_비율100%초과"):
        cautions.append("이익 규모가 작아 비율이 크게 나옴(비교 제외)")
    if p.get("버전일치") == "N":
        cautions.append("재무 API와 원문의 접수번호가 다름")
    others = sorted({r["통화"] for r in all_rows if r.get("통화") and r.get("통화") != ccy and (r.get("불리한영향금액(원)") or 0) > 0})
    if others:
        cautions.append(f"다른 통화 민감도도 공시됨({', '.join(others)})")
    if p.get("추출메모"):
        cautions.append(f"추출 메모: {p['추출메모']}")
    return reason, " / ".join(q), " / ".join(cautions)


def _sheet(wb: Workbook, title: str, rows: list[dict], wide: tuple[str, ...] = ()) -> None:
    ws = wb.create_sheet(title)
    fields: list[str] = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    ws.append(fields)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append([r.get(k) for k in fields])
    for i, k in enumerate(fields, 1):
        letter = get_column_letter(i)
        ws.column_dimensions[letter].width = 70 if k in wide else 16
        for cell in ws[letter][1:]:
            if k.endswith("(원)") or k == "값(원문숫자)":
                cell.number_format = "#,##0;-#,##0"
            elif k.endswith("(%)"):
                cell.number_format = "0.0"
            if k in wide:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            if k == "원문링크" and cell.value:
                cell.hyperlink = cell.value
    ws.freeze_panes = "B2"
    if rows:
        ws.auto_filter.ref = ws.dimensions


def build(out_path) -> dict:
    status = paths.read_csv(paths.TABLES / "status.csv")
    selected = {r["stock_code"]: r for r in targets.load()}
    universe = paths.read_csv(paths.TABLES / "universe.csv")

    per_company: dict[str, list[dict]] = {}
    summary_all: list[dict] = []
    detail_all: list[dict] = []
    for s in status:
        summ, det, _ = review.summarize(s)
        for row in summ:
            row["비교조건"] = rank_table(row)
            thin = row.get("근소이익_이익률1%미만") or row.get("근소이익_비율100%초과")
            ok = row["비교조건"] and row.get("이익상태") == "흑자" and not thin and (
                row.get("세전이익대비(%)") is not None or row.get("세전이익대비_세금기준미확인(%)") is not None)
            row["비교가능"] = "Y" if ok else "N"
        for row in summ:
            row.pop("접수번호", None)
            row.pop("종목코드", None)
        per_company[s["stock_code"]] = summ
        summary_all += summ
        detail_all += det

    by_table: dict[str, list[dict]] = collections.defaultdict(list)
    for row in summary_all:
        if row["비교가능"] == "Y":
            by_table[row["비교조건"]].append(row)

    mid_cut, large_cut = size_thresholds(universe)
    sheet1, sheet2, sheet4 = [], [], []
    for s in status:
        sel = selected[s["stock_code"]]
        rows = per_company[s["stock_code"]]
        p = primary_row(rows)
        reason, questions, cautions = narrative(p, rows)
        group = {"manufacturing": "제조업", "trade_logistics": "도소매·운수", "other_nonfinancial": "기타 비금융"}.get(s["industry_group"], s["industry_group"])
        clue = ("업종상 수출입 가능성 있음(공시로 확정 불가, 확인 필요)" if s["industry_group"] != "other_nonfinancial"
                else "사업상 관련성 확인 필요")
        extract_state = "자동검증 통과" if p.get("상태") and not str(p["상태"]).startswith(("탐색", "추출없음", "구간", "주석단서")) else "추출 없음"
        sheet1.append({
            "회사명": s["corp_name"], "종목코드": s["stock_code"], "시장": s["market"],
            "업종(KIND)": s["industry"], "주요제품(KIND)": sel.get("main_product", ""), "업종그룹": group,
            "규모": size_label(float(sel["revenue"]) if sel.get("revenue") else None, mid_cut, large_cut),
            "FY2025매출(원)": float(sel["revenue"]) if sel.get("revenue") else None, "매출기준범위": {"CFS": "연결", "OFS": "별도"}.get(sel.get("revenue_scope"), ""),
            "비고(선정)": (sel["selection_basis"] + (f" [모집단 기준 밖: {sel['eligibility_note']}]" if sel.get("eligibility_note") else "")
                       if sel.get("selection_round") == "직접지정" else ""),
            "외화거래 관련성": clue,
            "검증표본(15)": s.get("pilot", ""), "사업보고서": s.get("filing_status", ""),
            "제출일": s.get("rcept_dt", ""), "정정공시": s.get("has_amendment", ""), "첨부정정": s.get("attachment_amended", ""),
            "재무제표기준일": s.get("period_end", ""), "손익기간": s.get("pnl_period", ""), "재무범위": s.get("fin_scope", ""),
            "접수번호 버전일치": s.get("versions_match", ""),
            "계정매핑(매출/영업이익/세전이익)": "/".join(s.get(k, "") for k in ("revenue_mapping", "operating_income_mapping", "pretax_income_mapping")),
            "구간탐색": s.get("packet_status", ""), "추출": extract_state, "공시유형": p.get("상태", ""),
            "사람검증": "미실시", "원문링크": s.get("viewer_url", ""),
        })
        sheet2.append({
            "회사명": s["corp_name"], "종목코드": s["stock_code"], "시장": s["market"], "업종(KIND)": s["industry"],
            "비교조건": p.get("비교조건", ""), "비교가능": p.get("비교가능", "N"),
            "통화": p.get("통화", ""), "충격률(%)": p.get("충격률(%)"), "세금기준": p.get("세금기준", ""), "주석범위": p.get("주석범위", ""),
            "불리한영향금액(원)": p.get("불리한영향금액(원)"), "불리한방향": p.get("불리한방향", ""),
            "세전이익(원)": p.get("세전이익(원)"), "이익상태": p.get("이익상태", ""),
            "세전이익대비(%)": p.get("세전이익대비(%)"), "세전이익대비_세금기준미확인(%)": p.get("세전이익대비_세금기준미확인(%)"),
            "영업이익(원)": p.get("영업이익(원)"), "영업이익대비_규모비교(%)": p.get("영업이익대비_규모비교(%)"),
            "산출방식": p.get("산출방식", ""), "공시된관리방식": p.get("공시된관리방식", "미확인"),
            "검토·접촉 근거": reason, "현장 확인 질문": questions, "주의사항": cautions,
            "검증상태": HUMAN_CHECK, "원문링크": s.get("viewer_url", ""),
        })
        why = []
        if p.get("비교가능") != "Y":
            if not p.get("상태") or str(p.get("상태")).startswith(("탐색", "추출없음")):
                why.append("추출 결과 없음")
            elif p.get("상태") != "민감도공시":
                why.append(f"민감도 수치 없음({p.get('상태')})")
            elif str(p.get("산출방식", "")).startswith("계산보류"):
                why.append(p["산출방식"])
            elif p.get("불리한영향금액(원)") is None:
                why.append("한 방향(이익) 시나리오만 공시")
            elif p.get("이익상태") in ("적자", "0", "미확인"):
                why.append(f"세전이익 {p.get('이익상태')}")
            elif p.get("근소이익_이익률1%미만") or p.get("근소이익_비율100%초과"):
                why.append("근소이익(세전이익률 1% 미만 또는 비율 100% 초과)")
            elif not p.get("비교조건"):
                why.append(f"비교조건 밖({p.get('비교군제외사유') or '조건 불일치'})")
        if p.get("상태") != "민감도공시" and "민감도" in (p.get("추출메모") or "") and "환" in (p.get("추출메모") or ""):
            why.append("추출 메모에 옮기지 못한 민감도 수치 언급: 원문 확인 필요")
        if s.get("packet_status") not in ("구간확보",):
            why.append(f"구간탐색: {s.get('packet_status')}")
        if "매핑확인필요" in (s.get("revenue_mapping"), s.get("operating_income_mapping"), s.get("pretax_income_mapping")):
            why.append("재무 계정 매핑 확인 필요")
        if s.get("versions_match") == "N":
            why.append("접수번호 버전불일치")
        rev_won = float(sel["revenue"]) if sel.get("revenue") else None
        suspicious = [r for r in rows if rev_won and (r.get("불리한영향금액(원)") or 0) > 0.3 * rev_won]
        if suspicious:
            why.append("영향금액이 매출의 30%를 넘음: 단위·표 해석 확인 필요(" + ", ".join(sorted({r["통화"] for r in suspicious})) + ")")
        if why:
            sheet4.append({
                "회사명": s["corp_name"], "검토 사유": " / ".join(why),
                "통화": p.get("통화", ""), "충격률(%)": p.get("충격률(%)"), "세금기준": p.get("세금기준", ""),
                "불리한영향금액(원)": p.get("불리한영향금액(원)"), "세전이익(원)": p.get("세전이익(원)"),
                "세전이익대비(%)": p.get("세전이익대비(%)"), "비고": p.get("비고", ""), "추출메모": p.get("추출메모", ""),
                "원문링크": s.get("viewer_url", ""),
            })
    if not any(r.get("비고(선정)") for r in sheet1):
        for r in sheet1:
            r.pop("비고(선정)", None)  # 직접 지정한 회사가 없으면 빈 열을 만들지 않는다
    sheet2.sort(key=lambda r: r["회사명"])  # 순위를 정하지 않으므로 회사명순. 필요한 열로 직접 정렬해 본다

    reasons = collections.Counter(c for u in universe for c in u["exclusion_reasons"].split(";") if c)
    notes = [
        {"항목": "자료의 성격", "내용": "공개 DART 공시에서 추출한, 추가 검토가 필요한 기업 목록이다. 미헤지 기업 목록이나 고객 순위가 아니며 순위를 매기지 않는다. 민감도가 크다는 것이 헤지 부족이나 통화선물 적합성을 뜻하지 않는다."},
        {"항목": "검증 상태", "내용": "모든 수치는 자동 검증(원문 인용 대조, 형식 검사)만 통과한 상태이며 사람의 원문 대조는 아직 하지 않았다. 통화가 열로 나뉜 표의 열 대응, 표가 대상으로 하는 금융상품 범위는 자동 검증이 확인하지 못한다."},
        {"항목": "기준", "내용": "FY2025 사업보고서(12월 결산), 2025-12-31 기준. 분석 기준일 2026-12-07 현재의 정정공시 반영. 2025년 말 노출은 현재의 실제 노출이 아니다."},
        {"항목": "모집단", "내용": f"KRX KIND 상장법인목록(2026-12-07) {len(universe)}개 중 적격 {sum(1 for u in universe if u['eligible'] == 'Y')}개. 제외 사유(중복 집계): " + ", ".join(f"{k} {v}" for k, v in reasons.most_common())},
        {"항목": "선정", "내용": f"모집단을 업종그룹(제조, 도소매·운수, 기타 비금융)과 시장(KOSPI, KOSDAQ)으로 나누고 그 안에서 무작위로 뽑았다. 매출 {_eok(mid_cut)} 미만(모집단 하위 20%)은 뽑지 않았고, 매출 {_eok(large_cut)} 이상(상위 10%)은 일부만 포함했다. 처음 100개는 제조 70 / 도소매·운수 15 / 기타 15, 이후 추가분은 제조 90 / 도소매·운수 10, 코스닥 80% 비중이다. 민감도 표 유무는 선정에 쓰지 않았고, 뽑은 뒤 교체하지 않았다. 매출은 FY2025 기준이다."},
        {"항목": "불리한영향금액", "내용": "MAX(0, -상승 시 영향, -하락 시 영향). 통화별·시나리오별로 따로 계산하며 통화 간 합산·시나리오 상계는 하지 않는다. 한 방향(이익)만 공시된 경우는 0이 아니라 빈칸이다."},
        {"항목": "세전이익대비(%)", "내용": "불리한 영향금액 ÷ 같은 기간·같은 범위의 세전이익 × 100. 세전 민감도이고 세전이익이 양수일 때만 계산한다. 기말 공시상 시나리오 금액을 보고기간 이익 규모와 비교한 선별지표이며, 손실 확률·예측치나 매출·영업이익 전체의 실제 민감도가 아니다."},
        {"항목": "영업이익대비_규모비교(%)", "내용": "규모 비교용 보조지표. 영업이익 자체의 환율 민감도가 아니다."},
        {"항목": "비교조건", "내용": "A = USD·10%·세전·연결(기본). B = USD·5%·세전·연결. C = 세전·세후 기준이 공시에 없는 건(참고). 조건이 같은 기업끼리만 금액·비율을 비교할 수 있다. 5%를 10%로 환산하지 않았다. 이 자료는 순위를 매기지 않으며 목록은 회사명순이다."},
        {"항목": "비교가능 = N", "내용": "적자·0, 근소이익(세전이익률 1% 미만 또는 비율 100% 초과: 잠정 기준), 세후 민감도, 별도 기준, 통화 미구분 합산, 계산 보류 건은 다른 기업과 나란히 비교하지 않고 '예외·검토대기'에 사유를 적는다."},
        {"항목": "산출방식", "내용": "공시값 = 원문이 통화 합계를 직접 제시. 항목합산(파생값) = 같은 표의 계정 항목별 값을 더한 것. 계산보류 = 표 구조나 단위·충격률 때문에 계산하지 않음."},
        {"항목": "관리방식", "내용": "공시에 기재된 것만 옮겼다. '기타'는 '파생상품 없음' 같은 기재를 포함하며, '미확인'은 언급이 없다는 뜻이지 헤지를 하지 않는다는 뜻이 아니다."},
        {"항목": "문장 생성", "내용": "검토·접촉 근거, 현장 확인 질문, 주의사항은 추출된 필드에서 정해진 문형으로 프로그램이 만들었다."},
    ]
    wb = Workbook()
    wb.remove(wb.active)
    _sheet(wb, "1.기업선정·처리현황", sheet1)
    _sheet(wb, "2.영업 검토목록", sheet2, wide=("검토·접촉 근거", "현장 확인 질문", "주의사항"))
    _sheet(wb, "3.통화·시나리오별 지표", summary_all, wide=("비고", "추출메모", "비교군제외사유"))
    _sheet(wb, "4.추출 원자료", detail_all, wide=("원문인용", "설명"))
    _sheet(wb, "5.예외·검토대기", sheet4, wide=("검토 사유", "추출메모", "비고"))
    _sheet(wb, "6.지표 설명", notes, wide=("내용",))
    paths.ensure(out_path.parent)
    wb.save(out_path)
    paths.write_csv(paths.TABLES / "review_list.csv", sheet2)
    paths.write_csv(paths.TABLES / "sensitivity_summary.csv", summary_all)
    paths.write_csv(paths.TABLES / "extraction_rows.csv", detail_all)
    return {
        "companies": len(sheet1), "extracted": sum(1 for r in sheet1 if r["추출"] == "자동검증 통과"),
        "note_status": dict(collections.Counter(r["공시유형"] for r in sheet1)),
        "comparable": {k: len(v) for k, v in sorted(by_table.items())}, "exceptions": len(sheet4),
    }
