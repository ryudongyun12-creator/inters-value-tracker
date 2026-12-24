# -*- coding: utf-8 -*-
"""
INTERS 가치투자 트래커: 액면분할 보정

SEC 자료는 기간마다 '마지막으로 제출된 값'을 줍니다. 분할 뒤 보고서에 다시 실리지 않은 옛 기간은 분할 전 EPS로
남아 있어서, 그대로 비교하면 성장률이 틀립니다. 순이익 ÷ EPS로 그 값이 어떤 주식 수를 기준으로 했는지 거꾸로 구하고,
실제 분할 기록(Yahoo)과 맞춰 지금 주식 수 기준으로 바꿉니다.
"""

import datetime as dt
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

JUMP = math.log(1.4)      # 주식 수가 이보다 크게 바뀌면 분할 기록을 확인
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def implied_shares(eps_rows, ni_rows, share_rows=()):
    """EPS 기간마다 그 값이 기준으로 삼은 주식 수. EPS가 너무 작으면 반올림 오차가 커서 공시 주식 수를 씀."""
    ni = {e: v for _, e, v in ni_rows}
    sh = {e: v for _, e, v in share_rows}
    out = []
    for _, e, v in eps_rows:
        n = ni.get(e)
        if n and abs(v) >= 0.05 and n / v > 0:
            out.append(n / v)
        else:
            s = sh.get(e)
            out.append(s if s and s > 0 else None)
    return out


def looks_split(shares, now=None):
    """이웃한 기간의 주식 수가 크게 다르면 True."""
    xs = [s for s in shares if s] + ([now] if now else [])
    return any(abs(math.log(b / a)) > JUMP for a, b in zip(xs, xs[1:]))


def factors(ends, shares, splits, now=None):
    """기간마다 '주식 수에 곱할 배수'. 최신 기간부터 거꾸로 가며, 아직 반영되지 않은 분할이 몇 번인지 고름.

    splits = [(날짜, 배수)], now = 지금 주식 수(시가총액 ÷ 주가). 예탁증서처럼 단위가 다르면 now는 무시됩니다.
    """
    splits = sorted(splits, key=lambda s: s[0], reverse=True)
    out, k, ref = [1.0] * len(ends), 0, None
    for i in range(len(ends) - 1, -1, -1):
        usable = [r for d, r in splits if d > ends[i]]      # 기간이 끝난 뒤의 분할만 빠져 있을 수 있음
        cum = [1.0]
        for r in usable:
            cum.append(cum[-1] * r)
        k = min(k, len(usable))
        s = shares[i]
        if s:
            base = ref
            if base is None and now:
                fit = min(abs(math.log(s * c / now)) for c in cum)
                base = now if fit < JUMP else None
            if base:
                k = min(range(k, len(cum)), key=lambda j: abs(math.log(s * cum[j] / base)))
            ref = s * cum[k]
        out[i] = cum[k]
    return out


def fetch_one(ticker):
    """[(날짜, 배수), ...]. 받지 못하면 None."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
    for attempt in range(3):
        try:
            r = requests.get(url, params={"range": "15y", "interval": "1mo", "events": "split"}, headers=UA, timeout=20)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            ev = r.json()["chart"]["result"][0].get("events", {}).get("splits", {})
            return [(dt.datetime.fromtimestamp(s["date"], dt.timezone.utc).date(), s["numerator"] / s["denominator"])
                    for s in ev.values() if s.get("numerator") and s.get("denominator")]
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def fetch_many(tickers, workers=6):
    """{티커: 분할 목록 또는 None}. 연속으로 막히면 나머지는 None으로 두고 멈춤."""
    fails, lock = [0], threading.Lock()

    def job(t):
        if fails[0] >= 30:
            return t, None
        out = fetch_one(t)
        with lock:
            fails[0] = fails[0] + 1 if out is None else 0
        return t, out

    with ThreadPoolExecutor(workers) as ex:
        return dict(ex.map(job, tickers))
