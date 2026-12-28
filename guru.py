# -*- coding: utf-8 -*-
"""
INTERS 가치투자 트래커: 투자 대가 일곱 관점과 은행 관점 판정

기준마다 1(충족), 0(미충족), N(자료 없음), X(해당 없음)을 붙여 문자열로 저장합니다. 예: guru_graham = "11N10110"
순서는 docs/index.html의 LENSES와 같아야 합니다. 관점끼리 점수를 합치지 않습니다.
"""

import datetime as dt

import numpy as np

GRAHAM_CAP = 2e9          # 그레이엄 규모 기준 (원래 수치는 연 매출 1억 달러. 해설자 츠바이크가 제안한 시가총액 20억 달러)
BUFFETT_DEBT = 0.5        # 버핏 부채 비중 상한 (원문은 '부채가 거의 없음', 여기서 정한 값)
GREENBLATT_TOP = 0.10     # 그린블라트 합산 순위 상위 비율 (여기서 정한 값)
LOW_PBR = 0.20            # 피오트로스키 적용 대상: PBR 하위 20%
LENSES = ["lynch", "graham", "ncav", "buffett", "greenblatt", "neff", "piotroski", "bank"]
# 금융회사에는 부채·현금흐름·유동자산 기준을 적용할 수 없는 관점. 남은 기준만으로는 쉽게 통과하므로 결론을 내지 않음
NOT_FOR_FIN = ["lynch", "graham", "buffett", "neff"]


def ok(x):
    return x is not None and not (isinstance(x, float) and not np.isfinite(x))


def _t(need, test):
    """필요한 값이 하나라도 없으면 N."""
    if not all(ok(x) for x in need):
        return "N"
    return "1" if test() else "0"


def market_stats(df):
    """시장 전체와 비교하는 기준값."""
    pos = df.loc[df["per"] > 0, "per"]
    tr = (df["per"] / ((df["eps_cagr"] + df["div_yield"]) * 100)).where((df["eps_cagr"] + df["div_yield"]) > 0)
    pbr = df.loc[df["pbr"] > 0, "pbr"]
    f = lambda x: float(x) if ok(float(x)) else None
    bank = df[df["bank"]]
    return {"bank_eff": f(bank["efficiency"].median()), "bank_rotce": f(bank["rotce"].median()),
            "bank_ptbv": f(bank["ptbv"].median()), "per": f(pos.median()), "tr": f(tr[tr > 0].median()), "low_pbr": f(pbr.quantile(LOW_PBR))}


def greenblatt_rank(df):
    """영업이익 ÷ 기업가치, 영업이익 ÷ 투입자본 순위의 합. 값은 상위 비율(0에 가까울수록 좋음)."""
    use = (~df["gics_ko"].isin(["금융", "유틸리티"])) & (~df["foreign"].fillna(False).astype(bool))
    use &= (df["ey"] > 0) & (df["roc"] > 0)
    s = df["ey"].where(use).rank(ascending=False) + df["roc"].where(use).rank(ascending=False)
    return s.rank(pct=True)


def judge(r, mk, tnx):
    g = r.get
    fin = g("gics_ko") == "금융"
    util = g("gics_ko") == "유틸리티"
    out = {}

    out["lynch"] = "".join([
        "0" if ok(g("eps_ttm")) and g("eps_ttm") <= 0 else _t([g("peg")], lambda: g("peg") <= 1),
        _t([g("eps_cagr")], lambda: 0 < g("eps_cagr") <= 0.25),
        "X" if fin else _t([g("debt_share")], lambda: g("debt_share") <= 0.25),
        "X" if fin else _t([g("inventory_growth"), g("rev_ttm_growth")],
                           lambda: g("inventory_growth") <= g("rev_ttm_growth") + 0.10),
    ])

    n = g("eps_years") or 0
    ten = [g("eps10_first"), g("eps10_last")]
    loss = ok(g("eps_pos")) and g("eps_pos") < n
    out["graham"] = "".join([
        _t([g("market_cap")], lambda: g("market_cap") >= GRAHAM_CAP),
        "X" if fin else _t([g("current_ratio")], lambda: g("current_ratio") >= 2),
        "X" if fin else _t([g("nca"), g("ltd")], lambda: g("ltd") <= g("nca")),
        "0" if loss else ("1" if n >= 10 else "N"),
        "N" if n < 10 else ("1" if (g("div_years") or 0) >= 10 else "0"),
        _t(ten, lambda: ten[0] > 0 and ten[1] / ten[0] >= 4 / 3),
        "0" if ok(g("eps3")) and g("eps3") <= 0 else _t([g("pe3")], lambda: g("pe3") <= 15),
        "0" if (ok(g("eps3")) and g("eps3") <= 0) or (ok(g("equity")) and g("equity") <= 0)
        else _t([g("pe3"), g("pbr")], lambda: g("pe3") * g("pbr") <= 22.5),
    ])

    out["ncav"] = "XX" if fin else "".join([
        _t([g("ncav"), g("market_cap")], lambda: g("ncav") > 0 and g("market_cap") <= g("ncav") * 2 / 3),
        _t([g("ocf")], lambda: g("ocf") > 0),
    ])

    roe_ok = (g("roe_years") or 0) >= 10
    out["buffett"] = "".join([
        _t([g("roe_avg")], lambda: g("roe_avg") > 0.20) if roe_ok else "N",
        _t([g("roe_min")], lambda: g("roe_min") >= 0.15) if roe_ok else "N",
        "X" if fin else _t([g("debt_share")], lambda: g("debt_share") <= BUFFETT_DEBT)
        if not (ok(g("equity")) and g("equity") <= 0) else "0",
        "X" if fin else _t([g("oe_low_yield"), tnx], lambda: g("oe_low_yield") >= tnx),
    ])

    if fin or util or g("foreign"):
        out["greenblatt"] = "X"
    elif ok(g("ebit")) and g("ebit") <= 0:
        out["greenblatt"] = "0"
    else:
        out["greenblatt"] = _t([g("gb_rank")], lambda: g("gb_rank") <= GREENBLATT_TOP)

    gd = (g("eps_cagr") + (g("div_yield") or 0)) if ok(g("eps_cagr")) else None
    out["neff"] = "".join([
        "0" if ok(g("eps_ttm")) and g("eps_ttm") <= 0 else _t([g("per"), mk["per"]], lambda: 0.4 <= g("per") / mk["per"] <= 0.6),
        _t([g("eps_cagr")], lambda: 0.07 <= g("eps_cagr") <= 0.20),
        _t([g("per"), gd, mk["tr"]], lambda: gd > 0 and g("per") / (gd * 100) <= mk["tr"] / 2),
        "X" if fin else _t([g("fcf")], lambda: g("fcf") > 0),
    ])

    out["piotroski"] = "X" * 9 if fin else (g("fscore") or "N" * 9)

    # 은행: 이 사이트에 있는 은행의 중앙값과 비교. 유형자본이 0 이하면 미충족
    neg = ok(g("tangible")) and g("tangible") <= 0
    out["bank"] = "XXX" if not g("bank") else "".join([
        _t([g("efficiency"), mk["bank_eff"]], lambda: g("efficiency") <= mk["bank_eff"]),
        "0" if neg else _t([g("rotce"), mk["bank_rotce"]], lambda: g("rotce") >= mk["bank_rotce"]),
        "0" if neg else _t([g("ptbv"), mk["bank_ptbv"]], lambda: g("ptbv") <= mk["bank_ptbv"]),
    ])
    return out


def verdict(lens, s, r, mk):
    """관점 전체의 결론: 1 충족, 0 미충족, N 자료 부족, X 해당 없음. 0이 하나라도 있으면 자료가 비어도 미충족."""
    if set(s) == {"X"} or (lens in NOT_FOR_FIN and r.get("gics_ko") == "금융"):
        return "X"
    if lens == "ncav":
        return s[0]
    if lens == "piotroski":
        low = ok(r.get("pbr")) and r["pbr"] > 0 and ok(mk["low_pbr"]) and r["pbr"] <= mk["low_pbr"]
        if not low:
            return "N" if not ok(r.get("pbr")) and not (ok(r.get("equity")) and r["equity"] <= 0) else "X"
        if s.count("1") >= 8:
            return "1"
        return "N" if s.count("1") + s.count("N") >= 8 else "0"
    if "0" in s:
        return "0"
    return "N" if "N" in s else "1"


def add_judgments(df, tnx):
    """판정 열을 붙이고 시장 기준값을 돌려줌."""
    mk = market_stats(df)
    df["gb_rank"] = greenblatt_rank(df)
    rows = [{k: (None if isinstance(v, float) and not np.isfinite(v) else v) for k, v in r.items()}
            for r in df.to_dict("records")]
    res = {f"guru_{k}": [] for k in LENSES}
    final = []
    for r in rows:
        j = judge(r, mk, tnx)
        for k in LENSES:
            res[f"guru_{k}"].append(j[k])
        final.append("".join(verdict(k, j[k], r, mk) for k in LENSES))
    for k, v in res.items():
        df[k] = v
    df["guru"] = final        # LENSES 순서의 결론 8글자
    return mk


def snapshot(df, mk, spy):
    """판정 기록과 시장 온도 한 줄. 나중에 관점별 수익률을 확인하려고 매주 저장합니다."""
    sect = df[df["per"] > 0].groupby("gics_ko")["per"].median()
    picks = {}
    for i, k in enumerate(LENSES):
        hit = df[df["guru"].str[i] == "1"]
        picks[k] = [[t, float(f"{p:.5g}"), float(f"{c:.5g}")] for t, p, c in zip(hit["ticker"], hit["price"], hit["market_cap"])]
    return {"date": dt.date.today().isoformat(), "spy": spy, "per": round(mk["per"], 2) if mk["per"] else None,
            "sector_per": {k: round(float(v), 2) for k, v in sect.items()}, "picks": picks}
