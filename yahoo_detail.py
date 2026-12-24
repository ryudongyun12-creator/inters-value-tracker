# -*- coding: utf-8 -*-
"""
INTERS 가치투자 트래커: 종목 상세 데이터 (Yahoo Finance)

어닝 서프라이즈, EPS 추정치 변화, 목표주가, 증권사 투자의견 변경, 내부자 매수, 기관·경영진 지분.
매일 일부 종목씩 나눠 받아 일주일 정도면 전체가 한 바퀴 돕니다 (value_scan.py).
Yahoo 응답 형식은 수시로 바뀌므로 항목마다 실패해도 나머지는 저장합니다.
"""

import datetime as dt
import math

import pandas as pd

PERIOD_KO = {"0q": "이번 분기", "+1q": "다음 분기", "0y": "올해", "+1y": "내년"}
ACTION_KO = {"up": "상향", "down": "하향", "init": "신규", "main": "유지", "reit": "재확인"}
PT_ACTION_KO = {"raises": "목표가 상향", "lowers": "목표가 하향", "maintains": "목표가 유지",
                "announces": "목표가 신규", "sets": "목표가 신규"}


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def _n(x, digits=5):
    """JSON에 넣을 숫자 (NaN·무한대는 null)."""
    try:
        x = float(x)
    except Exception:
        return None
    if not math.isfinite(x):
        return None
    return float(f"{x:.{digits}g}")


def _s(x):
    if x is None:
        return ""
    try:
        if pd.isna(x):
            return ""
    except Exception:
        pass
    return str(x)


def _col(df, *names):
    if df is None:
        return None
    lookup = {str(c).lower().replace(" ", ""): c for c in df.columns}
    for n in names:
        c = lookup.get(n.lower().replace(" ", ""))
        if c is not None:
            return c
    return None


def _naive(idx):
    idx = pd.to_datetime(idx, errors="coerce")
    try:
        return idx.tz_localize(None)
    except (TypeError, AttributeError):
        try:
            return idx.tz_convert(None)
        except Exception:
            return idx


def earnings_rows(t):
    """[[발표일, 예상 EPS, 실제 EPS, 서프라이즈(%)], ...] 최근 8개"""
    df = t.get_earnings_dates(limit=12)
    if df is None or df.empty:
        return None
    est, rep, sur = _col(df, "EPS Estimate"), _col(df, "Reported EPS"), _col(df, "Surprise(%)")
    if rep is None:
        return None
    df = df[df[rep].notna()].copy()
    df.index = _naive(df.index)
    df = df.sort_index(ascending=False).head(8)
    return [[d.strftime("%Y-%m-%d"), _n(r[est]) if est else None, _n(r[rep]), _n(r[sur]) if sur else None]
            for d, r in df.iterrows()]


def estimate_rows(t):
    """([[기간, 현재 추정 EPS, 30일 전 대비(%), 60일, 90일, 30일 상향 수, 30일 하향 수], ...], 상향 점수)"""
    trend = t.eps_trend
    if trend is None or trend.empty:
        return None, None
    cur = _col(trend, "current")
    rev = _safe(lambda: t.eps_revisions)
    up = _col(rev, "upLast30days") if rev is not None else None
    down = _col(rev, "downLast30days") if rev is not None else None
    rows, score = [], 0
    for period, label in PERIOD_KO.items():
        if period not in trend.index or cur is None:
            continue
        r = trend.loc[period]
        now = _n(r[cur])
        row = [label, now]
        for days in (30, 60, 90):
            c = _col(trend, f"{days}daysAgo")
            past = _n(r[c]) if c is not None else None
            row.append(_n((now / past - 1) * 100, 4) if (now is not None and past and past > 0) else None)
        c30 = _col(trend, "30daysAgo")
        past30 = _n(r[c30]) if c30 is not None else None
        if now is not None and past30 is not None:
            weight = 2 if period.endswith("y") else 1   # 미너비니: 연간 추정치 상향이 더 중요
            score += weight * (1 if now > past30 else (-1 if now < past30 else 0))
        if rev is not None and period in rev.index:
            row += [_n(rev.loc[period, up]) if up else None, _n(rev.loc[period, down]) if down else None]
        else:
            row += [None, None]
        rows.append(row)
    return rows, score


def rating_rows(t, days=365, limit=20):
    """[[날짜, 증권사, 의견 변경, 이전 의견, 현재 의견, 목표가 변경, 이전 목표가, 현재 목표가], ...]"""
    df = t.upgrades_downgrades
    if df is None or df.empty:
        return []
    df = df.copy()
    df.index = _naive(df.index)
    df = df[df.index >= pd.Timestamp.today() - pd.Timedelta(days=days)].sort_index(ascending=False).head(limit)
    firm, to_g, from_g, act = (_col(df, "Firm"), _col(df, "ToGrade"), _col(df, "FromGrade"), _col(df, "Action"))
    pta, cur_pt, prior_pt = (_col(df, "priceTargetAction"), _col(df, "currentPriceTarget"),
                             _col(df, "priorPriceTarget"))
    out = []
    for d, r in df.iterrows():
        a = _s(r[act]).lower() if act else ""
        p = _s(r[pta]).lower() if pta else ""
        prior = _n(r[prior_pt]) if prior_pt else None
        current = _n(r[cur_pt]) if cur_pt else None
        out.append([d.strftime("%Y-%m-%d"), _s(r[firm]) if firm else "", ACTION_KO.get(a, a),
                    _s(r[from_g]) if from_g else "", _s(r[to_g]) if to_g else "",
                    PT_ACTION_KO.get(p, p), prior or None, current or None])
    return out


def insider_summary(t, days=180, limit=15):
    df = t.insider_transactions
    if df is None or df.empty:
        return {"buyers": 0, "buy_count": 0, "rows": []}
    date_c = _col(df, "Start Date", "Date")
    text_c, trans_c = _col(df, "Text"), _col(df, "Transaction")
    who_c, pos_c = _col(df, "Insider"), _col(df, "Position")
    sh_c, val_c = _col(df, "Shares"), _col(df, "Value")
    d = df.copy()
    d["_date"] = pd.to_datetime(d[date_c], errors="coerce") if date_c else pd.NaT
    d = d[d["_date"] >= pd.Timestamp.today() - pd.Timedelta(days=days)]
    desc = (d[text_c].astype(str) if text_c else "") + " " + (d[trans_c].astype(str) if trans_c else "")
    buys = d[desc.str.contains("purchase|buy", case=False, regex=True)].sort_values("_date", ascending=False)
    rows = [[r["_date"].strftime("%Y-%m-%d"), _s(r[who_c]) if who_c else "", _s(r[pos_c]) if pos_c else "",
             _n(r[sh_c]) if sh_c else None, _n(r[val_c]) if val_c else None]
            for _, r in buys.head(limit).iterrows()]
    return {"buyers": int(buys[who_c].nunique()) if who_c and len(buys) else 0,
            "buy_count": int(len(buys)), "rows": rows}


def fetch_detail(ticker):
    """한 종목의 상세 데이터. 받아 온 항목이 하나도 없으면 None (요청이 막혔을 가능성)."""
    import yfinance as yf

    t = _safe(lambda: yf.Ticker(ticker))
    if t is None:
        return None
    info = _safe(lambda: t.get_info()) or {}
    est = _safe(lambda: estimate_rows(t)) or (None, None)
    targets = _safe(lambda: t.analyst_price_targets) or {}
    out = {
        "fetched": dt.date.today().isoformat(),
        "earnings": _safe(lambda: earnings_rows(t)),
        "estimates": est[0],
        "estimate_score": est[1],
        "targets": {k: _n(targets.get(k)) for k in ("mean", "high", "low")} if isinstance(targets, dict) else {},
        "ratings": _safe(lambda: rating_rows(t)),
        "insiders": _safe(lambda: insider_summary(t)),
        "inst_pct": _n(info.get("heldPercentInstitutions")),
        "insider_pct": _n(info.get("heldPercentInsiders")),
        "analysts": _n(info.get("numberOfAnalystOpinions")),
    }
    got = [out["earnings"], out["estimates"], out["ratings"], out["insiders"], info or None]
    return out if any(x for x in got) else None
