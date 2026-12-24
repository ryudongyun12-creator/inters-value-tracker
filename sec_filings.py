# -*- coding: utf-8 -*-
"""
INTERS 가치투자 트래커: SEC 공시 목록 (연차·분기 보고서, 수시 공시, 주주총회 자료, 내부자 거래)

웹페이지는 종목을 열 때 SEC에서 공시 목록을 바로 받습니다. 여기서 저장하는 파일은 SEC가 브라우저 요청을 막거나
응답하지 않을 때 쓰는 예비본입니다. 웹페이지가 두 자료를 같은 코드로 읽도록 SEC 응답과 같은 열 구조로 저장합니다.
"""

import datetime as dt

URL = "https://data.sec.gov/submissions/CIK{:010d}.json"
KEEP = ["form", "filingDate", "reportDate", "accessionNumber", "primaryDocument", "items"]
# 종류별 저장 개수 (내부자 거래와 수시 공시가 많은 회사도 연차보고서가 빠지지 않게 종류마다 따로 셉니다)
LIMITS = {
    "10-K": 5, "10-K/A": 2, "20-F": 5, "20-F/A": 2, "40-F": 5, "40-F/A": 2,
    "10-Q": 6, "10-Q/A": 2, "8-K": 15, "8-K/A": 3, "6-K": 15, "DEF 14A": 3, "4": 15,
}


def compact(js):
    """SEC 응답에서 화면에 쓰는 공시만 남김. 최신순은 SEC 응답 순서를 그대로 따릅니다."""
    recent = ((js or {}).get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    seen, idx = {}, []
    for i, form in enumerate(forms):
        if form not in LIMITS or seen.get(form, 0) >= LIMITS[form]:
            continue
        seen[form] = seen.get(form, 0) + 1
        idx.append(i)
    out = {k: [recent[k][i] for i in idx] for k in KEEP if len(recent.get(k) or []) == len(forms)}
    out["fetched"] = dt.date.today().isoformat()
    return out


def fetch_filings(client, cik):
    """공시 목록. 받지 못했거나 해당 공시가 없으면 None."""
    js = client.get_json(URL.format(int(cik)))
    out = compact(js) if js else None
    return out if out and out.get("form") else None
