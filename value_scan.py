# -*- coding: utf-8 -*-
"""
INTERS 가치투자 트래커: 자동 갱신 실행 파일 (GitHub Actions가 매일 실행)

1) 재무 데이터 전체 스캔: 마지막 스캔이 6일 넘게 지났거나 FULL_SCAN=true일 때만 (주 1회)
2) 종목 상세(Yahoo, YAHOO_DETAIL=true일 때만): 매일 오래된 순서로 최대 DETAIL_DAILY개 종목을 새로 받음 → 약 일주일이면 한 바퀴
3) SEC 공시 목록(예비본): 매일 오래된 순서로 최대 FILINGS_DAILY개. 웹페이지가 SEC에서 바로 받지 못할 때만 씀

    python value_scan.py state      # state 폴더에 결과 저장

결과 파일
    state/value.json            전체 종목 지표 (재무는 주 1회, 주가는 매일)
    state/history/<티커>.json    최근 10년 EPS·ROE·주식 수
    state/universe.json         마지막으로 받은 Nasdaq 종목 목록 (Nasdaq이 막힌 날 이어 씀)
    state/records.json          관점별 충족 종목과 시장 PER 기록 (주 1회)
    state/detail/<티커>.json     종목 상세
    state/detail_index.json     종목별 상세 갱신일
    state/filings/<티커>.json    SEC 공시 목록 예비본
    state/filings_index.json    종목별 공시 목록 갱신일
"""

import datetime as dt
import json
import os
import shutil
import sys
import time
from pathlib import Path

import guru
import sec_data as sd
import sec_filings as sf
import yahoo_detail as yd

# Yahoo 애널리스트·내부자 자료. 웹페이지와 data 브랜치가 모두 공개라서 기본으로 받지 않습니다. 켜려면 pages.yml에서 "true"로.
YAHOO_DETAIL = os.environ.get("YAHOO_DETAIL", "").lower() == "true"
DETAIL_DAILY = int(os.environ.get("DETAIL_DAILY", "600"))      # 하루에 새로 받을 종목 수
DETAIL_MINUTES = float(os.environ.get("DETAIL_MINUTES", "50"))  # 상세 수집에 쓸 최대 시간(분)
FILINGS_DAILY = int(os.environ.get("FILINGS_DAILY", "1500"))      # 하루에 새로 받을 공시 목록 수
FILINGS_MINUTES = float(os.environ.get("FILINGS_MINUTES", "20"))  # 공시 목록 수집에 쓸 최대 시간(분)
FULL_EVERY_DAYS = 6


def log(msg):
    print(msg, flush=True)


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def full_scan_due(main):
    if os.environ.get("FULL_SCAN", "").lower() == "true":
        return True
    data = read_json(main)
    if not data:
        return True
    if data["meta"].get("source") == "fallback":   # 섹터가 빈 대체 자료면 다음 날 바로 다시 시도
        return True
    age_days = (time.time() - data["meta"]["timestamp"]) / 86400
    return age_days >= FULL_EVERY_DAYS or "efficiency" not in data["cols"]   # 옛 형식이면 새로 스캔


def run_full_scan(main):
    problem = sd.sec_user_agent_problem()
    if problem:
        log(f"주의: {problem} 기본 연락처로 진행합니다.")
    last = [0.0]

    def progress(frac, msg):
        if frac - last[0] >= 0.02 or frac >= 1.0:
            log(f"[{frac * 100:5.1f}%] {msg}")
            last[0] = frac

    started = time.time()
    df, meta = sd.run_scan(progress, universe_path=str(main.parent / "universe.json"))
    write_json(main, sd.export_payload(df, meta))
    history = main.parent / "history"
    alive = set(df["ticker"])
    for old in history.glob("*.json"):
        if old.stem not in alive:
            old.unlink()
    for t, h in zip(df["ticker"], df["history"]):
        write_json(history / f"{t}.json", sd._clean(h))
    save_record(main.parent / "records.json", df, meta)
    log(f"재무 스캔 완료: {meta['evaluated']:,}개 종목, {(time.time() - started) / 60:.1f}분 "
        f"(종목 목록 출처: {meta['source']})")


def save_record(path, df, meta):
    """관점별 충족 종목과 시장 PER을 매주 한 줄씩 쌓음."""
    records = read_json(path, []) or []
    row = guru.snapshot(df, meta["market"], sd.quote("SPY"))
    records = [r for r in records if r["date"] != row["date"]] + [row]
    write_json(path, records)


def refresh_prices(main):
    data = read_json(main)
    if not data or "guru" not in data["cols"]:
        return
    df, meta = sd.refresh_prices(data, str(main.parent / "universe.json"))
    write_json(main, sd.export_payload(df, meta))
    log(f"주가 갱신 완료: {len(df):,}개 종목")


def refresh_details(state, main):
    data = read_json(main)
    if not data:
        log("재무 데이터가 없어 종목 상세 수집을 건너뜁니다.")
        return
    cols = data["cols"]
    ti, mi = cols.index("ticker"), cols.index("market_cap")
    tickers = [r[ti] for r in sorted(data["rows"], key=lambda r: -(r[mi] or 0))]   # 시총 큰 순
    index_path = state / "detail_index.json"
    index = read_json(index_path, {}) or {}
    detail_dir = state / "detail"
    detail_dir.mkdir(parents=True, exist_ok=True)

    # 상장폐지 등으로 빠진 종목 정리
    alive = set(tickers)
    for t in list(index):
        if t not in alive:
            index.pop(t, None)
            (detail_dir / f"{t}.json").unlink(missing_ok=True)

    # 한 번도 안 받은 종목(시총 큰 순) → 오래된 순
    rank = {t: i for i, t in enumerate(tickers)}
    order = sorted(tickers, key=lambda t: (index.get(t, ""), rank[t]))
    todo = order[:DETAIL_DAILY]
    log(f"종목 상세 수집: 오늘 {len(todo)}개 (전체 {len(tickers):,}개 중 받아 둔 종목 {len(index):,}개)")

    started, ok, fails_in_row = time.time(), 0, 0
    for k, t in enumerate(todo, start=1):
        if (time.time() - started) / 60 > DETAIL_MINUTES:
            log(f"시간 제한으로 {k - 1}개에서 멈춤. 남은 종목은 내일 이어서 받습니다.")
            break
        d = yd.fetch_detail(t)
        if d is None:
            fails_in_row += 1
            if fails_in_row >= 25:
                log("연속 실패가 많아 Yahoo가 요청을 막은 것으로 보입니다. 내일 이어서 받습니다.")
                break
        else:
            fails_in_row = 0
            write_json(detail_dir / f"{t}.json", d)
            index[t] = d["fetched"]
            ok += 1
        if k % 50 == 0:
            log(f"  {k}/{len(todo)} 처리, 성공 {ok}")
            write_json(index_path, index)   # 중간 저장
        time.sleep(0.4)

    write_json(index_path, index)
    log(f"종목 상세 수집 끝: 성공 {ok}개, 받아 둔 종목 {len(index):,}/{len(tickers):,}")


def drop_details(state):
    """상세 자료를 공개하지 않을 때 예전에 받아 둔 파일도 지움."""
    shutil.rmtree(state / "detail", ignore_errors=True)
    (state / "detail_index.json").unlink(missing_ok=True)


def mark_detail(main):
    """웹페이지가 애널리스트·내부자 화면을 보일지 알 수 있게 표시."""
    data = read_json(main)
    if data and data["meta"].get("yahoo_detail") != YAHOO_DETAIL:
        data["meta"]["yahoo_detail"] = YAHOO_DETAIL
        write_json(main, data)


def refresh_filings(state, main):
    data = read_json(main)
    if not data:
        return
    cols = data["cols"]
    ti, ci = cols.index("ticker"), cols.index("cik")
    ciks = {r[ti]: r[ci] for r in data["rows"]}
    index_path = state / "filings_index.json"
    index = read_json(index_path, {}) or {}
    filings_dir = state / "filings"
    for t in list(index):
        if t not in ciks:
            index.pop(t, None)
            (filings_dir / f"{t}.json").unlink(missing_ok=True)

    todo = sorted(ciks, key=lambda t: index.get(t, ""))[:FILINGS_DAILY]
    client = sd.SecClient(sd.sec_user_agent())
    started, ok, fails_in_row = time.time(), 0, 0
    for k, t in enumerate(todo, start=1):
        if (time.time() - started) / 60 > FILINGS_MINUTES:
            log(f"시간 제한으로 공시 목록은 {k - 1}개에서 멈춤. 남은 종목은 내일 이어서 받습니다.")
            break
        try:
            d = sf.fetch_filings(client, ciks[t])
        except Exception:
            d = None
        if d is None:
            fails_in_row += 1
            if fails_in_row >= 25:
                log("연속 실패가 많아 공시 목록 수집을 멈춥니다. 내일 이어서 받습니다.")
                break
            continue
        fails_in_row = 0
        write_json(filings_dir / f"{t}.json", d)
        index[t] = d["fetched"]
        ok += 1
    write_json(index_path, index)
    log(f"SEC 공시 목록 수집 끝: 성공 {ok}개, 받아 둔 종목 {len(index):,}/{len(ciks):,}")


def main():
    state = Path(sys.argv[1] if len(sys.argv) > 1 else "state")
    main_path = state / "value.json"
    if full_scan_due(main_path):
        run_full_scan(main_path)
    else:
        log("재무 데이터가 최신이라 주가만 새로 받습니다.")
        try:
            refresh_prices(main_path)
        except Exception as e:   # 주가 갱신이 실패하면 지난 값을 그대로 공개
            log(f"주가 갱신 실패(지난 값 유지): {type(e).__name__}: {e}")
    mark_detail(main_path)
    try:
        if YAHOO_DETAIL:
            refresh_details(state, main_path)
        else:
            drop_details(state)
    except Exception as e:   # 상세 수집 실패는 재무 결과 공개를 막지 않음
        log(f"종목 상세 수집 중 오류(무시하고 진행): {type(e).__name__}: {e}")
    try:
        refresh_filings(state, main_path)
    except Exception as e:   # 공시 목록은 예비본이라 실패해도 나머지 결과를 공개
        log(f"공시 목록 수집 중 오류(무시하고 진행): {type(e).__name__}: {e}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"스캔 실패: {type(e).__name__}: {e}")
        sys.exit(1)
