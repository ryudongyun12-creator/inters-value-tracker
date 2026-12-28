# -*- coding: utf-8 -*-
"""
INTERS 가치투자 트래커: SEC 재무 데이터 수집과 지표 계산

- 종목 목록·시가총액·주가·섹터: Nasdaq 스크리너 (막히면 마지막으로 받은 목록 + Yahoo 주가로 대체)
- 재무 데이터: SEC XBRL "frames" API. 한 번 요청에 모든 상장사의 같은 항목이 와서 수백 번이면 전체 시장이 끝납니다.
  SEC 데이터는 미국 정부 공개 자료라 공유해도 문제가 없습니다.

분류(린치)·경고·체크리스트는 웹페이지(docs/index.html)가 이 결과로 바로 계산합니다.
"""

import datetime as dt
import gc
import io
import json
import os
import re
import threading
import time
from array import array
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

import guru
import splits as sp

# ──────────────────────────────────────────────────────────────
# 기준값
# ──────────────────────────────────────────────────────────────
UNIVERSE_SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "universe_seed.json")   # 2026-12-12 Nasdaq 목록
MIN_CAP = 50e6            # 시총 $50M 미만 제외
GDP_BASE = 0.05           # 저성장 기준(명목 GDP 성장률 수준), 화면에서 조정
STALWART_CAP = 10e9       # 대형우량 시총 기준
FAST_MIN = 0.20           # 고성장 기준
HOT_WARN = 0.25           # 과열 주의
HOT_ALERT = 0.50          # 과열 경고

DEFAULT_UA = "INTERS Value Tracker admin@example.com"
NASDAQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}

MCAP_TIERS = [(200e9, "초대형"), (10e9, "대형"), (2e9, "중형"), (300e6, "소형"), (0, "초소형")]
TIER_ORDER = ["초대형", "대형", "중형", "소형", "초소형"]
TIER_RANGE = {"초대형": "$200B 이상", "대형": "$10B~200B", "중형": "$2B~10B",
              "소형": "$300M~2B", "초소형": "$50M~300M"}

CLASS_ORDER = ["고성장", "대형우량", "중간 성장", "저성장", "분류 불가"]

GICS_KO = {
    "Information Technology": "정보기술", "Health Care": "헬스케어", "Financials": "금융",
    "Consumer Discretionary": "경기소비재", "Consumer Staples": "필수소비재", "Industrials": "산업재",
    "Energy": "에너지", "Utilities": "유틸리티", "Real Estate": "부동산", "Materials": "소재",
    "Communication Services": "커뮤니케이션서비스", "Unclassified": "미분류",
}
NASDAQ_TO_GICS = {
    "Technology": "Information Technology", "Telecommunications": "Communication Services",
    "Health Care": "Health Care", "Finance": "Financials", "Real Estate": "Real Estate",
    "Consumer Discretionary": "Consumer Discretionary", "Consumer Staples": "Consumer Staples",
    "Industrials": "Industrials", "Basic Materials": "Materials", "Energy": "Energy",
    "Utilities": "Utilities",
}

# 린치가 경기순환주로 든 업종(자동차, 항공, 철강, 화학, 알루미늄·금속, 석유, 제지 등)
CYCLICAL_KEYWORDS = ["auto", "air freight", "airline", "steel", "iron ore", "aluminum", "metal",
                     "mining", "chemical", "oil", "paper", "homebuilding", "building products"]

# ──────────────────────────────────────────────────────────────
# SEC XBRL 항목 정의
# 같은 내용을 회사마다 다른 태그로 보고하므로 후보를 여러 개 두고, 회사별로 가장 최근 자료가 있는 태그 하나만 씁니다.
# ──────────────────────────────────────────────────────────────
FLOW_Q = {   # 분기 + 연간
    "eps": (["EarningsPerShareDiluted", "EarningsPerShareBasic"], "USD-per-shares"),
    "revenue": (["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
                 "RevenueFromContractWithCustomerIncludingAssessedTax"], "USD"),
    "net_income": (["NetIncomeLoss"], "USD"),
    "op_income": (["OperatingIncomeLoss"], "USD"),
    "cogs": (["CostOfRevenue", "CostOfGoodsAndServicesSold"], "USD"),
    "gross_profit": (["GrossProfit"], "USD"),
    "pretax": (["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"],
               "USD"),
}
FLOW_A = {   # 연간만 (현금흐름표 항목은 분기 단독 수치가 공시되지 않음)
    "ocf": (["NetCashProvidedByUsedInOperatingActivities"], "USD"),
    "capex": (["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"], "USD"),
    "da": (["DepreciationDepletionAndAmortization", "DepreciationAmortizationAndAccretionNet",
            "DepreciationAndAmortization", "DepreciationAmortizationAndOther"], "USD"),
    "dep": (["Depreciation"], "USD"),
    "amort": (["AmortizationOfIntangibleAssets"], "USD"),
    "interest": (["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt"], "USD"),
    "interest_paid": (["InterestPaidNet", "InterestPaid"], "USD"),       # 이자비용을 따로 적지 않는 회사에 대신 씀
    "sbc": (["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"], "USD"),
    # 은행
    "nii": (["InterestIncomeExpenseNet"], "USD"),
    "nonint_income": (["NoninterestIncome"], "USD"),
    "nonint_expense": (["NoninterestExpense"], "USD"),
    "buyback": (["PaymentsForRepurchaseOfCommonStock", "PaymentsForRepurchaseOfEquity"], "USD"),
    "dps": (["CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid"], "USD-per-shares"),
    "shares": (["WeightedAverageNumberOfDilutedSharesOutstanding"], "shares"),
}
INSTANT = {  # 재무상태표 (분기말 시점)
    "cash": (["CashAndCashEquivalentsAtCarryingValue"], "USD"),
    "st_invest": (["ShortTermInvestments", "MarketableSecuritiesCurrent"], "USD"),
    "ltd_total": (["LongTermDebt"], "USD"),
    "ltd_noncurrent": (["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"], "USD"),
    "ltd_current": (["LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent"], "USD"),
    "st_borrow": (["ShortTermBorrowings"], "USD"),
    "cp": (["CommercialPaper"], "USD"),
    "equity": (["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"], "USD"),
    "cur_assets": (["AssetsCurrent"], "USD"),
    "cur_liab": (["LiabilitiesCurrent"], "USD"),
    "inventory": (["InventoryNet"], "USD"),
    "receivables": (["AccountsReceivableNetCurrent"], "USD"),
    "assets": (["Assets"], "USD"),
    "liab": (["Liabilities"], "USD"),
    "liab_equity": (["LiabilitiesAndStockholdersEquity"], "USD"),
    "equity_nci": (["StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"], "USD"),
    "minority": (["MinorityInterest"], "USD"),
    "preferred": (["PreferredStockValue"], "USD"),
    "preferred_full": (["PreferredStockIncludingAdditionalPaidInCapitalNetOfDiscount",
                        "PreferredStockIncludingAdditionalPaidInCapital"], "USD"),      # 대형 은행이 주로 씀
    "goodwill": (["Goodwill"], "USD"),
    "intang": (["IntangibleAssetsNetExcludingGoodwill"], "USD"),
    "intang_finite": (["FiniteLivedIntangibleAssetsNet"], "USD"),
    "intang_indef": (["IndefiniteLivedIntangibleAssetsExcludingGoodwill"], "USD"),
    "intang_all": (["IntangibleAssetsNetIncludingGoodwill"], "USD"),
    "ppe": (["PropertyPlantAndEquipmentNet",
             "PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization"], "USD"),
}
# 10년 기준에 쓰는 항목은 더 길게 받음 (나머지는 연간 7년, 재무상태표 6개 분기)
LONG_ANNUAL = {"eps": 12, "net_income": 12, "dps": 12, "shares": 12}
LONG_INSTANT = {"equity": 48, "assets": 16, "ltd_total": 12, "ltd_noncurrent": 12, "cur_assets": 12, "cur_liab": 12}

# 은행 전용 지표를 계산하는 업종 (Nasdaq 분류)
BANK_INDUSTRIES = ["Major Banks", "Savings Institutions", "Banks", "Commercial Banks"]

DAY = dt.timedelta(days=1)


def _noop(frac, msg):
    pass


def sec_user_agent():
    """SEC 연락처. HTTP 헤더는 영문·숫자만 허용되므로 한글 등은 지우고, 이메일이 없으면 기본값을 씁니다."""
    raw = os.environ.get("SEC_USER_AGENT") or ""
    ua = re.sub(r"\s+", " ", raw.encode("ascii", "ignore").decode()).strip()
    return ua if "@" in ua else DEFAULT_UA


def sec_user_agent_problem():
    """화면 안내용: 설정이 없거나 잘못됐으면 이유를 돌려줌."""
    raw = os.environ.get("SEC_USER_AGENT")
    if not raw:
        return "SEC_USER_AGENT가 설정되지 않았습니다."
    if not raw.isascii():
        return "SEC_USER_AGENT에 한글 등 영문이 아닌 글자가 들어 있습니다. 영문 이름과 이메일만 넣어 주세요."
    if "@" not in raw:
        return "SEC_USER_AGENT에 이메일 주소가 없습니다."
    return None


def mcap_tier(m):
    if m is None or pd.isna(m):
        return "초소형"
    for floor, name in MCAP_TIERS:
        if m >= floor:
            return name
    return "초소형"


def clean_name(name):
    name = str(name or "").strip()
    name = re.sub(r"\s+(Class [A-Z]\s+)?(Common Stock|Ordinary Shares|American Depositary Shares|"
                  r"Common Shares|Depositary Shares).*$", "", name, flags=re.I)
    return name.strip()


def norm_ticker(t):
    return str(t or "").strip().upper().replace("/", "-").replace(".", "-")


def _date(s):
    try:
        return dt.date.fromisoformat(s)
    except Exception:
        return None


def _num(x):
    try:
        x = float(x)
        return x if np.isfinite(x) else np.nan
    except Exception:
        return np.nan


def _ratio(a, b):
    a, b = _num(a), _num(b)
    if np.isnan(a) or np.isnan(b) or b == 0:
        return np.nan
    return a / b


def _growth(cur, prev):
    cur, prev = _num(cur), _num(prev)
    if np.isnan(cur) or np.isnan(prev) or prev <= 0:
        return np.nan
    return cur / prev - 1


# ──────────────────────────────────────────────────────────────
# SEC 요청 (초당 10회 제한을 넘지 않도록 간격 유지)
# ──────────────────────────────────────────────────────────────
class SecClient:
    def __init__(self, user_agent, per_second=8):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"})
        self.interval = 1.0 / per_second
        self.last = 0.0
        self.lock = threading.Lock()

    def get_json(self, url):
        for attempt in range(4):
            with self.lock:
                wait = self.interval - (time.time() - self.last)
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            try:
                r = self.session.get(url, timeout=90)
            except requests.RequestException:
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code == 404:
                return None
            if r.status_code in (403, 429, 503):
                time.sleep(10 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        return None


def period_lists(today=None):
    today = today or dt.date.today()
    y = today.year
    annual = [f"CY{yr}" for yr in range(y - 6, y + 1)]
    q = (today.month - 1) // 3 + 1
    quarters = []
    yy, qq = y, q
    for _ in range(13):
        qq -= 1
        if qq == 0:
            yy, qq = yy - 1, 4
        quarters.append(f"CY{yy}Q{qq}")
    quarters.reverse()
    instants = [p + "I" for p in quarters[-6:]]
    return annual, quarters, instants


def fetch_frames(client, ciks, progress=_noop, start=0.05, end=0.80, today=None):
    """모든 항목·기간의 frame을 받아 숫자 배열로 압축 저장 (메모리 절약).

    반환: (frame, series)
      frame  = DataFrame[sid, cik, s, e, v]  (s·e는 날짜 서수, 시점 항목은 s=0)
      series = [(kind, key, tag), ...]       sid가 가리키는 항목
    """
    annual, quarters, instants = period_lists(today)
    long_annual = lambda key: [f"CY{int(annual[-1][2:]) - i}" for i in range(LONG_ANNUAL.get(key, len(annual)))][::-1]

    def long_instant(key):
        yy, qq = int(instants[-1][2:6]), int(instants[-1][7])
        out = []
        for _ in range(LONG_INSTANT.get(key, len(instants))):
            out.append(f"CY{yy}Q{qq}I")
            yy, qq = (yy, qq - 1) if qq > 1 else (yy - 1, 4)
        return out[::-1]

    series, jobs = [], []

    def add(kind, key, tag, unit, periods):
        sid = len(series)
        series.append((kind, key, tag))
        for p in periods:
            jobs.append((sid, tag, unit, p))

    for key, (tags, unit) in FLOW_Q.items():
        for tag in tags:
            add("flow", key, tag, unit, long_annual(key) + quarters)
    for key, (tags, unit) in FLOW_A.items():
        for tag in tags:
            add("flow", key, tag, unit, long_annual(key))
    for key, (tags, unit) in INSTANT.items():
        for tag in tags:
            add("inst", key, tag, unit, long_instant(key))

    buf_sid, buf_cik = array("h"), array("i")
    buf_s, buf_e, buf_v = array("i"), array("i"), array("d")
    for i, (sid, tag, unit, period) in enumerate(jobs, start=1):
        url = f"https://data.sec.gov/api/xbrl/frames/us-gaap/{tag}/{unit}/{period}.json"
        js = client.get_json(url)
        if js and js.get("data"):
            is_flow = series[sid][0] == "flow"
            for row in js["data"]:
                try:
                    cik = int(row["cik"])
                except Exception:
                    continue
                if cik not in ciks:
                    continue
                e = _date(row.get("end"))
                v = _num(row.get("val"))
                if e is None or np.isnan(v):
                    continue
                if is_flow:
                    st = _date(row.get("start"))
                    if st is None:
                        continue
                    s_ord = st.toordinal()
                else:
                    s_ord = 0
                buf_sid.append(sid)
                buf_cik.append(cik)
                buf_s.append(s_ord)
                buf_e.append(e.toordinal())
                buf_v.append(v)
        js = None
        if i % 25 == 0:
            gc.collect()
        if i % 5 == 0 or i == len(jobs):
            progress(start + (end - start) * i / len(jobs), f"SEC 재무 데이터 받는 중 {i}/{len(jobs)}")

    frame = pd.DataFrame({
        "sid": np.frombuffer(buf_sid, dtype=np.int16).copy(),
        "cik": np.frombuffer(buf_cik, dtype=np.int32).copy(),
        "s": np.frombuffer(buf_s, dtype=np.int32).copy(),
        "e": np.frombuffer(buf_e, dtype=np.int32).copy(),
        "v": np.frombuffer(buf_v, dtype=np.float64).copy(),
    })
    del buf_sid, buf_cik, buf_s, buf_e, buf_v
    gc.collect()
    return frame, series


def iter_companies(frame, series):
    """회사 하나씩 compute_company가 쓰는 형태 {key: {cik: {tag: [(start, end, val)]}}} 로 풀어서 넘겨줌.
    한 번에 한 회사만 풀기 때문에 메모리를 거의 쓰지 않습니다."""
    if frame.empty:
        return
    frame = frame.sort_values("cik", kind="stable")
    ciks = frame["cik"].to_numpy()
    cols = [frame[c].to_numpy() for c in ("sid", "s", "e", "v")]
    bounds = np.flatnonzero(np.diff(ciks)) + 1
    starts = np.concatenate(([0], bounds))
    ends = np.concatenate((bounds, [len(ciks)]))
    fromord = dt.date.fromordinal
    for a, b in zip(starts, ends):
        cik = int(ciks[a])
        flows_c, insts_c = {}, {}
        for sid, s_ord, e_ord, v in zip(cols[0][a:b].tolist(), cols[1][a:b].tolist(),
                                        cols[2][a:b].tolist(), cols[3][a:b].tolist()):
            kind, key, tag = series[sid]
            target = flows_c if kind == "flow" else insts_c
            target.setdefault(key, {}).setdefault(cik, {}).setdefault(tag, []).append(
                (fromord(s_ord) if s_ord else None, fromord(e_ord), v))
        yield cik, flows_c, insts_c


# ──────────────────────────────────────────────────────────────
# 회사별 시계열 정리
# ──────────────────────────────────────────────────────────────
def _pick_tag(tag_map, order):
    """회사가 보고한 후보 태그 중 가장 최근 자료가 있는 것 하나 (같으면 우선순위 순)."""
    best, best_end = None, None
    for tag in order:
        rows = tag_map.get(tag)
        if not rows:
            continue
        last = max(r[1] for r in rows)
        if best_end is None or last > best_end + dt.timedelta(days=20):
            best, best_end = tag, last
    return tag_map.get(best, []) if best else []


def _split(rows):
    """기간 길이로 연간(약 1년)과 분기(약 3개월)를 나눔."""
    annual, quarter = [], []
    for s, e, v in rows:
        if s is None or np.isnan(v):
            continue
        days = (e - s).days
        if 330 <= days <= 400:
            annual.append((s, e, v))
        elif 60 <= days <= 120:
            quarter.append((s, e, v))
    # 분기보고서에 최근 12개월 수치를 함께 싣는 회사(아마존 등)가 있어, 앞 회계연도와 1년이 안 되게 겹치는 값은 뺌
    years = []
    for r in _dedupe(annual):
        if not years or (r[1] - years[-1][1]).days >= 330:
            years.append(r)
    return years, _dedupe(quarter)


def _dedupe(rows):
    out = []
    for r in sorted(rows, key=lambda r: r[1]):
        if out and abs((r[1] - out[-1][1]).days) <= 15:
            out[-1] = r
        else:
            out.append(r)
    return out


def build_quarters(annual, quarters):
    """연간 보고서에만 있는 4분기 수치를 '연간 - 1~3분기 합'으로 채워 분기 시계열 완성."""
    qs = [(s, e, v, False) for s, e, v in quarters]
    for a_s, a_e, a_v in annual:
        inside = [q for q in qs if q[0] >= a_s - 20 * DAY and q[1] <= a_e + 20 * DAY]
        has_last = any(abs((q[1] - a_e).days) <= 20 for q in inside)
        if len(inside) == 3 and not has_last:
            s = max(q[1] for q in inside) + DAY
            qs.append((s, a_e, a_v - sum(q[2] for q in inside), True))
    qs.sort(key=lambda q: q[1])
    out = []
    for q in qs:
        if out and abs((q[1] - out[-1][1]).days) <= 15:
            continue
        out.append(q)
    return out


def _find_prior(series, idx, years=1, tol=25):
    target = series[idx][1] - dt.timedelta(days=365 * years)
    for j in range(idx - 1, -1, -1):
        if abs((series[j][1] - target).days) <= tol * years:
            return j
    return None


def yoy_list(qs):
    """분기별 전년 동기 대비 증가율 [(end, growth), ...]"""
    out = []
    for i in range(len(qs)):
        j = _find_prior(qs, i)
        out.append((qs[i][1], _growth(qs[i][2], qs[j][2]) if j is not None else np.nan))
    return out


def _ttm_at(qs, annual, target):
    """target 날짜에 끝나는 1년치: 연간 값이 있으면 그대로, 없으면 연속된 4개 분기 합."""
    for _, e, v in reversed(annual):
        if abs((e - target).days) <= 20:
            return v
    idx = next((i for i in range(len(qs) - 1, -1, -1) if abs((qs[i][1] - target).days) <= 20), None)
    if idx is None or idx < 3:
        return np.nan
    block = qs[idx - 3:idx + 1]
    span = (block[-1][1] - block[0][0]).days
    gaps_ok = all(60 <= (block[k][1] - block[k - 1][1]).days <= 120 for k in range(1, 4))
    return sum(b[2] for b in block) if (gaps_ok and 330 <= span <= 400) else np.nan


def ttm_pair(qs, annual):
    """(최근 1년 합, 기준일, 그 1년 전 1년 합). 분기가 끊겨 있으면 최근 연간 값으로 대체."""
    ends = [a[1] for a in annual[-1:]] + [q[1] for q in qs[-1:]]
    if not ends:
        return np.nan, None, np.nan
    target = max(ends)
    cur = _ttm_at(qs, annual, target)
    if np.isnan(_num(cur)) and annual:
        target, cur = annual[-1][1], annual[-1][2]
    prev = _ttm_at(qs, annual, target - dt.timedelta(days=365))
    return cur, target, prev


def company_flow(flow_map, key, cik, order):
    rows = _pick_tag(flow_map.get(key, {}).get(cik, {}), order)
    annual, quarter = _split(rows)
    return annual, build_quarters(annual, quarter)


def company_instant(inst_map, key, cik, order):
    rows = _pick_tag(inst_map.get(key, {}).get(cik, {}), order)
    return _dedupe([(e, e, v) for _, e, v in rows if not np.isnan(v)])


def _raw(flow_map, key, cik):
    tags = (FLOW_Q.get(key) or FLOW_A[key])[0]
    return _split(_pick_tag(flow_map.get(key, {}).get(cik, {}), tags))


UNITS = (1e3, 1e6, 1e-3, 1e-6)


def fix_units(cik, flows, now):
    """천·백만 단위로 잘못 신고된 순이익과 주식 수를 바로잡음 (주당순이익 × 주식 수 = 순이익이 맞는지로 확인)."""
    def rows(key):
        order = (FLOW_Q.get(key) or FLOW_A[key])[0]
        return _pick_tag(flows.get(key, {}).get(cik, {}), order)

    eps = {(s, e): v for s, e, v in rows("eps") if abs(v) >= 0.05}
    sh = {(s, e): v for s, e, v in rows("shares") if v > 0}
    fit = lambda x, y: next((k for k in UNITS if 0.5 < x * k / y < 2), None)
    new_ni, new_sh = {}, {}
    for s, e, v in rows("net_income"):
        p = eps.get((s, e))
        if not p or v / p <= 0:
            continue
        g, q = v / p, sh.get((s, e))
        if q and not 0.4 < g / q < 2.5:
            k = fit(g, q)
            if k is None:
                continue
            # 둘 중 지금 주식 수와 더 가까운 쪽을 맞는 값으로 봄
            if not now or abs(np.log(q / now)) <= abs(np.log(g / now)):
                new_ni[(s, e)] = v * k
            else:
                new_sh[(s, e)] = q / k
        elif not q and now and fit(g, now):
            new_ni[(s, e)] = v * fit(g, now)
    for key, new in (("net_income", new_ni), ("shares", new_sh)):
        if new:
            for tag, old in flows[key][cik].items():
                flows[key][cik][tag] = [(s, e, new.get((s, e), v)) for s, e, v in old]
    return len(new_ni) + len(new_sh)


def split_suspect(cik, flows, now):
    """주식 수가 크게 바뀌어 분할 기록을 확인해야 하는 회사인지."""
    fix_units(cik, flows, now)
    ea, eq = _raw(flows, "eps", cik)
    na, nq = _raw(flows, "net_income", cik)
    sh, _ = _raw(flows, "shares", cik)
    return (sp.looks_split(sp.implied_shares(ea, na, sh), now) or sp.looks_split(sp.implied_shares(eq, nq), now)
            or sp.looks_split([v for _, _, v in sh if v > 0], now))


def per_share_series(cik, flows, splits, now):
    """지금 주식 수 기준으로 맞춘 EPS(연간, 분기), 배당, 주식 수, 보정한 기간 수, 최근 분기 주식 수."""
    ea, eq = _raw(flows, "eps", cik)
    na, nq = _raw(flows, "net_income", cik)
    sh, _ = _raw(flows, "shares", cik)
    dps, _ = _raw(flows, "dps", cik)
    recent = [g for g in sp.implied_shares(eq, nq) if g][-1:]      # 가장 최근 분기의 주식 수
    if not splits:
        return (ea, build_quarters(ea, eq)), dps, sh, 0, recent[0] if recent else None
    fa = sp.factors([e for _, e, _ in ea], sp.implied_shares(ea, na, sh), splits, now)
    fq = sp.factors([e for _, e, _ in eq], sp.implied_shares(eq, nq), splits, now)
    fs = sp.factors([e for _, e, _ in sh], [v if v > 0 else None for _, _, v in sh], splits, now)
    by_end = {e: f for (_, e, _), f in zip(ea, fa)}
    ea2 = [(s, e, v / f) for (s, e, v), f in zip(ea, fa)]
    eq2 = [(s, e, v / f) for (s, e, v), f in zip(eq, fq)]
    dps2 = [(s, e, v / by_end.get(e, 1.0)) for s, e, v in dps]
    sh2 = [(s, e, v * f) for (s, e, v), f in zip(sh, fs)]
    fixed = [g * f for g, f in zip(sp.implied_shares(eq, nq), fq) if g][-1:]
    return (ea2, build_quarters(ea2, eq2)), dps2, sh2, sum(f != 1 for f in fa + fq), fixed[0] if fixed else None


# ──────────────────────────────────────────────────────────────
# 회사별 지표 계산 (주가와 상관없는 값. 주가가 필요한 지표는 add_valuation에서)
# ──────────────────────────────────────────────────────────────
def compute_company(cik, flows, insts, splits=None, now=None):
    m = {}
    series = {}
    fix_units(cik, flows, now)
    for key, (tags, _) in FLOW_Q.items():
        series[key] = company_flow(flows, key, cik, tags)
    for key, (tags, _) in FLOW_A.items():
        series[key] = company_flow(flows, key, cik, tags)
    series["eps"], dps_adj, sh_adj, m["split_fixed"], recent_shares = per_share_series(cik, flows, splits, now)
    series["dps"], series["shares"] = (dps_adj, []), (sh_adj, [])

    eps_a, eps_q = series["eps"]
    rev_a, rev_q = series["revenue"]
    if not eps_a and not eps_q and not rev_a and not rev_q:
        return None

    # 실적 (미너비니)
    eps_ttm, eps_ttm_end, eps_ttm_prev = ttm_pair(eps_q, eps_a)
    rev_ttm, _, rev_ttm_prev = ttm_pair(rev_q, rev_a)
    eps_yoy = yoy_list(eps_q)
    rev_yoy = yoy_list(rev_q)

    m["eps_ttm"] = eps_ttm
    m["data_end"] = eps_ttm_end.isoformat() if eps_ttm_end else None
    m["eps_q_growth"] = eps_yoy[-1][1] if eps_yoy else np.nan
    m["eps_q_growth_prev"] = eps_yoy[-2][1] if len(eps_yoy) >= 2 else np.nan
    m["rev_q_growth"] = rev_yoy[-1][1] if rev_yoy else np.nan
    m["rev_q_growth_prev"] = rev_yoy[-2][1] if len(rev_yoy) >= 2 else np.nan
    m["rev_ttm"] = rev_ttm
    m["rev_ttm_growth"] = _growth(rev_ttm, rev_ttm_prev)
    m["eps_ttm_growth"] = _growth(eps_ttm, eps_ttm_prev)

    # 성장 단계: 최근 2개 분기 매출 증가율 평균 vs 그 전 2개 분기
    rg = [g for _, g in rev_yoy if not np.isnan(g)]
    if len(rg) >= 4:
        diff = np.mean(rg[-2:]) - np.mean(rg[-4:-2])
        m["stage"] = "가속" if diff > 0.05 else ("둔화" if diff < -0.05 else "유지")
    else:
        m["stage"] = None

    # 마진 (최근 4개 분기 합 기준) 과 1년 전 대비 변화
    for key in ["gross_profit", "op_income", "net_income", "pretax"]:
        a, q = series[key]
        cur, _, prev = ttm_pair(q, a)
        m[f"{key}_margin"] = _ratio(cur, rev_ttm)
        m[f"{key}_margin_prev"] = _ratio(prev, rev_ttm_prev)
        m[f"{key}_ttm"] = cur
    pre, op = m["pretax_ttm"], m["op_income_ttm"]
    m["nonop_share"] = (pre - op) / pre if (not np.isnan(_num(pre)) and _num(pre) > 0
                                           and not np.isnan(_num(op))) else np.nan

    # 장기 EPS 성장률 (연간 기준 3년, 없으면 2년 연평균)
    m["eps_cagr"], m["cagr_years"] = np.nan, None
    if eps_a:
        a0 = eps_a[-1]
        for yrs in (3, 2):
            j = _find_prior(eps_a, len(eps_a) - 1, years=yrs, tol=40)
            if j is not None:
                if a0[2] > 0 and eps_a[j][2] > 0:
                    m["eps_cagr"] = (a0[2] / eps_a[j][2]) ** (1 / yrs) - 1
                    m["cagr_years"] = yrs
                break
        m["eps_annual_last"] = a0[2]
    else:
        m["eps_annual_last"] = np.nan

    # 현금흐름·주주환원 (최근 회계연도)
    def last_annual(key):
        a, _ = series[key]
        return a[-1] if a else None

    ocf, capex = last_annual("ocf"), last_annual("capex")
    same_year = ocf and capex and abs((capex[1] - ocf[1]).days) <= 20
    m["fcf"] = ocf[2] - capex[2] if same_year else np.nan
    sbc = _near(series["sbc"][0], ocf[1], 20) if ocf else np.nan      # 잉여현금흐름과 같은 회계연도의 주식보상비용
    m["sbc"] = sbc if sbc >= 0 else np.nan
    capex_a = series["capex"][0]
    m["capex_growth"] = _growth(capex_a[-1][2], capex_a[-2][2]) if len(capex_a) >= 2 else np.nan
    bb = last_annual("buyback")
    m["buyback"] = bb[2] if bb and eps_a and (eps_a[-1][1] - bb[1]).days <= 400 else 0.0
    sh = series["shares"][0]
    m["shares_change"] = _growth(sh[-1][2], sh[-2][2]) if len(sh) >= 2 else np.nan
    m["shares_latest"] = sh[-1][2] if sh else np.nan
    j5 = _find_prior(sh, len(sh) - 1, years=5, tol=8) if sh else None
    m["shares_5y"] = _growth(sh[-1][2], sh[j5][2]) if j5 is not None else np.nan

    dps = series["dps"][0]
    recent_div = bool(dps) and (dt.date.today() - dps[-1][1]).days <= 550
    m["dps"] = dps[-1][2] if recent_div else 0.0
    streak = 0
    if recent_div:
        for k in range(len(dps) - 1, 0, -1):
            if dps[k][2] > dps[k - 1][2] and 300 <= (dps[k][1] - dps[k - 1][1]).days <= 430:
                streak += 1
            else:
                break
    m["div_streak"] = streak
    m["payout"] = _ratio(m["dps"], m["eps_annual_last"]) if m["dps"] > 0 and m["eps_annual_last"] > 0 else np.nan

    # 재무상태표 (가장 최근 분기말)
    bs = {}
    for key, (tags, _) in INSTANT.items():
        bs[key] = company_instant(insts, key, cik, tags)
    latest_dates = [v[-1][1] for v in bs.values() if v]
    ref = max(latest_dates) if latest_dates else None

    def bal(key, years_ago=0):
        rows = bs[key]
        if not rows or ref is None:
            return np.nan
        target = ref - dt.timedelta(days=365 * years_ago)
        for _, e, v in reversed(rows):
            if abs((e - target).days) <= 45:
                return v
        return np.nan

    def z(x):
        return 0.0 if np.isnan(x) else x

    cash = bal("cash")
    cash_total = cash + z(bal("st_invest")) if not np.isnan(cash) else np.nan

    def debt_at(years_ago=0):
        ltd = bal("ltd_total", years_ago)
        if np.isnan(ltd):
            parts = [bal("ltd_noncurrent", years_ago), bal("ltd_current", years_ago)]
            ltd = np.nan if all(np.isnan(p) for p in parts) else z(parts[0]) + z(parts[1])
        st = [bal("st_borrow", years_ago), bal("cp", years_ago)]
        if np.isnan(ltd) and all(np.isnan(x) for x in st):
            return np.nan
        return z(ltd) + z(st[0]) + z(st[1])

    debt = debt_at(0)
    short = [bal("ltd_current"), bal("st_borrow"), bal("cp")]
    equity = bal("equity")
    m["balance_date"] = ref.isoformat() if ref else None
    m["debt"] = debt
    m["short_debt_share"] = _ratio(sum(z(s) for s in short), debt) if debt and debt > 0 else np.nan
    m["debt_to_equity"] = _ratio(debt, equity) if equity and equity > 0 else np.nan
    m["debt_share"] = _ratio(debt, debt + equity) if (not np.isnan(_num(debt)) and equity and equity > 0) else np.nan
    m["current_ratio"] = _ratio(bal("cur_assets"), bal("cur_liab"))
    inv = bal("inventory")
    m["quick_ratio"] = _ratio(bal("cur_assets") - z(inv), bal("cur_liab"))
    m["inventory_growth"] = _growth(inv, bal("inventory", 1))
    rec = bal("receivables")
    m["receivables_growth"] = _growth(rec, bal("receivables", 1))
    m["dso"] = rec / (rev_ttm / 365) if (not np.isnan(rec) and rev_ttm and rev_ttm > 0) else np.nan
    m["equity"] = equity
    m["debt_growth"] = _growth(debt, debt_at(1))
    m["cash_total"] = cash_total

    long_term(m, series, bs, bal, debt, cash_total)
    m["intang"] = intangibles(bs, ref)
    full = bs["preferred_full"]
    m["preferred"] = max(z(bal("preferred")), full[-1][2] if full and (ref - full[-1][1]).days <= 380 else 0.0)
    if recent_shares and series["eps"][1][-1][1] >= (series["shares"][0][-1][1] if series["shares"][0] else dt.date.min):
        m["shares_now"] = recent_shares

    # 상세 화면 차트용 분기 시계열 (최근 8개)
    m["q_eps"] = [(e.isoformat(), float(v), d) for _, e, v, d in eps_q[-8:]]
    m["q_rev"] = [(e.isoformat(), float(v), d) for _, e, v, d in rev_q[-8:]]
    return m


def _near(rows, target, tol=45):
    hits = [(abs((e - target).days), v) for _, e, v in rows if abs((e - target).days) <= tol]
    return min(hits)[1] if hits else np.nan


def interest_cover(op, pretax, interest):
    """영업이익 ÷ 이자비용. 영업이익을 적지 않는 회사는 세전이익 + 이자비용으로 대신함."""
    if not interest > 0:
        return np.nan
    return (pretax + interest if np.isnan(op) else op) / interest


INTEREST_TAGS = ["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt", "InterestExpenseOperating",
                 "InterestAndDebtExpense", "InterestPaidNet", "InterestPaid"]


def fill_interest_cover(client, records):
    """frames API에는 일부 회사의 이자비용이 빠져 있어(알파벳, 엔비디아 등) 부채가 있는데 값이 빈 회사만 따로 받음."""
    todo = {}
    for m in records:
        parts = m.pop("cover_parts", None)
        if parts and m["gics"] != "Financials" and _num(m["debt"]) > 0:
            todo.setdefault(m["cik"], []).append((m, parts))
    done = 0
    for cik, items in todo.items():
        try:
            js = client.get_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")
        except Exception:
            continue
        facts = ((js or {}).get("facts") or {}).get("us-gaap") or {}
        end, op, pretax = items[0][1]

        def annual(tags, positive=False):
            for tag in tags:
                hits = [f["val"] for f in facts.get(tag, {}).get("units", {}).get("USD", [])
                        if f.get("start") and abs((_date(f["end"]) - end).days) <= 20
                        and 330 <= (_date(f["end"]) - _date(f["start"])).days <= 400 and (f["val"] > 0 or not positive)]
                if hits:
                    return hits[-1]
            return np.nan

        op = annual(FLOW_Q["op_income"][0]) if np.isnan(op) else op
        pretax = annual(FLOW_Q["pretax"][0]) if np.isnan(pretax) else pretax
        cover = interest_cover(op, pretax, annual(INTEREST_TAGS, True))
        for m, _ in items:
            m["int_cover"] = cover
        done += not np.isnan(cover)
    print(f"이자비용 보충: {len(todo)}개 회사 중 {done}개", flush=True)


def intangibles(bs, ref):
    """영업권 + 무형자산. 분기보고서에 따로 적지 않는 회사가 있어 1년 안의 최근 값을 씀. 공시가 없으면 NaN."""
    def last(key):
        rows = bs[key]
        return rows[-1][2] if rows and (ref - rows[-1][1]).days <= 380 else np.nan

    def total(*xs):
        return np.nan if all(np.isnan(x) for x in xs) else sum(x for x in xs if not np.isnan(x))

    other = last("intang")
    if np.isnan(other):
        other = total(last("intang_finite"), last("intang_indef"))
    parts = total(last("goodwill"), other)
    return last("intang_all") if np.isnan(parts) else parts


def long_term(m, series, bs, bal, debt, cash_total):
    """대가 판정에 쓰는 장기 지표와 재무상태표 항목."""
    nan = np.nan
    year = dt.timedelta(days=365)
    eps_a, ni_a, sh_a = series["eps"][0], series["net_income"][0], series["shares"][0]

    # 이어진 회계연도만 셈 (중간에 빠진 해가 있으면 거기서 끊음)
    run = eps_a[-1:]
    for prev in reversed(eps_a[:-1]):
        if not 330 <= (run[0][1] - prev[1]).days <= 400 or len(run) == 10:
            break
        run.insert(0, prev)
    vals = [v for _, _, v in run]
    m["eps_years"] = len(vals)
    m["eps_pos"] = sum(v > 0 for v in vals)
    m["eps_down"] = sum(b < a for a, b in zip(vals, vals[1:]))
    m["eps3"] = float(np.mean(vals[-3:])) if len(vals) >= 3 else nan
    m["eps10_first"], m["eps10_last"] = (float(np.mean(vals[:3])), float(np.mean(vals[-3:]))) if len(vals) == 10 else (nan, nan)

    paid = {e.year for _, e, v in series["dps"][0] if v > 0}
    div_years = 0
    for _, e, _ in reversed(run):
        if e.year not in paid:
            break
        div_years += 1
    m["div_years"] = div_years

    # ROE = 순이익 ÷ 연초·연말 평균 자본. 자본이 0 이하인 해가 있으면 그 해부터 끊음
    roe = {}
    for _, e, v in reversed(ni_a[-10:]):
        q1, q0 = _near(bs["equity"], e, 20), _near(bs["equity"], e - year, 25)
        if not (q1 > 0 and q0 > 0):
            break
        roe[e] = v / ((q1 + q0) / 2)
    m["roe_years"] = len(roe)
    m["roe_avg"] = float(np.mean(list(roe.values()))) if roe else nan
    m["roe_min"] = min(roe.values()) if roe else nan

    shares = {e: v for _, e, v in sh_a}
    m["history"] = [[e.isoformat(), float(v), roe.get(e), shares.get(e)] for _, e, v in run]
    m["shares_now"] = sh_a[-1][2] if sh_a else (ni_a[-1][2] / eps_a[-1][2] if ni_a and eps_a and eps_a[-1][2]
                                               and ni_a[-1][1] == eps_a[-1][1] and ni_a[-1][2] / eps_a[-1][2] > 0 else nan)

    # 주주이익 = 순이익 + 감가상각비 - 유지 투자. 유지 투자는 공시되지 않아 감가상각비와 전체 설비투자를 양 끝으로 봄
    # 주식보상비용은 순이익에 이미 비용으로 들어 있어 따로 빼지 않음
    def at(key, k=0):
        rows = series[key][0]
        return _near(rows, ni_a[-1][1] - year * k, 20) if rows and ni_a else nan

    da = at("da")
    if np.isnan(da) and not np.isnan(at("dep")):
        da = at("dep") + (0 if np.isnan(at("amort")) else at("amort"))
    ni0, capex = at("net_income"), at("capex")
    ends = [ni0, ni0 + da - capex]
    m["oe_low"], m["oe_high"] = (min(ends), max(ends)) if not np.isnan(ends[1]) else (nan, nan)
    m["ocf"] = at("ocf")

    # 재무상태표
    z = lambda x: 0.0 if np.isnan(x) else x
    ca, cl = bal("cur_assets"), bal("cur_liab")
    ltd = bal("ltd_noncurrent")
    ltd = bal("ltd_total") if np.isnan(ltd) else ltd
    if np.isnan(ltd) and not z(at("interest")) > 0:      # 장기부채 항목도 이자비용도 없으면 빚이 없는 회사로 봄
        ltd = 0.0
    liab = bal("liab")
    if np.isnan(liab):          # 총부채를 따로 적지 않는 회사는 총자산 - 자본
        eq_all = bal("equity_nci")
        liab = bal("liab_equity") - (bal("equity") if np.isnan(eq_all) else eq_all)
    m["nca"] = ca - cl
    m["ltd"] = nan if np.isnan(liab) else ltd
    m["ncav"] = ca - liab - z(bal("preferred"))
    st = z(bal("ltd_current")) + z(bal("st_borrow")) + z(bal("cp"))
    m["ev_add"] = z(debt) + z(bal("minority")) + z(bal("preferred")) - cash_total
    m["capital"] = max(0.0, (ca - cash_total) - (cl - st)) + bal("ppe") if not np.isnan(ca - cash_total - cl) else nan
    op = m["op_income_ttm"]
    m["ebit"] = m["pretax_ttm"] + z(at("interest")) if np.isnan(_num(op)) else op

    # 이자보상배율: 같은 회계연도의 영업이익 ÷ 이자비용
    interest = at("interest") if at("interest") > 0 else at("interest_paid")
    m["int_cover"] = interest_cover(at("op_income"), at("pretax"), interest)
    if np.isnan(m["int_cover"]) and ni_a:      # frames에서 빠진 회사는 run_scan이 회사별 자료로 채움
        m["cover_parts"] = (ni_a[-1][1], at("op_income"), at("pretax"))

    # 은행 효율성비율: 이자 외 비용 ÷ (순이자수익 + 비이자수익)
    cost = series["nonint_expense"][0][-1:]
    income = sum(_near(series[k][0], cost[0][1], 20) for k in ("nii", "nonint_income")) if cost else nan
    eff = cost[0][2] / income if income > 0 else nan
    m["efficiency"] = eff if 0.1 <= eff <= 3 else nan          # 범위를 벗어나면 항목이 잘못 잡힌 것으로 봄

    m["fscore"] = piotroski(series, bs, at, ni_a, sh_a) if ni_a else "N" * 9


def piotroski(series, bs, at, ni_a, sh_a):
    """9개 신호. 1 충족, 0 미충족, N 자료 없음."""
    year = dt.timedelta(days=365)
    fy = ni_a[-1][1]
    b = lambda key, k: _near(bs[key], fy - year * k, 25)
    a0, a1, a2 = b("assets", 0), b("assets", 1), b("assets", 2)
    n0, n1, o0 = at("net_income"), at("net_income", 1), at("ocf")
    r0, r1 = at("revenue"), at("revenue", 1)

    def gross(k):
        g = at("gross_profit", k)
        return at("revenue", k) - at("cogs", k) if np.isnan(g) else g

    def debt(k):
        x = b("ltd_noncurrent", k)
        x = b("ltd_total", k) if np.isnan(x) else x
        return 0.0 if np.isnan(x) and not _num(at("interest", k)) > 0 else x

    s0, s1 = at("shares"), at("shares", 1)
    pairs = [(n0, 0), (o0, 0), (n0 / a1, n1 / a2), (o0, n0), None,
             (_ratio(b("cur_assets", 0), b("cur_liab", 0)), _ratio(b("cur_assets", 1), b("cur_liab", 1))),
             (s1 * 1.0001, s0), (_ratio(gross(0), r0), _ratio(gross(1), r1)), (_ratio(r0, a1), _ratio(r1, a2))]
    out = []
    for p in pairs:
        if p is None:
            d0, d1 = debt(0) / a0 if a0 else np.nan, debt(1) / a1 if a1 else np.nan
            out.append("N" if np.isnan(d0) or np.isnan(d1) else ("1" if d0 < d1 or d0 == d1 == 0 else "0"))
        else:
            x, y = _num(p[0]), _num(p[1])
            out.append("N" if np.isnan(x) or np.isnan(y) else ("1" if x > y else "0"))
    return "".join(out)


# ──────────────────────────────────────────────────────────────
# 주가·시가총액이 필요한 지표 (매일 주가만 새로 받아 다시 계산)
# ──────────────────────────────────────────────────────────────
def add_valuation(df, tnx=None):
    for c in NUM_BASE:
        df[c] = pd.to_numeric(df[c], errors="coerce") if c in df else np.nan
    price, cap = df["price"], df["market_cap"]
    pos = lambda x: x.where(x > 0)

    # EPS 단위와 거래 단위가 다른 종목(예탁증서, 여러 종류주)은 시가총액에 맞춰 환산
    unit = price * df["shares_now"] / cap
    foreign = df["foreign"].fillna(False).astype(bool) if "foreign" in df else False
    off = (unit > 2) | (unit < 0.5) | (foreign & ((unit > 1.5) | (unit < 0.67)))
    df["unit"] = unit.where(off, 1.0).fillna(1.0)
    df.loc[(df["unit"] > 60) | (df["unit"] < 0.05), "unit"] = np.nan      # 주식 수나 시가총액이 잘못된 종목은 판정하지 않음
    eps = lambda c: df[c] * df["unit"]

    df["per"] = price / pos(eps("eps_ttm"))
    df["pe3"] = price / pos(eps("eps3"))
    df["div_yield"] = (eps("dps") / price).fillna(0.0)
    df["fcf_yield"] = df["fcf"] / cap
    df["fcf_sbc_yield"] = (df["fcf"] - df["sbc"]) / cap
    df["buyback_yield"] = df["buyback"] / cap
    df["pbr"] = cap / pos(df["equity"])
    # 유형자본 = 자본 - 우선주 - 영업권 - 무형자산 (영업권·무형자산 공시가 없으면 0으로 봄)
    df["tangible"] = df["equity"] - df["preferred"].fillna(0) - df["intang"].fillna(0)
    df["ptbv"] = cap / pos(df["tangible"])
    df["bank"] = df["gics_ko"].eq("금융") & df["industry"].isin(BANK_INDUSTRIES)
    df["rotce"] = (eps("eps_ttm") / price * cap / pos(df["tangible"])).where(df["bank"])
    df["int_cover"] = df["int_cover"].where(df["gics_ko"] != "금융")      # 금융회사의 이자는 영업 원가라 뜻이 다름
    df["net_cash_ratio"] = (df["cash_total"] - df["debt"]) / cap
    df["oe_low_yield"], df["oe_high_yield"] = df["oe_low"] / cap, df["oe_high"] / cap
    df["ey"] = df["ebit"] / pos(cap + df["ev_add"])
    df["roc"] = df["ebit"] / pos(df["capital"])
    g = df["eps_cagr"]
    df["peg"] = df["per"] / (pos(g) * 100)
    df["lynch_ratio"] = (g + df["div_yield"]) * 100 / df["per"]

    df["tier"] = cap.map(mcap_tier)
    # 업종 비교: 업종 종목이 5개 미만이면 섹터 기준
    ind = df["industry"].fillna("")
    big = (ind != "") & (df.groupby(ind)["ticker"].transform("count") >= 5)
    group = ind.where(big, df["gics_ko"])
    df["industry_per"] = pos(df["per"]).groupby(group).transform("median")
    df["per_vs_industry"] = df["per"] / df["industry_per"]
    df["pretax_rank"] = df.groupby(group)["pretax_margin"].rank(pct=True)
    return guru.add_judgments(df, tnx)


NUM_BASE = ["price", "market_cap", "shares_now", "eps_ttm", "eps3", "eps10_first", "eps10_last", "eps_cagr", "dps", "fcf",
            "buyback", "equity", "cash_total", "debt", "oe_low", "oe_high", "ebit", "ev_add", "capital", "pretax_margin",
            "ncav", "nca", "ltd", "ocf", "roe_avg", "roe_min", "debt_share", "current_ratio", "inventory_growth",
            "rev_ttm_growth", "sbc", "intang", "preferred", "efficiency", "int_cover"]


def quote(symbol):
    """Yahoo 최근 종가. 10년 국채금리(^TNX)와 S&P 500 ETF(SPY)에 씀. 실패하면 None."""
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}", params={"range": "5d", "interval": "1d"},
                         headers=sp.UA, timeout=20)
        return float(r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
    except Exception:
        return None


def treasury_yield():
    x = quote("%5ETNX")
    return x / 100 if x and 0 < x < 20 else None


# ──────────────────────────────────────────────────────────────
# 종목 목록
# ──────────────────────────────────────────────────────────────
# 보통주가 아닌 증권. 회사 전체 이익으로 PER을 계산하면 엉뚱하게 싸 보이므로 목록에서 뺌
NOT_COMMON = re.compile(r"\bpreferred\b|\bpreferre|\bnotes?\b|\bdebentures?\b|\bsubordinated\b|\bbonds?\b|\bwarrants?\b|contingent value|"
                        r"tangible equity|corporate units|equity units|depository shares$|\d%", re.I)
# 이름에 표시가 없고 티커로도 구분되지 않는 우선주·채권 (같은 회사의 보통주가 따로 있는지 보고 고름)
NOT_COMMON_TICKERS = set("CCZ HTFC RWTN MITN AQNB SAY MFAO CHAD CIMN JSM PMTU SATA STRC HCXY TRNZ PPLC FGN SCCD BMNP ABXL".split())


def drop_non_common(uni, cik_map=None):
    """우선주, 채권, 워런트, 유닛을 뺌. Nasdaq 다섯 글자 티커는 끝 글자가 증권 종류를 뜻함 (P·O·N·M·L·Z 등)."""
    t = uni["ticker"]
    name = uni["name"].fillna("").str.replace("American Depository Shares", "ADS", case=False)
    bad = name.str.contains(NOT_COMMON) | t.isin(NOT_COMMON_TICKERS)
    if cik_map is not None:
        cik = t.map(cik_map)
        shared = cik.notna() & cik.duplicated(keep=False)       # 같은 회사의 다른 티커가 있을 때만 끝 글자로 판단
        bad |= shared & t.str.fullmatch(r"[A-Z]{4}[GHILMNOPRTUWZ]") & (t != "GOOGL")      # GOOGL은 보통주(클래스 A)
    return uni[~bad]


def fetch_universe_nasdaq(min_cap=MIN_CAP):
    for attempt in range(3):   # 가끔 응답하지 않으므로 잠시 쉬고 다시 시도
        try:
            r = requests.get("https://api.nasdaq.com/api/screener/stocks",
                             params={"tableonly": "true", "limit": "25", "offset": "0", "download": "true"},
                             headers=NASDAQ_HEADERS, timeout=60)
            r.raise_for_status()
            rows = r.json()["data"]["rows"]
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(20 * (attempt + 1))
    df = pd.DataFrame(rows)
    df["market_cap"] = pd.to_numeric(df["marketCap"].astype(str).str.replace(r"[,$\s]", "", regex=True),
                                     errors="coerce")
    df["price"] = pd.to_numeric(df["lastsale"].astype(str).str.replace(r"[,$\s]", "", regex=True),
                                errors="coerce")
    df["symbol"] = df["symbol"].astype(str).str.strip()
    df = df[~df["symbol"].str.contains(r"[\^\s]", regex=True)]
    df = df[(df["market_cap"] >= min_cap) & (df["price"] > 0)].copy()
    if df.empty:
        raise ValueError("Nasdaq 종목 목록이 비어 있습니다")
    df["ticker"] = df["symbol"].map(norm_ticker)
    df["name"] = df["name"].map(clean_name)
    df["gics"] = df["sector"].fillna("").map(lambda s: NASDAQ_TO_GICS.get(s, "Unclassified"))
    df["industry"] = df["industry"].fillna("")
    country = df["country"].fillna("").astype(str) if "country" in df else pd.Series("", index=df.index)
    df["foreign"] = ~country.isin(["", "United States"])
    return df[["ticker", "name", "market_cap", "price", "gics", "industry", "foreign"]].drop_duplicates("ticker")


def save_universe(uni, path):
    """Nasdaq 목록을 받은 날의 종목·섹터·주식 수를 보관. 다음에 Nasdaq이 막히면 이어 씀."""
    rows = [[r.ticker, r.name_, float(f"{r.market_cap / r.price:.7g}"), r.price, r.gics, r.industry, bool(r.foreign)]
            for r in uni.rename(columns={"name": "name_"}).itertuples(index=False)]
    obj = {"date": dt.datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d"),
           "cols": ["ticker", "name", "shares", "price", "gics", "industry", "foreign"], "rows": rows}
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def fetch_universe_saved(path, min_cap=MIN_CAP, progress=_noop):
    """보관한 목록에 Yahoo 새 주가를 붙임. 시가총액 = 보관한 주식 수 × 새 주가. (DataFrame, 목록 날짜)"""
    with open(path if path and os.path.exists(path) else UNIVERSE_SEED, encoding="utf-8") as f:
        saved = json.load(f)
    df = pd.DataFrame(saved["rows"], columns=saved["cols"])
    prices = fetch_prices_fallback(df["ticker"].tolist(), progress)
    new = pd.to_numeric(df["ticker"].map(prices))
    if new.notna().mean() < 0.8:
        raise RuntimeError(f"Yahoo 주가를 받은 종목이 {new.notna().mean():.0%}뿐입니다")
    # 주가가 크게 변한 종목은 목록을 받은 뒤에 분할이 있었는지 확인해 주식 수를 고침
    moved = df.loc[np.log(new / df["price"]).abs() > sp.JUMP, "ticker"].tolist()
    since = dt.date.fromisoformat(saved["date"])
    factor = {t: float(np.prod([r for d, r in (ev or []) if d > since])) for t, ev in sp.fetch_many(moved).items()}
    df["shares"] *= df["ticker"].map(factor).fillna(1.0)
    df["price"] = new
    df["market_cap"] = df["shares"] * df["price"]
    df = df[(df["price"] > 0) & (df["market_cap"] >= min_cap)]
    return df[["ticker", "name", "market_cap", "price", "gics", "industry", "foreign"]].copy(), saved["date"]


def fetch_universe(path=None, min_cap=MIN_CAP, progress=_noop):
    """(DataFrame, 출처, 목록 날짜). Nasdaq이 막히면 마지막으로 받은 목록을 이어 씀."""
    try:
        uni = fetch_universe_nasdaq(0)
        if path:
            save_universe(uni, path)
        return uni[uni["market_cap"] >= min_cap].copy(), "nasdaq", None
    except Exception as e:
        print(f"Nasdaq 종목 목록 실패, 보관한 목록으로 진행: {type(e).__name__}: {e}", flush=True)
    uni, date = fetch_universe_saved(path, min_cap, progress)
    print(f"{date} 목록에 Yahoo 주가를 붙임: {len(uni):,}개 종목", flush=True)
    return uni, "saved", date


def fetch_sec_tickers(client):
    js = client.get_json("https://www.sec.gov/files/company_tickers_exchange.json")
    if not js:
        raise RuntimeError("SEC 종목 목록을 받지 못했습니다. SEC_USER_AGENT 설정을 확인해 주세요.")
    df = pd.DataFrame(js["data"], columns=js["fields"])
    df["ticker"] = df["ticker"].map(norm_ticker)
    return df


def fetch_prices_fallback(tickers, progress=_noop, retry=True):
    import yfinance as yf
    prices = {}
    chunk = 200
    batches = [tickers[i:i + chunk] for i in range(0, len(tickers), chunk)]
    for b, batch in enumerate(batches, start=1):
        try:
            data = yf.download(batch, period="5d", interval="1d", auto_adjust=False,
                               group_by="ticker", threads=True, progress=False)
        except Exception:
            data = None
        if data is not None and not data.empty:
            if isinstance(data.columns, pd.MultiIndex):
                avail = set(data.columns.get_level_values(0))
                for t in batch:
                    if t in avail:
                        c = data[t]["Close"].dropna()
                        if len(c):
                            prices[t] = float(c.iloc[-1])
            else:
                c = data["Close"].dropna()
                if len(c):
                    prices[batch[0]] = float(c.iloc[-1])
        progress(0.80 + 0.1 * b / len(batches), f"대체 경로: 주가 받는 중 {b}/{len(batches)}")
        time.sleep(1)
    # 한꺼번에 받을 때 빠진 종목은 한 번 더 (동시에 받다가 일부가 실패하는 일이 있음)
    missing = [t for t in tickers if t not in prices]
    if retry and missing and len(missing) < len(tickers):
        prices.update(fetch_prices_fallback(missing, progress, retry=False))
    return prices


# ──────────────────────────────────────────────────────────────
# 전체 실행
# ──────────────────────────────────────────────────────────────
def run_scan(progress=_noop, today=None, universe_path=None):
    started = time.time()
    client = SecClient(sec_user_agent())

    progress(0.01, "종목 목록을 받는 중")
    sec_tickers = fetch_sec_tickers(client)
    cik_map = dict(zip(sec_tickers["ticker"], sec_tickers["cik"]))
    try:
        uni, source, universe_date = fetch_universe(universe_path)
    except Exception as e:
        print(f"보관한 목록도 쓰지 못해 SEC 목록으로 진행: {type(e).__name__}: {e}", flush=True)
        universe_date = None
        uni = sec_tickers[sec_tickers["exchange"].isin(["Nasdaq", "NYSE", "NYSE American", "NYSE MKT"])].copy()
        uni["price"] = np.nan
        uni["market_cap"] = np.nan
        uni["gics"] = "Unclassified"
        uni["industry"] = ""
        uni["foreign"] = False
        source = "fallback"
    uni["cik"] = uni["ticker"].map(cik_map)
    uni = drop_non_common(uni[uni["cik"].notna()], cik_map).copy()

    frame, series = fetch_frames(client, set(uni["cik"].astype(int)), progress, today=today)

    if source == "fallback":
        prices = fetch_prices_fallback(uni["ticker"].tolist(), progress)
        uni["price"] = uni["ticker"].map(prices)
        uni = uni[uni["price"] > 0]

    progress(0.90, "지표 계산 중")
    rows_by_cik = {}
    for row in uni.itertuples(index=False):
        rows_by_cik.setdefault(int(row.cik), []).append(row)   # 보통주·우선주 등 같은 회사 여러 티커

    # 주식 수가 크게 바뀐 회사만 Yahoo에서 분할 기록을 확인
    now_shares = {c: rows[0].market_cap / rows[0].price for c, rows in rows_by_cik.items()
                  if rows[0].price and not pd.isna(rows[0].market_cap)}
    suspects = [c for c, flows_c, _ in iter_companies(frame, series)
                if c in rows_by_cik and split_suspect(c, flows_c, now_shares.get(c))]
    progress(0.92, f"액면분할 확인 중: {len(suspects):,}개 회사")
    found = sp.fetch_many([rows_by_cik[c][0].ticker for c in suspects])
    split_map = {c: found.get(rows_by_cik[c][0].ticker) for c in suspects}

    records, errors = [], []
    for cik, flows_c, insts_c in iter_companies(frame, series):
        for row in rows_by_cik.get(cik, []):
            mcap = row.market_cap
            if pd.isna(mcap):
                # 대체 경로: 주가 × 희석주식수로 시총 추정
                sh = company_flow(flows_c, "shares", cik, FLOW_A["shares"][0])[0]
                mcap = row.price * sh[-1][2] if sh else np.nan
                if pd.isna(mcap) or mcap < MIN_CAP:
                    continue
            try:
                m = compute_company(cik, flows_c, insts_c, split_map.get(cik), now_shares.get(cik))
            except Exception as e:
                errors.append(f"{row.ticker} {type(e).__name__}: {e}")
                m = None
            if not m:
                continue
            m["split_unknown"] = cik in split_map and split_map[cik] is None
            if m["split_unknown"] or not -0.9 <= m["shares_5y"] <= 9:     # 분할이나 단위 오류와 구분할 수 없음
                m["shares_5y"] = np.nan
            m.update({"ticker": row.ticker, "name": clean_name(row.name), "cik": cik, "price": row.price,
                      "market_cap": mcap, "gics": row.gics, "industry": row.industry, "foreign": bool(row.foreign)})
            records.append(m)
    del frame
    gc.collect()
    fill_interest_cover(client, records)

    if errors:
        print(f"계산하지 못한 종목 {len(errors)}개. 예: {errors[:3]}", flush=True)
    df = pd.DataFrame(records)
    if df.empty:
        raise RuntimeError("재무 데이터를 계산한 종목이 없습니다. 잠시 후 다시 시도해 주세요.")

    df["gics_ko"] = df["gics"].map(lambda g: GICS_KO.get(g, "미분류"))
    df["cyclical"] = df["industry"].str.lower().map(lambda s: any(k in s for k in CYCLICAL_KEYWORDS))

    tnx = treasury_yield()
    market = add_valuation(df, tnx)

    now = dt.datetime.now(ZoneInfo("Asia/Seoul"))
    meta = {
        "time_kst": now.strftime("%Y-%m-%d %H:%M"),
        "timestamp": now.timestamp(),
        "source": source,
        "universe_date": universe_date,
        "universe": int(len(uni)),
        "evaluated": int(len(df)),
        "minutes": round((time.time() - started) / 60, 1),
        "price_time": now.strftime("%Y-%m-%d %H:%M"),
        "market": market,
        "tnx": tnx,
    }
    progress(1.0, "스캔 완료")
    return df, meta


def refresh_prices(payload, universe_path=None):
    """재무 자료는 그대로 두고 주가와 시가총액만 새로 받아 지표를 다시 계산. (DataFrame, meta)"""
    df = pd.DataFrame(payload["rows"], columns=payload["cols"])
    df = drop_non_common(df, dict(zip(df["ticker"], df["cik"]))).reset_index(drop=True)
    uni, source, universe_date = fetch_universe(universe_path, 0)
    uni = uni.set_index("ticker")
    hit = df["ticker"].isin(uni.index)
    if hit.mean() < 0.8:
        raise RuntimeError(f"새 주가를 받은 종목이 {hit.mean():.0%}뿐입니다")
    for c in ("price", "market_cap"):
        df[c] = pd.to_numeric(df["ticker"].map(uni[c])).where(hit).fillna(pd.to_numeric(df[c]))
    meta = dict(payload["meta"])
    meta["evaluated"] = len(df)
    meta["source"], meta["universe_date"] = source, universe_date
    meta["tnx"] = treasury_yield() or meta.get("tnx")
    meta["market"] = add_valuation(df, meta["tnx"])
    meta["price_time"] = dt.datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M")
    return df, meta


# ──────────────────────────────────────────────────────────────
# 웹페이지용 저장 형식 (열 이름 한 번 + 값 배열, 소수는 유효숫자 5자리)
# ──────────────────────────────────────────────────────────────
EXPORT_COLS = [
    "ticker", "name", "cik", "price", "market_cap", "tier", "gics_ko", "industry", "cyclical",
    "per", "peg", "lynch_ratio", "eps_cagr", "cagr_years", "eps_ttm", "eps_ttm_growth",
    "eps_q_growth", "eps_q_growth_prev", "rev_q_growth", "rev_q_growth_prev", "rev_ttm_growth", "stage",
    "fcf_yield", "buyback", "buyback_yield", "shares_change", "dps", "div_yield", "payout", "div_streak",
    "gross_profit_margin", "gross_profit_margin_prev", "op_income_margin", "op_income_margin_prev",
    "net_income_margin", "net_income_margin_prev", "pretax_margin", "pretax_margin_prev", "nonop_share",
    "pbr", "net_cash_ratio", "debt_to_equity", "debt_share", "short_debt_share", "debt_growth",
    "current_ratio", "quick_ratio", "receivables_growth", "inventory_growth", "dso", "capex_growth",
    "industry_per", "per_vs_industry", "pretax_rank", "data_end", "balance_date", "q_eps", "q_rev",
    # 대가 판정
    "guru", *[f"guru_{k}" for k in guru.LENSES], "foreign", "split_fixed", "split_unknown", "unit",
    "eps_years", "eps_pos", "eps_down", "eps3", "eps10_first", "eps10_last", "div_years", "roe_years", "roe_avg", "roe_min",
    "pe3", "nca", "ltd", "ncav", "ocf", "fcf", "equity", "cash_total", "debt", "shares_now", "oe_low", "oe_high",
    "oe_low_yield", "oe_high_yield", "ebit", "ev_add", "capital", "ey", "roc", "gb_rank", "fscore",
    "sbc", "fcf_sbc_yield", "shares_5y", "int_cover", "intang", "preferred", "tangible", "ptbv",
    "bank", "efficiency", "rotce",
]


def _clean(x):
    if x is None:
        return None
    if isinstance(x, (bool, np.bool_)):
        return bool(x)
    if isinstance(x, (int, np.integer)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        x = float(x)
        return None if not np.isfinite(x) else float(f"{x:.5g}")
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, str):
        return x
    try:
        return None if pd.isna(x) else x
    except Exception:
        return x


def export_payload(df, meta):
    cols = [c for c in EXPORT_COLS if c in df.columns]
    rows = [[_clean(v) for v in rec] for rec in df[cols].itertuples(index=False, name=None)]
    return {"meta": meta, "cols": cols, "rows": rows}
