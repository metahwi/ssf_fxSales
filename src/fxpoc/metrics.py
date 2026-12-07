"""비교지표. 부호를 유지하고, 조건이 맞지 않으면 계산하지 않는다(None).

이 비율은 기말 공시상 환율 시나리오의 영향금액을 보고기간 이익 규모와 비교한 선별지표다.
향후 손실의 확률·예측치나 매출·영업이익 전체의 실제 민감도가 아니다.
"""
from __future__ import annotations

BASE_CURRENCY = "USD"
BASE_SHOCK_PCT = 10.0


def adverse_impact(impact_up: float | None, impact_down: float | None) -> float | None:
    """불리한 영향금액 = MAX(0, -상승 시 영향, -하락 시 영향). 둘 다 없으면 None.

    한 방향만 공시됐고 그 방향이 이익이면, 반대 방향의 손실을 알 수 없으므로 0 이 아니라 None 이다.
    """
    values = [v for v in (impact_up, impact_down) if v is not None]
    if not values:
        return None
    if len(values) == 1 and values[0] >= 0:
        return None
    return max(0.0, *[-v for v in values])


def adverse_direction(impact_up: float | None, impact_down: float | None) -> str | None:
    """불리한 환율 방향: 'up' / 'down' / 'none'(손실 시나리오 없음) / None(자료 없음)."""
    adv = adverse_impact(impact_up, impact_down)
    if adv is None:
        return None
    if adv == 0:
        return "none"
    if impact_up is not None and -impact_up == adv:
        return "up"
    return "down"


def impact_ratio_pct(adverse: float | None, profit: float | None) -> float | None:
    """이익 대비 영향비율(%). 이익이 양수일 때만 계산한다."""
    if adverse is None or profit is None or profit <= 0:
        return None
    return adverse / profit * 100.0


def profit_state(pretax: float | None) -> str:
    if pretax is None:
        return "미확인"
    if pretax < 0:
        return "적자"
    if pretax == 0:
        return "0"
    return "흑자"


def thin_profit_flags(
    pretax: float | None,
    revenue: float | None,
    adverse: float | None,
    margin_cutoff: float | None = None,
) -> dict[str, bool | None]:
    """근소이익 판정 대안 세 가지. 어느 것을 쓸지는 표본 결과를 보고 정한다.

    margin_cutoff: 모집단 세전이익률 하위 10% 경계값(외부에서 계산해 전달).
    """
    margin = None
    if pretax is not None and revenue not in (None, 0):
        margin = pretax / revenue
    ratio = impact_ratio_pct(adverse, pretax)
    return {
        "margin_below_1pct": None if margin is None else (0 < margin < 0.01),
        "ratio_over_100pct": None if ratio is None else ratio > 100.0,
        "margin_bottom_decile": None if margin is None or margin_cutoff is None else margin <= margin_cutoff,
    }


def comparison_group(
    *,
    currency: str,
    shock_pct: float | None,
    tax_basis: str,
    impact_target: str,
    fs_scope: str,
    versions_match: bool,
    rate_base_currency: str = "KRW",
) -> tuple[str, list[str]]:
    """기본 비교군 여부와, 벗어난 사유를 돌려준다. 환산하거나 섞지 않는다."""
    reasons: list[str] = []
    if currency != BASE_CURRENCY:
        reasons.append(f"통화 {currency}")
    if shock_pct is None:
        reasons.append("충격률 미확인")
    elif abs(shock_pct - BASE_SHOCK_PCT) > 1e-9:
        reasons.append(f"충격률 {shock_pct:g}%")
    if tax_basis != "세전":
        reasons.append(f"세금 기준 {tax_basis}")
    if impact_target != "당기손익":
        reasons.append(f"영향 대상 {impact_target}")
    if fs_scope != "연결":
        reasons.append(f"회계범위 {fs_scope}")
    if rate_base_currency != "KRW":
        reasons.append(f"기준통화 {rate_base_currency}")
    if not versions_match:
        reasons.append("접수번호 버전불일치")
    return ("기본비교군" if not reasons else "별도구분", reasons)
