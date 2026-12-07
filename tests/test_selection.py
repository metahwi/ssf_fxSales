import copy

import pytest

from fxpoc import revenue, sampling, universe

CFG = {
    "confirmed": True, "seed": 1, "total": 10, "fiscal_month": 12,
    "listed_on_or_before": "2024-12-31",
    "allocation": {"manufacturing": 6, "trade_logistics": 2, "other_nonfinancial": 2},
    "size": {"large_top_share": 0.10, "large_max_total": 2, "mid_band_low": 0.30, "mid_band_high": 0.90},
    "market": {"kospi": ["유가"], "kosdaq": ["코스닥"], "konex": ["코넥스"]},
    "industry": {"manufacturing": ["제조업"], "trade_logistics": ["도매업", "운송업"]},
    "exclude": {
        "financial_industry": ["금융", "보험"], "holding_industry": ["기타 금융업"],
        "holding_name": ["홀딩스", "지주"], "spac_name": ["스팩"], "spac_product": ["기업인수합병"],
        "vehicle_name": ["리츠"], "vehicle_industry": ["부동산"], "domestic_regions": ["서울특별시", "경기도"],
    },
}


def kind_row(**kw):
    row = {"회사명": "가나다", "시장구분": "코스닥", "종목코드": "000001", "업종": "반도체 제조업",
           "주요제품": "부품", "상장일": "2010-01-01", "결산월": "12월", "지역": "경기도"}
    row.update(kw)
    return row


def test_classify_eligible_manufacturer():
    out = universe.classify(kind_row(), CFG)
    assert out["eligible"] == "Y" and out["industry_group"] == "manufacturing" and out["market"] == "KOSDAQ"


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"회사명": "가나다스팩12호", "업종": "금융 지원 서비스업"}, "OUT_SPAC"),
        ({"업종": "보험업"}, "OUT_FINANCIAL"),
        ({"회사명": "가나다홀딩스", "업종": "기타 금융업"}, "OUT_HOLDING"),
        ({"결산월": "3월"}, "OUT_FISCAL_MONTH"),
        ({"상장일": "2025-06-01"}, "OUT_LISTED_AFTER_CUTOFF"),
        ({"지역": "케이맨 제도"}, "OUT_FOREIGN"),
        ({"시장구분": "코넥스"}, "OUT_KONEX"),
        ({"회사명": "가나다리츠", "업종": "부동산 임대 및 공급업"}, "OUT_INVESTMENT_VEHICLE"),
    ],
)
def test_classify_exclusions(change, reason):
    out = universe.classify(kind_row(**change), CFG)
    assert out["eligible"] == "N" and reason in out["exclusion_reasons"].split(";")


def test_parse_amount_never_fills_zero():
    assert revenue.parse_amount("1,234,567") == 1234567
    assert revenue.parse_amount("-1,000") == -1000
    assert revenue.parse_amount("") is None
    assert revenue.parse_amount("-") is None
    assert revenue.parse_amount(None) is None


def test_largest_remainder_sums_to_total():
    alloc = sampling.largest_remainder(70, {"KOSPI": 300.0, "KOSDAQ": 700.0})
    assert alloc == {"KOSPI": 21, "KOSDAQ": 49}
    assert sum(sampling.largest_remainder(7, {"a": 1.0, "b": 1.0, "c": 1.0}).values()) == 7


def make_pool():
    pool, i = [], 0
    for group in sampling.GROUPS:
        for market in sampling.MARKETS:
            for _ in range(40):
                i += 1
                pool.append({"stock_code": f"{i:06d}", "industry_group": group, "market": market,
                             "revenue": str(i * 1_000_000_000)})
    return pool


def test_select_is_reproducible_and_respects_limits():
    first, log1 = sampling.select(make_pool(), copy.deepcopy(CFG))
    second, _ = sampling.select(make_pool(), copy.deepcopy(CFG))
    assert [r["stock_code"] for r in first] == [r["stock_code"] for r in second]
    assert len(first) == 10 and log1["selected"] == 10
    assert len({r["stock_code"] for r in first}) == 10
    assert sum(1 for r in first if r["size_band"] == "large") <= 2
    assert all(r["size_band"] in ("large", "mid") for r in first)
    by_group = {g: sum(1 for r in first if r["industry_group"] == g) for g in sampling.GROUPS}
    assert by_group == {"manufacturing": 6, "trade_logistics": 2, "other_nonfinancial": 2}


def test_select_requires_confirmed_config():
    cfg = copy.deepcopy(CFG)
    cfg["confirmed"] = False
    with pytest.raises(RuntimeError):
        sampling.select(make_pool(), cfg)


def test_vehicle_needs_name_and_industry_and_blank_region_is_kept():
    out = universe.classify(kind_row(회사명="블리츠웨이엔터테인먼트"), CFG)
    assert out["eligible"] == "Y"
    out = universe.classify(kind_row(지역=""), CFG)
    assert out["eligible"] == "Y" and out["region_unknown"] == "Y"
