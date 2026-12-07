"""추출 JSON의 자동 검증. LLM의 확신도는 쓰지 않고, 원문 대조로만 판정한다.

오류(error)는 통과 불가, 경고(warning)는 사람 검토 대상이다.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from pydantic import ValidationError

from . import paths
from .schema import Extraction

EXTRACT_VERSION = "2"
ALL_CURRENCIES = "ALL"  # 원문이 통화를 구분하지 않은 합산 민감도
CCY_OK = re.compile(r"^[A-Z]{3}$")
WS = re.compile(r"\s+")


def _squash(text: str) -> str:
    return WS.sub("", text)


def _num_forms(value: float) -> list[str]:
    v = abs(value)
    forms = [str(int(v))] if float(v).is_integer() else []
    forms.append(repr(float(v)).rstrip("0").rstrip("."))
    return forms


def _check_evidence(label: str, ev, value, packet_sq: str, errors: list[str]) -> None:
    quote_sq = _squash(ev.quote)
    if quote_sq not in packet_sq:
        errors.append(f"{label}: 근거 인용문이 패킷 원문에 없음: {ev.quote[:60]!r}")
        return
    if value is not None:
        digits = quote_sq.replace(",", "")
        if not any(f in digits for f in _num_forms(value)):
            errors.append(f"{label}: 숫자 {value!r} 가 근거 인용문 안에 없음")


def validate(packet_path: Path, extract_path: Path) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    packet = packet_path.read_text(encoding="utf-8")
    packet_sq = _squash(packet)
    try:
        ex = Extraction.model_validate_json(extract_path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        return {"ok": False, "errors": [f"스키마 오류: {e['loc']} {e['msg']}" for e in exc.errors()[:20]], "warnings": []}

    corp_code, rcept_no = packet_path.name.split("_")[:2]
    if ex.corp_code != corp_code or ex.rcept_no != rcept_no:
        errors.append("corp_code/rcept_no 가 패킷 파일과 다름")

    for i, e in enumerate(ex.exposures):
        if not CCY_OK.match(e.currency):
            errors.append(f"exposures[{i}]: 통화 코드 형식 오류 {e.currency!r}")
        _check_evidence(f"exposures[{i}]", e.evidence, e.amount, packet_sq, errors)
    groups: dict[tuple, dict[str, float]] = {}
    for i, s in enumerate(ex.sensitivities):
        if s.currency == ALL_CURRENCIES and s.item is None:
            warnings.append(f"sensitivities[{i}]: 통화 미구분 합산 민감도(USD 비교군과 별도)")
        if not CCY_OK.match(s.currency) or not CCY_OK.match(s.rate_base_currency):
            errors.append(f"sensitivities[{i}]: 통화 코드 형식 오류")
        if s.shock_pct is not None and not (0 < s.shock_pct <= 50):
            errors.append(f"sensitivities[{i}]: 충격률 범위 밖 {s.shock_pct}")
        _check_evidence(f"sensitivities[{i}]", s.evidence, s.impact, packet_sq, errors)
        key = (s.fs_scope, s.currency, s.item, s.shock_pct, s.impact_target, s.tax_basis)
        if s.direction in groups.setdefault(key, {}):
            errors.append(f"sensitivities[{i}]: 같은 조건의 {s.direction} 시나리오가 중복")
        groups[key][s.direction] = s.impact
    for key, d in groups.items():
        if len(d) == 2 and d["상승"] * d["하락"] > 0:
            warnings.append(f"{key[1]} {key[2] or ''}: 상승·하락 영향의 부호가 같음(원문 확인 필요)")
        if len(d) == 1:
            warnings.append(f"{key[1]} {key[2] or ''}: 한 방향 시나리오만 있음")
    for i, h in enumerate(ex.hedging):
        if h.instrument != "미확인" and h.evidence is None:
            errors.append(f"hedging[{i}]: 관리방식 {h.instrument} 에 근거가 없음")
        if h.evidence is not None:
            _check_evidence(f"hedging[{i}]", h.evidence, None, packet_sq, errors)
    if ex.note_status_evidence is not None:
        _check_evidence("note_status", ex.note_status_evidence, None, packet_sq, errors)

    if ex.note_status == "민감도공시" and not ex.sensitivities:
        errors.append("note_status 가 민감도공시인데 sensitivities 가 비어 있음")
    if ex.note_status != "민감도공시" and ex.sensitivities:
        errors.append("sensitivities 가 있는데 note_status 가 민감도공시가 아님")
    if ex.note_status in ("공시상중요하지않음", "관련주석없음_검토필요") and ex.note_status_evidence is None and ex.note_status == "공시상중요하지않음":
        errors.append("'공시상중요하지않음' 은 근거 문장이 있어야 함")

    ok = not errors
    if ok:
        data = json.loads(extract_path.read_text(encoding="utf-8"))
        data["packet_sha256"] = hashlib.sha256(packet.encode("utf-8")).hexdigest()
        extract_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": ok, "errors": errors, "warnings": warnings,
            "counts": {"exposures": len(ex.exposures), "sensitivities": len(ex.sensitivities), "hedging": len(ex.hedging)},
            "note_status": ex.note_status}


def paths_for(stem: str, version: str = EXTRACT_VERSION) -> tuple[Path, Path]:
    """stem: {corp_code}_{rcept_no}_p{N}  ->  (패킷, 추출 JSON)"""
    return paths.PACKETS / f"{stem}.md", paths.EXTRACT / f"{stem}_e{version}.json"


def latest_extract(stem: str) -> Path | None:
    """가장 높은 추출 버전의 파일. 검증을 통과한 것만 쓴다."""
    for v in range(int(EXTRACT_VERSION), 0, -1):
        f = paths.EXTRACT / f"{stem}_e{v}.json"
        val = f.with_suffix(".validation.json")
        if f.exists() and val.exists() and json.loads(val.read_text(encoding="utf-8")).get("ok"):
            return f
    return None
