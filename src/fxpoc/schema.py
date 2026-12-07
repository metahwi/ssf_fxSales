"""LLM 추출 결과의 구조. 기업당 한 숫자로 합치지 않고 통화·시나리오 단위로 저장한다.

원칙: 원문에 없는 값은 채우지 않는다. 확인되지 않으면 '미확인' 또는 null.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "1"

Scope = Literal["연결", "별도", "미확인"]
TaxBasis = Literal["세전", "세후", "미확인"]
ImpactTarget = Literal["당기손익", "기타포괄손익", "자본", "미확인"]
Direction = Literal["상승", "하락"]
Inclusion = Literal["포함", "제외", "미확인"]
AmountKind = Literal["외화원금액", "원화환산액", "미확인"]
ExposureItem = Literal[
    "외화자산합계", "외화부채합계", "순노출", "현금및현금성자산", "매출채권", "기타채권",
    "매입채무", "차입금", "기타채무", "파생상품", "기타",
]
Instrument = Literal[
    "자연헤지", "선물환", "통화선물", "통화스왑", "통화옵션", "환변동보험", "기타", "미확인",
]
NoteStatus = Literal[
    "민감도공시", "노출만공시", "공시상중요하지않음", "관련주석없음_검토필요",
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(_Strict):
    """패킷 안에서 다시 찾을 수 있는 위치와 원문 인용(글자 그대로)."""
    section_title: str
    note_no: str | None = None
    table_id: str | None = None
    quote: str = Field(min_length=1)


class Exposure(_Strict):
    fs_scope: Scope
    currency: str                      # USD, EUR, JPY, CNY ...
    item: ExposureItem
    amount: float                      # 원문 숫자 그대로(단위 미적용), 부호 유지
    unit: str                          # 예: 천원, 백만원, 천USD
    amount_kind: AmountKind
    period_end: str | None = None      # 예: 2025-12-31
    evidence: Evidence


class Sensitivity(_Strict):
    fs_scope: Scope
    currency: str
    rate_base_currency: str            # 환율의 기준통화. 원화 환율이면 KRW
    shock_pct: float | None            # 10% -> 10.0, 원문에 없으면 null
    item: str | None = None            # 표가 계정 항목별이면 그 항목(예: 매출채권). 통화 합계 행이면 null
    direction: Direction               # 해당 통화 환율(=외화 가치)의 상승/하락
    impact: float                      # 원문 숫자 그대로, 이익 +, 손실 -
    unit: str
    tax_basis: TaxBasis
    impact_target: ImpactTarget
    coverage: str                      # 민감도 분석 대상(원문 기술 요약)
    assumptions: str | None = None
    derivatives_included: Inclusion
    period_end: str | None = None
    evidence: Evidence


class Hedging(_Strict):
    fs_scope: Scope
    instrument: Instrument
    description: str                   # 원문에 근거한 요약
    evidence: Evidence | None = None   # instrument 가 '미확인' 이면 null 가능


class Extraction(_Strict):
    schema_version: Literal["1"] = SCHEMA_VERSION
    corp_code: str
    rcept_no: str
    packet_sha256: str | None = None   # 검증기가 채운다
    note_status: NoteStatus
    note_status_evidence: Evidence | None = None
    exposures: list[Exposure] = []
    sensitivities: list[Sensitivity] = []
    hedging: list[Hedging] = []
    extractor_notes: str | None = None  # 모호한 점, 사람이 확인할 사항
