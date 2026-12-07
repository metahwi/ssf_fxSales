"""원문 XML에서 환위험 관련 구간만 잘라 LLM이 읽을 패킷(markdown)을 만든다.

- 주석은 주석 번호 단위로 묶는다. 표의 머리글·단위 표·앞뒤 설명이 함께 들어가게 한다.
- 긴 주석은 단서가 있는 블록 주변만 넣고, 생략한 구간을 패킷에 표시한다.
- 단서를 못 찾으면 '무노출'이 아니라 '탐색실패_검토대기'다.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from lxml import etree

PACKET_VERSION = "3"
NOTE_BUDGET = 40000          # 주석 구간 글자 수 예산. 넘는 후보는 버리지 않고 목록으로 남긴다
RISK_SECTION_WHOLE = 8000    # '위험관리 및 파생거래' 절은 이 이하면 통째로
RISK_SECTION_BUDGET = 10000
WINDOW_BEFORE, WINDOW_AFTER, TABLE_RUN_MAX = 2, 6, 12
MIN_CLUSTER_SCORE = 20       # 회계정책·현금흐름표의 '환율변동' 같은 스치는 언급을 걸러낸다
FALLBACK_CLUSTER_SCORE = 10  # 기준을 넘는 구간이 하나도 없을 때만 쓰는 낮은 기준(짧은 환위험 주석)
DERIV_SMALL_CHARS = 6000     # 점수가 낮아도 환 파생상품 언급이 있는 짧은 구간은 넣는다(관리방식 근거)

# 환위험을 직접 가리키는 말(가중 4)
RISK_TERMS = ("환위험", "외환위험", "환율변동위험", "환율위험", "통화위험", "외화위험", "환리스크", "환율변동", "환율 변동")
# 외화 노출 표를 가리키는 말(가중 2)
EXPO_TERMS = ("외화자산", "외화부채", "외화 자산", "외화 부채", "화폐성 외화", "외화금융", "외화표시", "외화로 표시")
# 환 관련 파생·헤지(가중 1)
DERIV_TERMS = ("통화선도", "통화스왑", "선물환", "통화선물", "통화옵션", "환변동보험", "환헤지")
SENS_TERM = "민감도"
CCY = re.compile(r"(?<![A-Za-z])(USD|EUR|JPY|CNY|CNH|GBP|HKD|VND|MXN|INR|PLN|SGD|AUD|CAD|CHF|IDR|THB|BRL|RUB|TWD|MYR)(?![A-Za-z])|미국\s*달러|미화|유로화|엔화|위안화")

NOTE_HEAD = re.compile(r"^\s*(\d{1,2})\s*[.．]\s*(?!\d)(\S.{0,40})")
WS = re.compile(r"\s+")


def norm(text: str) -> str:
    return WS.sub(" ", text).strip()


def parse_xml(path: Path):
    return etree.parse(str(path), etree.XMLParser(recover=True, huge_tree=True)).getroot()


def doc_name(root) -> str:
    el = root.find(".//DOCUMENT-NAME")
    return norm("".join(el.itertext())) if el is not None else ""


def find_sections(root, pattern: str) -> list:
    rx = re.compile(pattern)
    out = []
    for sec in root.iter("SECTION-1", "SECTION-2", "SECTION-3"):
        title = sec.find("TITLE")
        if title is not None and rx.search(norm("".join(title.itertext()))):
            out.append(sec)
    return out


def render_table(table) -> str:
    """표를 '| a | b |' 행으로 만든다. 병합 셀(ROWSPAN/COLSPAN)은 값을 반복해 채워
    모든 행이 같은 열 구성을 갖게 한다."""
    rows: list[str] = []
    pending: dict[int, tuple[int, str]] = {}  # 열 번호 -> (남은 행 수, 값)
    for tr in table.iter("TR"):
        cells: list[str] = []
        col = 0

        def fill_pending():
            nonlocal col
            while col in pending:
                left, value = pending[col]
                cells.append(value)
                if left <= 1:
                    del pending[col]
                else:
                    pending[col] = (left - 1, value)
                col += 1

        for c in tr:
            if not (isinstance(c.tag, str) and c.tag in ("TH", "TD", "TE", "TU")):
                continue
            fill_pending()
            text = norm("".join(c.itertext()))
            try:
                rowspan, colspan = int(c.get("ROWSPAN") or 1), int(c.get("COLSPAN") or 1)
            except ValueError:
                rowspan, colspan = 1, 1
            for _ in range(max(1, min(colspan, 50))):
                cells.append(text)
                if rowspan > 1:
                    pending[col] = (rowspan - 1, text)
                col += 1
        fill_pending()
        if any(cells):
            rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows)


INLINE_TAGS = {"SPAN", "A", "B", "I", "U", "SUB", "SUP", "FONT", "STRONG", "EM"}
CELL_TAGS = ("TH", "TD", "TE", "TU")
LAYOUT_CELL_CHARS = 3000


def is_data_table(table) -> bool:
    """수치 표인지, 본문을 감싼 레이아웃 표인지 구분한다.
    안에 다른 표가 있거나 한 칸이 지나치게 길면 레이아웃 표로 보고 안으로 들어간다."""
    if next(table.iter("TABLE"), None) is not None and any(t is not table for t in table.iter("TABLE")):
        return False
    return all(len("".join(c.itertext())) <= LAYOUT_CELL_CHARS for c in table.iter(*CELL_TAGS))


def has_block_child(el) -> bool:
    return any(isinstance(d.tag, str) and d.tag in ("P", "TABLE", "TITLE") for d in el.iterdescendants())


class _EndOfSection(Exception):
    pass


def flatten(section) -> list[dict]:
    """구간을 문서 순서의 블록(제목·문단·표) 목록으로 편다.

    DART 원문은 주석 전체가 레이아웃 표 한 칸이나 중첩된 P 안에 들어 있는 경우가 있어
    수치 표만 한 블록으로 두고 나머지는 재귀적으로 풀어 낸다.
    """
    blocks: list[dict] = []
    buf: list[str] = []

    def flush():
        text = norm(" ".join(buf))
        buf.clear()
        if text:
            blocks.append({"kind": "p", "text": text})

    def walk(el):
        if el.text:
            buf.append(el.text)
        for child in el:
            if isinstance(child.tag, str):
                if child.tag == "TABLE" and is_data_table(child):
                    flush()
                    text = render_table(child)
                    if text:
                        blocks.append({"kind": "table", "text": text})
                elif child.tag == "TITLE":
                    flush()
                    # 일부 원문은 뒤따르는 절이 이 절 안에 중첩되어 있다. 다른 절의 제목
                    # (부모가 SECTION-n 인 TITLE)을 만나면 이 절은 거기서 끝난 것으로 본다.
                    if child.getparent() is not section and str(child.getparent().tag).startswith("SECTION"):
                        raise _EndOfSection
                    text = norm("".join(child.itertext()))
                    if text:
                        blocks.append({"kind": "title", "text": text})
                elif child.tag in INLINE_TAGS and not has_block_child(child):
                    buf.append("".join(child.itertext()))
                else:
                    flush()
                    walk(child)
                    flush()
            if child.tail:
                buf.append(child.tail)

    try:
        walk(section)
    except _EndOfSection:
        pass
    flush()
    if blocks and blocks[0]["kind"] == "title":
        blocks = blocks[1:]  # 구간 자체의 제목('3. 연결재무제표 주석')은 주석 머리가 아니다
    for i, b in enumerate(blocks):
        b["i"] = i
    return blocks


def assign_notes(blocks: list[dict]) -> None:
    """'12. 제목' 꼴의 문단·제목을 주석 머리로 본다. 번호가 직전보다 커질 때만 인정해
    주석 안의 번호 목록을 주석 경계로 오인하지 않게 한다."""
    current, title = 0, "(주석 머리 이전)"
    for b in blocks:
        if b["kind"] in ("p", "title"):
            m = NOTE_HEAD.match(b["text"])
            # TITLE 요소로 표시된 머리는 그대로 믿고, 문단은 번호가 이어질 때만 인정한다
            if m and (b["kind"] == "title" or current < int(m.group(1)) <= current + 2):
                current, title = int(m.group(1)), norm(m.group(2))[:30]
        b["note_no"], b["note_title"] = current, title


def is_anchor(text: str) -> bool:
    if any(t in text for t in RISK_TERMS + EXPO_TERMS + DERIV_TERMS):
        return True
    # '민감도'는 퇴직급여·이자율 주석에도 나오므로 통화 표기가 같이 있을 때만 단서로 본다
    return SENS_TERM in text and bool(CCY.search(text))


def find_clusters(blocks: list[dict]) -> list[dict]:
    """단서 블록 주변 창을 만들고 겹치면 합친 뒤 점수를 매긴다."""
    n = len(blocks)
    spans: list[list[int]] = []
    for b in blocks:
        if not is_anchor(b["text"]):
            continue
        start, end = max(0, b["i"] - WINDOW_BEFORE), min(n - 1, b["i"] + WINDOW_AFTER)
        extra = 0
        while end < n - 1 and blocks[end + 1]["kind"] == "table" and extra < TABLE_RUN_MAX:
            end, extra = end + 1, extra + 1
        if spans and start <= spans[-1][1] + 1:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    clusters = []
    for start, end in spans:
        text = " ".join(blocks[i]["text"] for i in range(start, end + 1))
        risk = sum(text.count(t) for t in RISK_TERMS)
        expo = sum(text.count(t) for t in EXPO_TERMS)
        deriv = sum(text.count(t) for t in DERIV_TERMS)
        ccy = len(CCY.findall(text))
        sens = text.count(SENS_TERM) if (risk or expo or ccy) else 0
        clusters.append({
            "start": start, "end": end, "chars": len(text),
            "risk": risk, "expo": expo, "deriv": deriv, "sens": sens, "ccy": ccy,
            "score": 4 * risk + 3 * sens + 2 * expo + deriv + min(ccy, 10),
            "note_no": blocks[start]["note_no"], "note_title": blocks[start]["note_title"],
        })
    return clusters


def select_blocks(blocks: list[dict], budget: int) -> tuple[list[int], dict]:
    """점수가 높은 후보 구간부터 예산까지 넣는다. 빠진 후보는 요약에 남긴다."""
    found = find_clusters(blocks)
    clusters: list[dict] = []
    for min_score in (MIN_CLUSTER_SCORE, FALLBACK_CLUSTER_SCORE):
        clusters = [c for c in found if c["score"] >= min_score or (c["deriv"] and c["chars"] <= DERIV_SMALL_CHARS)]
        if any(c["risk"] or c["expo"] or c["sens"] for c in clusters):
            break
    keep: set[int] = set()
    used, kept, dropped = 0, [], []
    for c in sorted(clusters, key=lambda c: (-c["score"], c["start"])):
        if used + c["chars"] <= budget or not kept:
            keep.update(range(c["start"], c["end"] + 1))
            used += c["chars"]
            kept.append(c)
        else:
            dropped.append(c)
    summary = {
        "kept": sorted(kept, key=lambda c: c["start"]),
        "dropped": sorted(dropped, key=lambda c: c["start"]),
        "fx_hits": sum(c["risk"] + c["expo"] for c in kept),
        "sens_hits": sum(c["sens"] for c in kept),
        "deriv_hits": sum(c["deriv"] for c in kept),
        # 예산 때문에 빠진 후보 가운데 환위험·민감도 단서가 있는 것이 있으면 사람이 확인해야 한다
        "dropped_relevant": sum(1 for c in dropped if c["risk"] or c["sens"]),
    }
    return sorted(keep), summary


def render(blocks: list[dict], keep: list[int], label: str) -> str:
    lines, prev = [], None
    for i in keep:
        b = blocks[i]
        if prev is not None and i != prev + 1:
            lines.append(f"[...생략: {label}-B{prev + 1}~B{i - 1}...]")
        lines.append(f"[{label}-B{i} 주석{b['note_no']} {b['kind']}]")
        lines.append(b["text"])
        prev = i
    return "\n".join(lines)


def build_packet(meta: dict, docs: dict[str, Path], fin_scope: str) -> tuple[str | None, dict]:
    """docs: {'main': 본문, 'cons_audit': 연결감사보고서, 'audit': 감사보고서} 중 있는 것.

    주석 출처 우선순위: 재무 API와 같은 범위의 본문 주석 -> 같은 범위의 감사보고서 주석 -> 다른 범위.
    """
    want_cons = fin_scope != "별도"
    candidates = []
    if "main" in docs:
        candidates += [("main", r"연결\s*재무제표\s*주석", "연결"), ("main", r"^(?!.*연결).*재무제표\s*주석", "별도")]
    if "cons_audit" in docs:
        candidates.append(("cons_audit", r"^주석", "연결"))
    if "audit" in docs:
        candidates.append(("audit", r"^주석", "별도"))
    candidates.sort(key=lambda c: (c[2] != ("연결" if want_cons else "별도"), c[0] != "main"))

    roots = {k: parse_xml(p) for k, p in docs.items()}
    info: dict = {"packet_version": PACKET_VERSION, "tried": [], "status": "탐색실패_검토대기"}
    parts: list[str] = []
    for key, pattern, scope in candidates:
        secs = find_sections(roots[key], pattern)
        if not secs:
            continue
        blocks = flatten(secs[0])
        size = sum(len(b["text"]) for b in blocks)
        assign_notes(blocks)
        keep, summary = select_blocks(blocks, NOTE_BUDGET)
        info["tried"].append({"source": key, "scope": scope, "section_chars": size, **{k: summary[k] for k in ("fx_hits", "sens_hits", "deriv_hits")}})
        if size < 2000 or not keep or (summary["fx_hits"] + summary["sens_hits"]) == 0:
            continue
        title = norm("".join(secs[0].find("TITLE").itertext()))
        parts.append(
            f"## 주석 구간 | 범위: {scope} | 출처파일: {docs[key].name} | 절: {title}\n" + render(blocks, keep, "N")
            + "".join(
                f"\n[예산 초과로 제외된 후보: N-B{c['start']}~B{c['end']} 주석{c['note_no']} 점수{c['score']}]"
                for c in summary["dropped"]
            )
        )
        info.update({"status": "구간확보", "note_scope": scope, "note_source": docs[key].name,
                     "note_section": title, "kept": summary["kept"], "dropped": summary["dropped"],
                     "dropped_relevant": summary["dropped_relevant"],
                     "fx_hits": summary["fx_hits"], "sens_hits": summary["sens_hits"], "deriv_hits": summary["deriv_hits"]})
        break

    # 사업의 내용 중 '위험관리 및 파생거래' (본문에만 있다)
    if "main" in roots:
        secs = find_sections(roots["main"], r"위험관리\s*및\s*파생거래")
        if secs:
            blocks = flatten(secs[0])
            for b in blocks:
                b["note_no"], b["note_title"] = 0, "위험관리 및 파생거래"
            size = sum(len(b["text"]) for b in blocks)
            keep = [b["i"] for b in blocks] if size <= RISK_SECTION_WHOLE else select_blocks(blocks, RISK_SECTION_BUDGET)[0]
            if keep:
                parts.append(
                    f"## 사업의 내용 구간 | 출처파일: {docs['main'].name} | 절: 위험관리 및 파생거래\n" + render(blocks, keep, "R")
                )
                info["risk_section_chars"] = size

    if info["status"] != "구간확보":
        if not parts:
            return None, info
        # 주석에서 단서를 못 찾았지만 사업의 내용 구간은 있다. 무노출로 보지 않고 이 구간만으로 분류하게 한다.
        info["status"] = "주석단서없음_사업내용만"
        info["note_scope"] = ""
        parts.insert(0, "## 주석 구간 | 환위험·민감도·외화자산부채 단서를 찾지 못함(주석에 해당 내용이 없다는 뜻은 아님)")
    head = (
        f"# 패킷 | {meta['corp_name']} | corp_code {meta['corp_code']} | 접수번호 {meta['rcept_no']} | "
        f"사업연도 {meta['year']} | 재무제표 기준일 {meta['year']}-12-31 | 재무 API 범위 {fin_scope}\n"
    )
    text = head + "\n\n".join(parts) + "\n"
    info["chars"] = len(text)
    info["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if info.get("dropped_relevant") and info["status"] == "구간확보":
        info["status"] = "구간확보_일부제외확인필요"
    return text, info
