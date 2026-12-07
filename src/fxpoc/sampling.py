"""층화 추출: 업종그룹 x 시장, 중견 중심 + 대형 소수. 같은 입력이면 같은 결과가 나온다.

선정에는 KIND 속성과 매출 규모만 쓴다. 민감도 표 유무나 추출 용이성은 쓰지 않는다.
뽑은 뒤에는 교체하지 않는다.
"""
from __future__ import annotations

import random

GROUPS = ["manufacturing", "trade_logistics", "other_nonfinancial"]
MARKETS = ["KOSPI", "KOSDAQ"]


def largest_remainder(total: int, weights: dict[str, float]) -> dict[str, int]:
    """total 을 weights 비율로 정수 배분한다(최대잉여법, 동률은 키 순)."""
    s = sum(weights.values())
    if s <= 0:
        return {k: 0 for k in weights}
    exact = {k: total * w / s for k, w in weights.items()}
    alloc = {k: int(v) for k, v in exact.items()}
    left = total - sum(alloc.values())
    order = sorted(weights, key=lambda k: (-(exact[k] - alloc[k]), k))
    for k in order[:left]:
        alloc[k] += 1
    return alloc


def assign_size_band(pool: list[dict], cfg: dict) -> None:
    """매출 순위 백분위로 large / mid / small 을 붙인다(모집단 전체 기준)."""
    size = cfg["size"]
    ranked = sorted(pool, key=lambda r: (int(r["revenue"]), r["stock_code"]))
    n = len(ranked)
    for i, row in enumerate(ranked):
        pct = (i + 0.5) / n
        row["revenue_pct"] = round(pct, 4)
        if pct >= 1.0 - size["large_top_share"]:
            row["size_band"] = "large"
        elif pct >= size["mid_band_low"]:
            row["size_band"] = "mid"
        else:
            row["size_band"] = "small"


def _draw(rows: list[dict], k: int, seed_key: str) -> list[dict]:
    ordered = sorted(rows, key=lambda r: r["stock_code"])
    if k >= len(ordered):
        return ordered
    return random.Random(seed_key).sample(ordered, k)


def select(pool: list[dict], cfg: dict) -> tuple[list[dict], dict]:
    """pool: eligible 이고 revenue 가 있는 기업. (선정 목록, 로그) 를 돌려준다."""
    if not cfg.get("confirmed"):
        raise RuntimeError(
            "config/selection.toml 의 confirmed 가 false 입니다. "
            "모집단 분포(universe 단계 요약)를 보고 경계값을 확정한 뒤 true 로 바꾸세요."
        )
    alloc_cfg, size = cfg["allocation"], cfg["size"]
    if sum(alloc_cfg[g] for g in GROUPS) != cfg["total"]:
        raise ValueError("allocation 합계가 total 과 다릅니다.")
    assign_size_band(pool, cfg)
    seed = cfg["seed"]

    # 1) 그룹 배정 수를 시장별 모집단(대형+중간) 비례로 나눈다
    strata_n: dict[tuple[str, str], int] = {}
    for g in GROUPS:
        counts = {
            m: sum(1 for r in pool if r["industry_group"] == g and r["market"] == m and r["size_band"] != "small")
            for m in MARKETS
        }
        # market_share 가 있으면 모집단 비례 대신 지정한 시장 비중을 쓴다(추가 추출용)
        weights = cfg.get("market_share") or counts
        for m, n in largest_remainder(alloc_cfg[g], {m: float(weights[m]) for m in MARKETS}).items():
            strata_n[(g, m)] = n

    # 2) 대형 몫: 전체 large_max_total 을 층 배정 수 비례로 나누되 층의 대형 수를 넘지 않는다
    large_avail = {
        k: sum(1 for r in pool if (r["industry_group"], r["market"]) == k and r["size_band"] == "large")
        for k in strata_n
    }
    large_n = largest_remainder(
        size["large_max_total"], {f"{g}|{m}": float(n) for (g, m), n in strata_n.items()}
    )
    selected: list[dict] = []
    log_strata = []
    for (g, m), n in sorted(strata_n.items()):
        n_large = min(large_n[f"{g}|{m}"], large_avail[(g, m)], n)
        mids = [r for r in pool if (r["industry_group"], r["market"]) == (g, m) and r["size_band"] == "mid"]
        larges = [r for r in pool if (r["industry_group"], r["market"]) == (g, m) and r["size_band"] == "large"]
        n_mid = n - n_large
        shortfall = max(0, n_mid - len(mids))
        if shortfall:
            # 중간 대역이 모자라면 같은 층의 대형으로 채운다(기록 남김)
            n_mid -= shortfall
            n_large = min(len(larges), n_large + shortfall)
        picked = _draw(larges, n_large, f"{seed}|{g}|{m}|large") + _draw(mids, n_mid, f"{seed}|{g}|{m}|mid")
        for r in picked:
            r["stratum"] = f"{g}|{m}|{r['size_band']}"
        selected.extend(picked)
        log_strata.append(
            {
                "group": g, "market": m, "allocated": n,
                "population_large": len(larges), "population_mid": len(mids),
                "picked_large": sum(1 for r in picked if r["size_band"] == "large"),
                "picked_mid": sum(1 for r in picked if r["size_band"] == "mid"),
                "unfilled": n - len(picked),
            }
        )
    selected.sort(key=lambda r: (r["stratum"], r["stock_code"]))
    log = {"seed": seed, "selected": len(selected), "target": cfg["total"], "strata": log_strata}
    return selected, log
