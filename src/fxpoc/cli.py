"""일회성 CLI.  python -m fxpoc <단계>

  check-key   DART 인증키와 연결 확인(키 값은 출력하지 않는다)
  universe    KIND 목록 다운로드 -> 모집단·제외 사유 -> DART 고유번호·매출 부착 -> 분포 요약
  select      층화 추출로 100개사 확정
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import logging
import sys
import tomllib

import copy

from . import filings, final, packets, paths, revenue, review, sampling, targets, universe, validate
from .dart_client import DartClient

UNIVERSE_CSV = paths.TABLES / "universe.csv"
SELECTED_CSV = paths.TABLES / "selected_100.csv"
SELECTION_LOG = paths.TABLES / "selection_log.json"
STATUS_CSV = paths.TABLES / "status.csv"
PILOT_N = 15


def load_cfg() -> dict:
    with (paths.CONFIG / "selection.toml").open("rb") as f:
        return tomllib.load(f)


def cmd_check_key(_args) -> int:
    client = DartClient()
    body = client.get_json("company", {"corp_code": "00126380"}, use_cache=False)
    print(f"DART 연결 정상: {body.get('corp_name')} (status {body.get('status')})")
    return 0


def cmd_universe(args) -> int:
    cfg = load_cfg()
    kind_path = universe.download_kind(args.as_of)
    rows = universe.build_universe(kind_path, cfg)
    client = DartClient()
    universe.attach_corp_codes(rows, client.corp_codes())
    eligible = [r for r in rows if r["eligible"] == "Y"]
    rev = revenue.fetch_revenue(client, [r["corp_code"] for r in eligible], cfg["business_year"])
    for r in eligible:
        if r["corp_code"] not in rev:
            info = revenue.fetch_revenue_fallback(client, r["corp_code"], cfg["business_year"])
            if info:
                rev[r["corp_code"]] = info
    for r in rows:
        info = rev.get(r.get("corp_code", ""), {})
        r["revenue"] = info.get("revenue", "")
        r["revenue_scope"] = info.get("revenue_scope", "")
        r["revenue_rcept_no"] = info.get("revenue_rcept_no", "")
        r["revenue_source"] = info.get("revenue_source", "")
        if r["eligible"] == "Y" and r["revenue"] == "":
            r["eligible"] = "N"
            r["exclusion_reasons"] = "OUT_NO_REVENUE_DATA"
    paths.write_csv(UNIVERSE_CSV, rows)

    print(f"KIND 원본: {kind_path.name} (sha256 {paths.sha256_file(kind_path)[:12]})")
    print(f"전체 {len(rows)}개, 적격 {sum(1 for r in rows if r['eligible'] == 'Y')}개, DART 실제 호출 {client.calls}건")
    reasons = collections.Counter()
    for r in rows:
        for code in filter(None, r["exclusion_reasons"].split(";")):
            reasons[code] += 1
    print("제외 사유(중복 집계):")
    for code, n in reasons.most_common():
        print(f"  {code}: {n}")
    pool = [r for r in rows if r["eligible"] == "Y"]
    print("적격 모집단 분포(업종그룹 x 시장):")
    for key, n in sorted(collections.Counter((r["industry_group"], r["market"]) for r in pool).items()):
        print(f"  {key[0]} / {key[1]}: {n}")
    revs = sorted(int(r["revenue"]) for r in pool)
    if revs:
        print("연결 매출 분위(억원):")
        for q in (0.1, 0.3, 0.5, 0.7, 0.9, 0.95):
            print(f"  {int(q * 100)}%: {revs[min(len(revs) - 1, int(q * len(revs)))] / 1e8:,.0f}")
    multi = sum(1 for r in rows if int(r.get("dart_match_count") or 0) > 1)
    if multi:
        print(f"주의: 같은 종목코드에 DART 고유번호가 여럿인 기업 {multi}개(dart_match_count 열 확인)")
    return 0


def cmd_select_add(n: int, allocation: str | None = None, kosdaq_share: float | None = None) -> int:
    """기존 선정분은 그대로 두고, 남은 모집단에서 같은 층화 규칙으로 n개를 더 뽑아 덧붙인다.

    allocation: '제조,도소매운수,기타' 비중(예: '90,10,0'). 없으면 설정 파일의 비중.
    kosdaq_share: 코스닥 비중(0~1). 없으면 모집단 비례.
    """
    cfg = load_cfg()
    existing = paths.read_csv(SELECTED_CSV)
    have = {r["stock_code"] for r in existing}
    rounds = [int(r.get("selection_round") or 0) for r in existing if (r.get("selection_round") or "0").isdigit()]
    rnd = max(rounds, default=0) + 1
    pool = [r for r in paths.read_csv(UNIVERSE_CSV) if r["eligible"] == "Y" and r["stock_code"] not in have]
    add_cfg = copy.deepcopy(cfg)
    add_cfg["total"] = n
    weights = [float(x) for x in allocation.split(",")] if allocation else [float(cfg["allocation"][g]) for g in sampling.GROUPS]
    if len(weights) != len(sampling.GROUPS):
        raise ValueError("--allocation 은 '제조,도소매운수,기타' 세 값이어야 합니다.")
    add_cfg["allocation"] = sampling.largest_remainder(n, dict(zip(sampling.GROUPS, weights)))
    if kosdaq_share is not None:
        add_cfg["market_share"] = {"KOSPI": 1.0 - kosdaq_share, "KOSDAQ": kosdaq_share}
    add_cfg["size"]["large_max_total"] = round(n * cfg["size"]["large_max_total"] / cfg["total"])
    add_cfg["seed"] = f"{cfg['seed']}-add{rnd}"
    added, log = sampling.select(pool, add_cfg)
    for r in added:
        r["selection_round"] = str(rnd)
    for s in log["strata"]:
        print(f"  {s['group']} / {s['market']}: 배정 {s['allocated']}, 대형 {s['picked_large']}, 중간 {s['picked_mid']}, 미충원 {s['unfilled']}")
    for r in existing:
        r.setdefault("selection_round", "0")
    paths.write_csv(SELECTED_CSV, existing + added)
    log.update({"allocation": add_cfg["allocation"], "market_share": add_cfg.get("market_share", "모집단 비례")})
    log.update({"round": rnd, "run_at": dt.datetime.now().isoformat(timespec="seconds"),
                "config_sha256": paths.sha256_file(paths.CONFIG / "selection.toml"),
                "universe_sha256": paths.sha256_file(UNIVERSE_CSV), "note": "규모 대역은 남은 모집단 기준으로 다시 계산됨"})
    paths.write_json(paths.TABLES / f"selection_log_add{rnd}.json", log)
    print(f"추가 {len(added)}개(요청 {n}), 누계 {len(existing) + len(added)}개, 추가 차수 {rnd}")
    return 0 if len(added) == n else 1


def cmd_select(args) -> int:
    if args.add:
        return cmd_select_add(args.add, args.allocation, args.kosdaq_share)
    if SELECTED_CSV.exists() and not args.force:
        print("이미 선정 파일이 있습니다. 더 뽑으려면 --add N, 처음부터 다시 뽑으려면 --force 를 쓰세요.")
        return 1
    cfg = load_cfg()
    rows = paths.read_csv(UNIVERSE_CSV)
    pool = [r for r in rows if r["eligible"] == "Y"]
    selected, log = sampling.select(pool, cfg)
    log.update(
        {
            "run_at": dt.datetime.now().isoformat(timespec="seconds"),
            "config_sha256": paths.sha256_file(paths.CONFIG / "selection.toml"),
            "universe_sha256": paths.sha256_file(UNIVERSE_CSV),
        }
    )
    paths.write_csv(SELECTED_CSV, selected)
    paths.write_json(SELECTION_LOG, log)
    print(f"선정 {log['selected']} / 목표 {log['target']}")
    for s in log["strata"]:
        print(f"  {s['group']} / {s['market']}: 배정 {s['allocated']}, 대형 {s['picked_large']}, 중간 {s['picked_mid']}, 미충원 {s['unfilled']}")
    return 0 if log["selected"] == log["target"] else 1


def cmd_collect(args) -> int:
    """공시 식별 -> 재무 API -> 원문 ZIP. 성공한 건은 캐시에서 읽으므로 재실행해도 다시 받지 않는다."""
    cfg = load_cfg()
    selected = targets.load()
    # 검증 표본은 최초 추출분에서만 정한다(나중에 회사를 늘려도 표본이 바뀌지 않게)
    first_round = [r for r in selected if r.get("selection_round") in ("", "0", None)]
    pilot_codes = {r["stock_code"] for r in filings.pick_pilot(first_round, PILOT_N, cfg["seed"])}
    to_collect = [r for r in selected if r["stock_code"] in pilot_codes] if args.pilot else selected
    client = DartClient()
    year, out = cfg["business_year"], []
    for r in selected:
        row = {k: r.get(k, "") for k in ("stock_code", "corp_code", "corp_name", "market", "industry", "industry_group", "size_band", "stratum")}
        row["pilot"] = "Y" if r["stock_code"] in pilot_codes else ""
        if r in to_collect:
            row.update(filings.find_annual_report(client, r["corp_code"], year, args.as_of))
            row.update(filings.fetch_financials(client, r["corp_code"], year))
            if row.get("rcept_no"):
                docs = filings.collect_docs(client, row["chain_rcept_nos"].split(";"), row["rcept_no"])
                row["doc_status"] = "수집" if docs else "자료없음"
                row["doc_files"] = ";".join(f"{k}:{p.parent.name}/{p.name}" for k, p in sorted(docs.items()))
                row["versions_match"] = "Y" if row.get("fin_rcept_no") == row["rcept_no"] else "N"
                if docs:
                    meta = {"corp_name": r["corp_name"], "corp_code": r["corp_code"], "rcept_no": row["rcept_no"], "year": year}
                    text, info = packets.build_packet(meta, docs, row.get("fin_scope", ""))
                    row["packet_status"] = info["status"]
                    row["packet_chars"] = info.get("chars", "")
                    row["packet_sha256"] = info.get("sha256", "")
                    row["note_scope"] = info.get("note_scope", "")
                    row["note_source"] = info.get("note_source", "")
                    row["packet_hits"] = f"fx{info.get('fx_hits', 0)}/sens{info.get('sens_hits', 0)}/deriv{info.get('deriv_hits', 0)}"
                    stem = f"{r['corp_code']}_{row['rcept_no']}_p{packets.PACKET_VERSION}"
                    paths.write_json(paths.PACKETS / f"{stem}.meta.json", info)
                    if text:
                        (paths.ensure(paths.PACKETS) / f"{stem}.md").write_text(text, encoding="utf-8")
                        row["packet_file"] = f"{stem}.md"
            row["collect_status"] = "완료"
        else:
            row["collect_status"] = "대기"
        out.append(row)
    paths.write_csv(STATUS_CSV, out)
    done = [r for r in out if r["collect_status"] == "완료"]
    print(f"수집 대상 {len(done)}개, DART 실제 호출 {client.calls}건")
    for r in done:
        print(f"  {r['corp_name']} | {r['stratum']} | 공시 {r.get('filing_status')} 정정 {r.get('has_amendment', '-')}"
              f" | 재무 {r.get('fin_scope') or r.get('fin_status')} 버전일치 {r.get('versions_match', '-')}"
              f" | 원문 {r.get('doc_status', '-')} 첨부정정 {r.get('attachment_amended', '-')}"
              f" | 패킷 {r.get('packet_status', '-')} {r.get('packet_chars', '')}자 주석범위 {r.get('note_scope', '')} {r.get('packet_hits', '')}"
              f" | 매핑 {r.get('revenue_mapping')}/{r.get('operating_income_mapping')}/{r.get('pretax_income_mapping')}")
    return 0


def cmd_validate(args) -> int:
    packet, extract = validate.paths_for(args.stem, args.extract_version)
    if not extract.exists():
        print(f"추출 파일 없음: {extract}")
        return 2
    result = validate.validate(packet, extract)
    paths.write_json(extract.with_suffix(".validation.json"), result)
    print("검증 통과" if result["ok"] else "검증 실패", result.get("note_status", ""), result.get("counts", ""))
    for e in result["errors"]:
        print("  오류:", e)
    for w in result["warnings"]:
        print("  경고:", w)
    return 0 if result["ok"] else 1


def cmd_pilot_report(_args) -> int:
    rows = [r for r in paths.read_csv(STATUS_CSV) if r["pilot"] == "Y"]
    out = paths.OUT / "pilot_checklist.xlsx"
    summary = review.build_checklist(rows, out)
    fmt = lambda v: "" if v is None else (f"{v / 1e8:,.1f}억" if abs(v) >= 1e7 else f"{v:,.0f}")
    for r in summary:
        ratio = r.get("세전이익대비(%)")
        if r.get("통화") not in ("USD", "전통화합산", None) or r.get("영향대상") not in ("당기손익", None):
            continue  # 화면 요약은 USD·전통화합산의 당기손익 행만. 엑셀에는 전부 들어간다
        print(f"{r['회사명']} | {r.get('통화', '-')} {r.get('충격률(%)', '')}% {r.get('세금기준', '')} {r.get('주석범위', '')}"
              f" | 불리 {fmt(r.get('불리한영향금액(원)'))} {r.get('불리한방향', '')} | 세전이익 {fmt(r.get('세전이익(원)'))}"
              f" | 비율 {'' if ratio is None else f'{ratio:.1f}%'} | {r.get('비교군', '')} 비교가능 {r.get('비교가능', '-')} | {r.get('산출방식', '')} | {r.get('공시된관리방식', '')} | {r.get('비고', '')}")
    print(f"엑셀: {out}")
    return 0


def cmd_pending(args) -> int:
    """아직 현재 지침 버전으로 추출·검증되지 않은 패킷을 묶음으로 보여준다."""
    todo = []
    for r in paths.read_csv(STATUS_CSV):
        if not r.get("packet_file"):
            continue
        stem = r["packet_file"][:-3]
        if validate.latest_extract(stem) != validate.paths_for(stem)[1]:
            todo.append(stem)
    print(f"추출 대기 {len(todo)}건 (지침 버전 e{validate.EXTRACT_VERSION})")
    for i in range(0, len(todo), args.size):
        print(f"[묶음 {i // args.size + 1}]")
        for stem in todo[i : i + args.size]:
            print(stem)
    return 0


def cmd_excel(_args) -> int:
    out = paths.OUT / f"FX_검토후보_{len(paths.read_csv(STATUS_CSV))}개사.xlsx"
    info = final.build(out)
    for k, v in info.items():
        print(f"{k}: {v}")
    print(f"엑셀: {out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    paths.ensure(paths.LOGS)
    logging.basicConfig(
        filename=paths.LOGS / "fxpoc.log",
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    # httpx 는 요청 URL(인증키 포함)을 INFO 로 남기므로 끈다
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    parser = argparse.ArgumentParser(prog="fxpoc")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-key").set_defaults(func=cmd_check_key)
    p_uni = sub.add_parser("universe")
    p_uni.add_argument("--as-of", default=None, help="KIND 기준일(YYYY-MM-DD). 같은 날짜 파일이 있으면 재사용")
    p_uni.set_defaults(func=cmd_universe)
    p_sel = sub.add_parser("select")
    p_sel.add_argument("--add", type=int, default=0, help="기존 선정분을 유지하고 N개를 더 뽑는다")
    p_sel.add_argument("--allocation", default=None, help="--add 와 함께: 업종그룹 비중 '제조,도소매운수,기타' (예: 90,10,0)")
    p_sel.add_argument("--kosdaq-share", type=float, default=None, help="--add 와 함께: 코스닥 비중 0~1 (예: 0.8)")
    p_sel.add_argument("--force", action="store_true", help="기존 선정 파일을 덮어쓰고 처음부터 다시 뽑는다")
    p_sel.set_defaults(func=cmd_select)
    p_col = sub.add_parser("collect")
    p_col.add_argument("--pilot", action="store_true", help="검증 표본 15개만 수집")
    p_col.add_argument("--as-of", required=True, help="분석 기준일(YYYY-MM-DD). 이 날짜까지의 정정공시를 반영")
    p_col.set_defaults(func=cmd_collect)
    sub.add_parser("pilot-report").set_defaults(func=cmd_pilot_report)
    sub.add_parser("excel").set_defaults(func=cmd_excel)
    p_pen = sub.add_parser("pending")
    p_pen.add_argument("--size", type=int, default=5, help="묶음 크기")
    p_pen.set_defaults(func=cmd_pending)
    p_val = sub.add_parser("validate")
    p_val.add_argument("stem", help="패킷 파일명에서 .md 를 뺀 것")
    p_val.add_argument("--extract-version", default=validate.EXTRACT_VERSION)
    p_val.set_defaults(func=cmd_validate)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
