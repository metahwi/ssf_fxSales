from fxpoc import metrics as m


def test_adverse_impact_takes_loss_side():
    assert m.adverse_impact(500.0, -500.0) == 500.0   # 하락 시 손실
    assert m.adverse_impact(-300.0, 300.0) == 300.0   # 상승 시 손실
    assert m.adverse_direction(500.0, -500.0) == "down"
    assert m.adverse_direction(-300.0, 300.0) == "up"


def test_adverse_impact_no_loss_scenario_is_zero_not_none():
    assert m.adverse_impact(100.0, 50.0) == 0.0
    assert m.adverse_direction(100.0, 50.0) == "none"


def test_adverse_impact_missing_is_none_not_zero():
    assert m.adverse_impact(None, None) is None
    assert m.adverse_direction(None, None) is None
    assert m.adverse_impact(None, -40.0) == 40.0
    assert m.adverse_impact(25.0, None) is None       # 이익 방향만 공시: 손실 규모를 알 수 없음


def test_ratio_only_for_positive_profit():
    assert m.impact_ratio_pct(50.0, 1000.0) == 5.0
    assert m.impact_ratio_pct(50.0, 0.0) is None
    assert m.impact_ratio_pct(50.0, -10.0) is None
    assert m.impact_ratio_pct(None, 1000.0) is None
    assert m.impact_ratio_pct(50.0, None) is None


def test_profit_state():
    assert m.profit_state(None) == "미확인"
    assert m.profit_state(-1.0) == "적자"
    assert m.profit_state(0.0) == "0"
    assert m.profit_state(1.0) == "흑자"


def test_thin_profit_flags():
    flags = m.thin_profit_flags(pretax=5.0, revenue=1000.0, adverse=20.0, margin_cutoff=0.01)
    assert flags == {"margin_below_1pct": True, "ratio_over_100pct": True, "margin_bottom_decile": True}
    flags = m.thin_profit_flags(pretax=None, revenue=1000.0, adverse=20.0)
    assert flags == {"margin_below_1pct": None, "ratio_over_100pct": None, "margin_bottom_decile": None}


def _group(**kw):
    base = dict(currency="USD", shock_pct=10.0, tax_basis="세전", impact_target="당기손익",
                fs_scope="연결", versions_match=True)
    base.update(kw)
    return m.comparison_group(**base)


def test_comparison_group_base():
    assert _group() == ("기본비교군", [])


def test_comparison_group_separates_without_converting():
    assert _group(shock_pct=5.0)[0] == "별도구분"
    assert _group(tax_basis="세후")[0] == "별도구분"
    assert _group(tax_basis="미확인")[0] == "별도구분"
    assert _group(impact_target="기타포괄손익")[0] == "별도구분"
    assert _group(fs_scope="별도")[0] == "별도구분"
    assert _group(versions_match=False)[0] == "별도구분"
    assert _group(currency="EUR")[0] == "별도구분"
    assert _group(rate_base_currency="USD")[0] == "별도구분"
    label, reasons = _group(shock_pct=None, fs_scope="별도")
    assert label == "별도구분" and len(reasons) == 2
