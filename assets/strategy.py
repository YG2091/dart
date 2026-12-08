#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DART 공시로 종목을 고르고, 매수·매도 시점을 정하는 규칙 엔진.

    python3 strategy.py analyze 카카오                       # 한 종목: 점수·적정가·매수 판단
    python3 strategy.py analyze 카카오 --avg-cost 41000 --peak 52000   # 보유 중이면 매도 판단까지
    python3 strategy.py screen --market kospi --top-mcap 100 --pick 10 # 시가총액 상위 100개에서 10개 고르기
    python3 strategy.py evaluate facts.json [--avg-cost N --peak N]    # 네트워크 없이, 모아 둔 사실로만 판단

흐름은 세 단계로 나뉜다. 단계마다 입력과 출력이 JSON이라 따로 시험하고 다시 쓸 수 있다.

1. collect(): DART(재무제표·배당·주식 수·최대주주·임원/5% 보고·공시 목록)와 KRX 종가에서 '사실'만 모은다.
2. evaluate(): 사실 → 제외 사유, 4개 요인 점수(질·성장·가치·주주/신호), S-RIM 적정가 3단, 등급. 네트워크를 쓰지 않는다.
3. decide(): 평가 + (보유 중이면) 평균 단가·고점 → 매수 계획(분할·비중) 또는 매도 신호.

규칙과 숫자의 근거는 references/strategy.md에 있다. 이 파일의 기본값(PARAMS)과 문서가 같아야 한다.
이 엔진은 공시 숫자를 규칙대로 계산한 참고 자료다. 투자 권유가 아니며 판단과 손익의 책임은 투자자에게 있다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

VIEW_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="

# ── 기본 매개변수 (references/strategy.md 표와 같다) ───────────────────────────

PARAMS: dict[str, Any] = {
    "required_return": 0.08,     # S-RIM 요구수익률 r. BBB- 회사채 5년 금리 수준. 금리가 바뀌면 고친다
    "weights": {"quality": 0.30, "growth": 0.20, "value": 0.30, "shareholder": 0.20},
    "grade_a": 70,               # 이 점수 이상 + 제외 사유 없음 → 매수 후보(A)
    "grade_b": 60,               # 이 점수 이상 → 관심(B). 그 아래는 C(보지 않는다)
    "exit_score": 50,            # 보유 종목 점수가 이 아래로 내려가면 펀더멘털 이탈 매도
    "max_debt_ratio": 300.0,     # 부채비율(%) 상한. 금융업은 보지 않는다
    "dilution_limit": 2,         # 1년 안의 희석성 자금조달(유증·CB·BW·EB) 건수가 이 이상이면 제외
    "stop_loss": 0.15,           # 평균 단가 대비 -15%: 펀더멘털이 나빠졌으면 손절
    "hard_stop": 0.25,           # 평균 단가 대비 -25%: 이유를 묻지 않고 손절
    "trail_start": 0.30,         # +30% 이익이 나면 추적 손절을 켠다
    "trail_drop": 0.20,          # 켜진 뒤 고점 대비 -20%면 매도
    "tranches": [0.4, 0.3, 0.3], # 분할 매수 비율
    "add_drop": 0.10,            # 2차 매수: 1차 단가에서 10% 더 내렸고 펀더멘털이 그대로일 때
    "max_weight_a": 0.10,        # 종목 하나 최대 비중 (A 등급)
    "max_weight_b": 0.05,        # B 등급은 절반
    "max_positions": 15,
    "sector_cap": 0.30,
}

# ── 공시 제목으로 사건 분류 ───────────────────────────────────────────────
# 제목만 본다(원문을 읽지 않는다). 그래서 강도 판단은 보수적으로: 치명은 제외, 희석은 건수로, 호재는 가점만.

SEVERE = ("횡령", "배임", "회생절차", "파산", "부도발생", "은행거래정지", "영업정지", "상장폐지", "상장적격성",
          "관리종목", "감사의견거절", "의견거절", "부적정", "감사범위제한", "한정의견", "불성실공시법인지정",
          "자본잠식", "해산사유", "매매거래정지")
DILUTION = ("유상증자결정", "전환사채권발행결정", "신주인수권부사채권발행결정", "교환사채권발행결정")
NEGATIVE = ("감자결정", "최대주주변경", "소송등의제기", "소송등의 제기", "손상차손", "자기주식처분결정")
BUYBACK = ("자기주식취득결정", "자기주식취득신탁계약체결결정", "주식소각결정", "자기주식소각결정")
POSITIVE = ("현금ㆍ현물배당결정", "현금배당결정", "단일판매ㆍ공급계약체결", "무상증자결정", "기업가치제고계획")

FINANCIAL_SECTOR = ("금융", "은행", "보험", "증권", "신탁", "여신")


def classify_filing(report_nm: str) -> str | None:
    """공시 제목 → severe·dilution·buyback·negative·positive 중 하나(없으면 None).

    '[기재정정]'·'[첨부정정]' 같은 접두어와 공백은 떼고 본다. 정정 공시도 같은 사건이라 같은 종류로 센다.
    철회 공시는 사건이 취소된 것이라 세지 않는다.
    """
    nm = re.sub(r"\[[^\]]*\]", "", str(report_nm or "")).replace(" ", "")
    if "철회" in nm:
        return None
    for kind, words in (("severe", SEVERE), ("dilution", DILUTION), ("buyback", BUYBACK),
                        ("negative", NEGATIVE), ("positive", POSITIVE)):
        if any(w.replace(" ", "") in nm for w in words):
            return kind
    return None


# ── 숫자 도우미 ──────────────────────────────────────────────────────────

def num(v: Any) -> float | None:
    """DART 문자열 숫자('1,234', '-', '(123)') → float. 비면 None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "N/A") or set(s) == {"#"}:
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        x = float(s)
    except ValueError:
        return None
    return -x if neg else x


def lerp(x: float | None, lo: float, hi: float) -> float | None:
    """x가 lo면 0점, hi면 100점, 사이는 직선. lo > hi면 작을수록 좋은 지표다. x가 없으면 None."""
    if x is None:
        return None
    t = (x - lo) / (hi - lo)
    return round(max(0.0, min(1.0, t)) * 100, 1)


def avg(xs: list[float | None]) -> float | None:
    ys = [x for x in xs if x is not None]
    return round(sum(ys) / len(ys), 1) if ys else None


def pct(cur: float | None, prv: float | None) -> float | None:
    """증가율(%). 전기가 0 이하이면 비율이 뜻이 없어 None (적자 → 흑자 전환은 별도로 다룬다)."""
    if cur is None or prv is None or prv <= 0:
        return None
    return round((cur - prv) / prv * 100, 1)


# ── 1단계: 사실 모으기 (네트워크) ──────────────────────────────────────────

ACC = {   # account_id 우선, 없으면 이름. 회사마다 이름이 달라 id로 고정한다
    "revenue": (("ifrs-full_Revenue",), ("매출액", "영업수익", "수익(매출액)", "매출")),
    "op": (("dart_OperatingIncomeLoss",), ("영업이익", "영업이익(손실)")),
    "np": (("ifrs-full_ProfitLoss",), ("당기순이익", "당기순이익(손실)", "분기순이익", "반기순이익")),
    "np_parent": (("ifrs-full_ProfitLossAttributableToOwnersOfParent",), ("지배기업의 소유주에게 귀속되는 당기순이익",)),
    "assets": (("ifrs-full_Assets",), ("자산총계",)),
    "liabilities": (("ifrs-full_Liabilities",), ("부채총계",)),
    "equity": (("ifrs-full_Equity",), ("자본총계",)),
    "equity_parent": (("ifrs-full_EquityAttributableToOwnersOfParent",), ("지배기업의 소유주에게 귀속되는 자본",)),
    "capital": (("ifrs-full_IssuedCapital",), ("자본금",)),
    "ocf": (("ifrs-full_CashFlowsFromUsedInOperatingActivities",), ("영업활동현금흐름", "영업활동으로 인한 현금흐름")),
    "capex": (("ifrs-full_PurchaseOfPropertyPlantAndEquipment",), ("유형자산의 취득",)),
}
SJ = {"revenue": ("IS", "CIS"), "op": ("IS", "CIS"), "np": ("IS", "CIS"), "np_parent": ("IS", "CIS"),
      "assets": ("BS",), "liabilities": ("BS",), "equity": ("BS",), "equity_parent": ("BS",), "capital": ("BS",),
      "ocf": ("CF",), "capex": ("CF",)}


def pick_accounts(items: list[dict], col: str) -> dict[str, float | None]:
    """fnlttSinglAcntAll 행 → {계정: 값}. col은 thstrm_amount·frmtrm_amount 등."""
    out: dict[str, float | None] = {}
    for key, (ids, names) in ACC.items():
        rows = [r for r in items if r.get("sj_div") in SJ[key]]
        hit = next((r for r in rows if r.get("account_id") in ids), None)
        if hit is None:
            hit = next((r for r in rows if str(r.get("account_nm", "")).strip() in names), None)
        out[key] = num(hit.get(col)) if hit else None
    if out["np_parent"] is None:
        out["np_parent"] = out["np"]
    if out["equity_parent"] is None:
        out["equity_parent"] = out["equity"]
    return out


def _statements(client, corp_code: str, year: str, reprt: str) -> tuple[list[dict], str | None]:
    for fs in ("CFS", "OFS"):
        d = client.get_financial_statements(corp_code, year, reprt, fs)
        if d.get("status") == "000" and d.get("list"):
            return d["list"], {"CFS": "연결", "OFS": "별도"}[fs]
    return [], None


def _rows(client, endpoint: str, **params) -> list[dict]:
    d = client._get(endpoint, **params)
    return d.get("list", []) if d.get("status") == "000" else []


def collect(corp: dict, client=None, price_fn: Callable[[str], dict | None] | None = None,
            today: dt.date | None = None) -> dict:
    """한 회사의 판단 재료를 DART·KRX에서 모은다. corp는 corp_registry의 상장사 행(corp_code·stock_code 등).

    호출 수는 회사당 약 12회다(DART 일 2만 건 한도 → 하루 1,500개 남짓까지 돌 수 있다).
    """
    if client is None:
        from dart_client import DartClient
        client = DartClient(timeout=15)
    if price_fn is None:
        from price import get_prev_close
        price_fn = get_prev_close
    today = today or dt.date.today()
    cc, fm = corp["corp_code"], int(corp.get("fiscal_month") or 12)
    facts: dict[str, Any] = {"corp": {k: corp.get(k) for k in ("corp_name", "stock_code", "corp_code", "market", "sector")},
                             "asof": today.isoformat(), "sources": []}

    # (1) 최근 사업보고서: 당기·전기·전전기 3개년이 한 번에 온다
    fy_rep = client.latest_periodic_report(cc, fiscal_month=fm, lookback_days=500, annual_only=True)
    if not fy_rep:
        raise LookupError(f"{corp.get('corp_name')}: 최근 사업보고서가 없다")
    items, basis = _statements(client, cc, fy_rep["bsns_year"], "11011")
    if not items:
        raise LookupError(f"{corp.get('corp_name')}: 사업보고서 재무제표가 없다")
    facts["basis"] = basis
    facts["annual"] = {"year": fy_rep["bsns_year"],
                       "cur": pick_accounts(items, "thstrm_amount"),
                       "prev": pick_accounts(items, "frmtrm_amount"),
                       "prev2": pick_accounts(items, "bfefrmtrm_amount")}
    facts["sources"].append({"what": f"사업보고서 {fy_rep['label']}", "url": VIEW_URL + fy_rep["rcept_no"]})
    currency = sorted({r.get("currency") for r in items if r.get("currency")} - {"KRW"})
    if currency:
        facts["currency"] = currency

    # (2) 최근 정기보고서가 사업보고서보다 새것이면 누적치로 최근 4분기(TTM)를 만든다
    rep = client.latest_periodic_report(cc, fiscal_month=fm)
    facts["ttm"] = None
    if rep and rep["reprt_code"] != "11011":
        qi, _ = _statements(client, cc, rep["bsns_year"], rep["reprt_code"])
        if qi:
            cum_col = "thstrm_add_amount" if any(r.get("thstrm_add_amount") for r in qi) else "thstrm_amount"
            prv_col = "frmtrm_add_amount" if any(r.get("frmtrm_add_amount") for r in qi) else "frmtrm_q_amount"
            cur_cum, prv_cum = pick_accounts(qi, cum_col), pick_accounts(qi, prv_col)
            bs_now = pick_accounts(qi, "thstrm_amount")
            # 현금흐름표는 누적이라 thstrm_amount가 곧 누적이고, 전년 누적은 frmtrm_amount다
            cf_cur, cf_prv = pick_accounts(qi, "thstrm_amount"), pick_accounts(qi, "frmtrm_amount")
            facts["ttm"] = {"label": rep["label"], "cum": cur_cum, "cum_prev": prv_cum, "bs": bs_now,
                            "cf_cum": cf_cur, "cf_cum_prev": cf_prv}
            facts["sources"].append({"what": f"{rep['report_nm']}", "url": VIEW_URL + rep["rcept_no"]})
    latest = rep or fy_rep

    # (3) 주식 수·자기주식 (최근 정기보고서 기준)
    so = _rows(client, "stockTotqySttus.json", corp_code=cc, bsns_year=latest["bsns_year"], reprt_code=latest["reprt_code"])
    common = next((r for r in so if str(r.get("se", "")).strip() == "보통주"), None)
    facts["shares"] = {"issued": num(common.get("istc_totqy")) if common else None,
                       "treasury": num(common.get("tesstk_co")) if common else None,
                       "float": num(common.get("distb_stock_co")) if common else None}

    # (4) 배당 (사업보고서): 주당 현금배당금 당기·전기
    dv = _rows(client, "alotMatter.json", corp_code=cc, bsns_year=fy_rep["bsns_year"], reprt_code="11011")
    dps = next((r for r in dv if "주당 현금배당금" in str(r.get("se", "")) and "보통" in str(r.get("stock_knd", "보통"))), None)
    payout = next((r for r in dv if "현금배당성향" in str(r.get("se", ""))), None)
    facts["dividend"] = {"dps": num(dps.get("thstrm")) if dps else None,
                         "dps_prev": num(dps.get("frmtrm")) if dps else None,
                         "payout": num(payout.get("thstrm")) if payout else None}

    # (5) 최대주주 + 특수관계인 합계 지분율: 기초 → 기말
    hs = _rows(client, "hyslrSttus.json", corp_code=cc, bsns_year=latest["bsns_year"], reprt_code=latest["reprt_code"])
    tot = [r for r in hs if str(r.get("nm", "")).strip() == "계" and "보통" in str(r.get("stock_knd", "보통"))]
    facts["holders"] = ({"begin": num(tot[0].get("bsis_posesn_stock_qota_rt")),
                         "end": num(tot[0].get("trmend_posesn_stock_qota_rt"))} if tot else None)

    # (6) 최근 180일 임원·주요주주 매매, 5% 보고
    since = (today - dt.timedelta(days=180)).strftime("%Y%m%d")
    ins = [r for r in _rows(client, "elestock.json", corp_code=cc) if str(r.get("rcept_dt", "")) >= since]
    facts["insiders"] = [{"date": r.get("rcept_dt"), "who": r.get("repror"), "pos": r.get("isu_exctv_ofcps"),
                          "change": num(r.get("sp_stock_lmp_irds_cnt"))} for r in ins]
    blk = [r for r in _rows(client, "majorstock.json", corp_code=cc) if str(r.get("rcept_dt", "")) >= since]
    facts["blocks"] = [{"date": r.get("rcept_dt"), "who": r.get("repror"), "change_pct": num(r.get("stkrt_irds")),
                        "reason": r.get("report_resn")} for r in blk]

    # (7) 최근 1년 공시 목록 → 사건 분류 (주요사항 B·거래소 I·외부감사 F·발행 C)
    bgn = (today - dt.timedelta(days=365)).strftime("%Y%m%d")
    events = []
    for page in range(1, 6):
        d = client.list_disclosures(cc, bgn_de=bgn, end_de=today.strftime("%Y%m%d"), page_no=page, page_count=100)
        rows = d.get("list", []) if d.get("status") == "000" else []
        for r in rows:
            kind = classify_filing(r.get("report_nm", ""))
            if kind:
                events.append({"date": r.get("rcept_dt"), "title": r.get("report_nm", "").strip(), "kind": kind,
                               "url": VIEW_URL + r.get("rcept_no", "")})
        if page >= int(d.get("total_page") or 1):
            break
    facts["events"] = events

    # (8) 전 거래일 KRX 종가
    px = price_fn(corp["stock_code"]) if corp.get("stock_code") else None
    facts["price"] = ({k: px.get(k) for k in ("date", "close", "w52_high", "w52_low")} if px else None)
    return facts


# ── 2단계: 평가 (네트워크 없음) ────────────────────────────────────────────

def derive(f: dict) -> dict:
    """사실 → 판단에 쓰는 지표. TTM이 있으면 TTM, 없으면 최근 연간."""
    a = f["annual"]
    cur, prv, prv2 = a["cur"], a["prev"], a["prev2"]
    t = f.get("ttm")
    if t:
        def ttm(k: str, src: str = "cum") -> float | None:
            c, p = t[src].get(k), t[src + "_prev"].get(k)
            return None if None in (cur.get(k), c, p) else cur[k] + c - p

        rev, op, np_, npp = ttm("revenue"), ttm("op"), ttm("np"), ttm("np_parent")
        ocf, capex = ttm("ocf", "cf_cum"), ttm("capex", "cf_cum")
        # 1년 전 TTM = 전년 사업보고서 + 전년 누적 − 전전년 누적. 전전년 누적은 없으니 전년 동기 누적 대비로 근사:
        # 성장률은 '누적 기간끼리' 비교한다 (같은 계절성).
        rev_g = pct(t["cum"].get("revenue"), t["cum_prev"].get("revenue"))
        op_g = pct(t["cum"].get("op"), t["cum_prev"].get("op"))
        bs = t["bs"]
        period = f"TTM({t['label']} 기준)"
    else:
        rev, op, np_, npp = cur.get("revenue"), cur.get("op"), cur.get("np"), cur.get("np_parent")
        ocf, capex = cur.get("ocf"), cur.get("capex")
        rev_g, op_g = pct(cur.get("revenue"), prv.get("revenue")), pct(cur.get("op"), prv.get("op"))
        bs = cur
        period = f"FY{a['year']}"
    eq_p, eq_p_prev = bs.get("equity_parent"), cur.get("equity_parent") if t else prv.get("equity_parent")
    avg_eq = (eq_p + eq_p_prev) / 2 if eq_p and eq_p_prev else eq_p
    roe = round(npp / avg_eq * 100, 1) if npp is not None and avg_eq and avg_eq > 0 else None

    # 3년 평균 ROE (최근에 3:2:1 가중) — S-RIM의 지속 ROE
    roes = []
    for x, y in ((cur, prv), (prv, prv2)):
        if x.get("np_parent") is not None and x.get("equity_parent") and y.get("equity_parent"):
            roes.append(x["np_parent"] / ((x["equity_parent"] + y["equity_parent"]) / 2) * 100)
    if prv2.get("np_parent") is not None and prv2.get("equity_parent"):
        roes.append(prv2["np_parent"] / prv2["equity_parent"] * 100)
    w = [3, 2, 1][: len(roes)]
    roe_hist = round(sum(r * k for r, k in zip(roes, w)) / sum(w), 1) if roes else None
    roe_sustain = roe if roe_hist is None else roe_hist if roe is None else round((roe + roe_hist) / 2, 1)

    sh = f.get("shares") or {}
    shares_out = (sh.get("issued") or 0) - (sh.get("treasury") or 0) or None
    px = (f.get("price") or {}).get("close")
    mcap = px * shares_out if px and shares_out else None
    debt_ratio = (round(bs["liabilities"] / bs["equity"] * 100, 1)
                  if bs.get("liabilities") is not None and bs.get("equity") and bs["equity"] > 0 else None)
    fcf = ocf - abs(capex) if ocf is not None and capex is not None else ocf
    rev_cagr = None
    if cur.get("revenue") and prv2.get("revenue") and prv2["revenue"] > 0 and cur["revenue"] > 0:
        rev_cagr = round(((cur["revenue"] / prv2["revenue"]) ** 0.5 - 1) * 100, 1)
    return {
        "period": period, "revenue": rev, "op": op, "np": np_, "np_parent": npp,
        "opm": round(op / rev * 100, 1) if op is not None and rev else None,
        "roe": roe, "roe_hist": roe_hist, "roe_sustain": roe_sustain,
        "rev_growth": rev_g, "op_growth": op_g, "rev_cagr_2y": rev_cagr,
        "op_turnaround": bool(t and (t["cum_prev"].get("op") or 0) <= 0 < (t["cum"].get("op") or 0)),
        "ocf": ocf, "fcf": fcf, "ocf_to_np": round(ocf / np_, 2) if ocf is not None and np_ and np_ > 0 else None,
        "debt_ratio": debt_ratio, "equity": bs.get("equity"), "equity_parent": eq_p, "capital": bs.get("capital"),
        "shares_out": shares_out, "price": px, "mcap": mcap,
        "per": round(mcap / npp, 1) if mcap and npp and npp > 0 else None,
        "pbr": round(mcap / eq_p, 2) if mcap and eq_p and eq_p > 0 else None,
        "fcf_yield": round(fcf / mcap * 100, 1) if mcap and fcf is not None else None,
        "div_yield": round(f["dividend"]["dps"] / px * 100, 2) if px and (f.get("dividend") or {}).get("dps") else None,
        "op_losses_3y": sum(1 for x in (cur, prv, prv2) if x.get("op") is not None and x["op"] < 0),
    }


def srim(equity_parent: float | None, roe_pct: float | None, shares: float | None, r: float) -> dict | None:
    """S-RIM 적정가 3단. 초과이익(ROE−r)×자본이 영원히(w=1)·10%씩(0.9)·20%씩(0.8) 줄어든다고 볼 때의 주당 가치.

    V = B + B×(ROE−r)×w / (1+r−w). ROE가 r보다 낮으면 세 값의 순서가 뒤집히므로 낮은 값부터 정렬한다.
    """
    if not equity_parent or equity_parent <= 0 or roe_pct is None or not shares:
        return None
    roe = roe_pct / 100
    vals = {w: (equity_parent + equity_parent * (roe - r) * w / (1 + r - w)) / shares for w in (0.8, 0.9, 1.0)}
    lo, mid, hi = sorted(vals.values())
    return {"buy": round(lo), "fair": round(mid), "sell": round(hi), "roe_used": roe_pct, "r": r}


def exclusions(f: dict, m: dict, p: dict) -> list[str]:
    """하나라도 있으면 점수와 상관없이 매수하지 않고, 보유 중이면 매도한다."""
    out = []
    ev = f.get("events") or []
    for e in ev:
        if e["kind"] == "severe":
            out.append(f"치명 공시: {e['title']} ({e['date']})")
    dil = [e for e in ev if e["kind"] == "dilution"]
    if len(dil) >= p["dilution_limit"]:
        out.append(f"1년 안 희석성 자금조달 {len(dil)}건 (유증·CB·BW·EB)")
    if f.get("currency"):
        out.append(f"외화 공시({', '.join(f['currency'])}): 원화 기준 비교 불가")
    if m["equity"] is not None and m["equity"] <= 0:
        out.append("완전 자본잠식 (자본총계 ≤ 0)")
    elif m["equity"] and m["capital"] and m["equity"] < m["capital"]:
        out.append(f"부분 자본잠식 (자본총계 < 자본금, 잠식률 {round((1 - m['equity'] / m['capital']) * 100)}%)")
    if m["op_losses_3y"] >= 2 and (m["op"] is None or m["op"] < 0):
        out.append(f"영업손실 지속 (최근 3개 연도 중 {m['op_losses_3y']}년 적자, 최근도 적자)")
    sector = str((f.get("corp") or {}).get("sector") or "")
    if not any(s in sector for s in FINANCIAL_SECTOR) and m["debt_ratio"] is not None and m["debt_ratio"] > p["max_debt_ratio"]:
        out.append(f"부채비율 {m['debt_ratio']}% > {p['max_debt_ratio']:.0f}%")
    if m["np"] is not None and m["np"] > 0 and m["ocf"] is not None and m["ocf"] < 0:
        out.append("이익은 흑자인데 영업현금흐름이 적자 (이익의 질 의심)")
    return out


def factor_scores(f: dict, m: dict, val: dict | None) -> dict:
    """요인별 0~100점. 데이터가 없는 하위 지표는 빼고 평균한다(없다고 0점을 주지 않는다)."""
    financial = any(s in str((f.get("corp") or {}).get("sector") or "") for s in FINANCIAL_SECTOR)
    quality = avg([
        lerp(m["roe"], 0, 20),                                   # ROE 0% → 0점, 20% → 100점
        lerp(m["roe_hist"], 0, 20),
        None if financial else lerp(m["opm"], 0, 20),
        lerp(m["ocf_to_np"], 0.3, 1.2),                          # 현금이 이익을 따라오는가
        None if financial else lerp(m["debt_ratio"], 200, 30),   # 낮을수록 좋다
    ])
    growth = avg([
        lerp(m["rev_growth"], -10, 25),
        lerp(m["op_growth"], -20, 40) if m["op_growth"] is not None else (100.0 if m["op_turnaround"] else None),
        lerp(m["rev_cagr_2y"], -5, 20),
    ])
    upside = round((val["fair"] / m["price"] - 1) * 100, 1) if val and m["price"] else None
    value = avg([
        lerp(m["per"], 25, 6) if m["per"] else (0.0 if m["np_parent"] is not None and m["np_parent"] <= 0 else None),
        lerp(m["pbr"], 3.0, 0.5),
        lerp(upside, -30, 50),                                   # S-RIM 적정가 대비 상승 여력
        lerp(m["fcf_yield"], 0, 10),
    ])
    ev = f.get("events") or []
    n_buyback = sum(1 for e in ev if e["kind"] == "buyback")
    n_pos = sum(1 for e in ev if e["kind"] == "positive")
    n_neg = sum(1 for e in ev if e["kind"] in ("negative", "dilution"))
    ins_net = sum(x["change"] or 0 for x in f.get("insiders") or [])
    ins_buyers = len({x["who"] for x in f.get("insiders") or [] if (x["change"] or 0) > 0})
    ins_sellers = len({x["who"] for x in f.get("insiders") or [] if (x["change"] or 0) < 0})
    dv = f.get("dividend") or {}
    hold = f.get("holders") or {}
    sig = 50.0
    sig += min(n_buyback, 2) * 12                                # 자사주 매입·소각
    sig += min(n_pos, 2) * 4
    sig -= min(n_neg, 3) * 10
    sig += 10 if ins_buyers >= 2 and ins_net > 0 else 5 if ins_net > 0 else 0
    sig -= 10 if ins_sellers >= 2 and ins_net < 0 else 0
    if dv.get("dps") and dv.get("dps_prev") is not None:
        sig += 8 if dv["dps"] > dv["dps_prev"] else -8 if dv["dps"] < dv["dps_prev"] else 0
    sig += 5 if (m["div_yield"] or 0) >= 3 else 0
    if hold.get("begin") is not None and hold.get("end") is not None:
        sig += 5 if hold["end"] - hold["begin"] >= 1 else -5 if hold["end"] - hold["begin"] <= -1 else 0
    for b in f.get("blocks") or []:
        if b.get("change_pct") is not None:
            sig += 3 if b["change_pct"] > 0 else -3 if b["change_pct"] < 0 else 0
    shareholder = round(max(0.0, min(100.0, sig)), 1)
    return {"quality": quality, "growth": growth, "value": value, "shareholder": shareholder, "upside_pct": upside,
            "signals": {"buyback_filings": n_buyback, "positive_filings": n_pos, "negative_filings": n_neg,
                        "insider_net_shares": ins_net, "insider_buyers": ins_buyers, "insider_sellers": ins_sellers}}


def evaluate(f: dict, params: dict | None = None) -> dict:
    p = {**PARAMS, **(params or {})}
    m = derive(f)
    val = srim(m["equity_parent"], m["roe_sustain"], m["shares_out"], p["required_return"])
    fs = factor_scores(f, m, val)
    w = p["weights"]
    parts = {k: fs[k] for k in w if fs[k] is not None}
    total = round(sum(parts[k] * w[k] for k in parts) / sum(w[k] for k in parts), 1) if parts else None
    excl = exclusions(f, m, p)
    grade = "X" if excl else "A" if (total or 0) >= p["grade_a"] else "B" if (total or 0) >= p["grade_b"] else "C"
    return {"corp": f.get("corp"), "asof": f.get("asof"), "basis": f.get("basis"), "metrics": m, "valuation": val,
            "scores": {k: fs[k] for k in ("quality", "growth", "value", "shareholder")}, "total": total,
            "upside_pct": fs["upside_pct"], "signals": fs["signals"], "exclusions": excl, "grade": grade,
            "events": f.get("events") or [], "sources": f.get("sources") or [], "params": p}


# ── 3단계: 매수·매도 판단 ─────────────────────────────────────────────────

def buy_plan(ev: dict, p: dict) -> dict:
    """보유하지 않은 종목: 살지, 얼마에, 몇 번에 나눠, 얼마나."""
    m, val, g = ev["metrics"], ev["valuation"], ev["grade"]
    px = m["price"]
    if g == "X":
        return {"action": "제외", "why": ev["exclusions"]}
    if g == "C":
        return {"action": "관망", "why": [f"종합 점수 {ev['total']} < {p['grade_b']}"]}
    if not val or not px:
        return {"action": "관망", "why": ["적정가를 계산할 수 없다 (자본·ROE·주식 수·주가 중 빠짐)"]}
    cap = p["max_weight_a"] if g == "A" else p["max_weight_b"]
    weight = round(cap * min(1.0, max(0.5, (ev["total"] - p["grade_b"]) / (100 - p["grade_b"]) + 0.5)), 3)
    tr = p["tranches"]
    momentum = (m["op_growth"] or 0) > 0 or m["op_turnaround"]
    if px <= val["buy"]:
        action, first = "매수", tr[0]
        why = [f"주가 {px:,.0f}원 ≤ S-RIM 매수가 {val['buy']:,}원 (안전마진 확보)"]
    elif px <= val["fair"] and g == "A" and momentum:
        action, first = "소량 매수", round(tr[0] / 2, 2)
        why = [f"주가가 매수가({val['buy']:,})와 적정가({val['fair']:,}) 사이, A등급에 영업이익 증가 중"]
    else:
        action, first = "대기", 0.0
        why = [f"주가 {px:,.0f}원이 매수가 {val['buy']:,}원보다 높다. 매수가 이하로 내려오면 1차 매수"]
    steps = [
        {"step": 1, "portion": tr[0], "when": f"주가 ≤ {val['buy']:,}원 (S-RIM 매수가)"},
        {"step": 2, "portion": tr[1], "when": f"1차 단가에서 {p['add_drop']:.0%} 더 하락 + 점수 {p['grade_b']} 이상 유지"},
        {"step": 3, "portion": tr[2], "when": "다음 정기보고서에서 영업이익 증가(또는 흑자 전환) 확인"},
    ]
    return {"action": action, "first_portion": first, "target_weight": weight, "why": why, "tranches": steps,
            "stop_loss": round(min(px, val["buy"]) * (1 - p["stop_loss"])), "take_profit": [val["fair"], val["sell"]]}


def sell_signals(ev: dict, p: dict, avg_cost: float, peak: float | None = None, prev_total: float | None = None) -> dict:
    """보유 종목: 우선순위대로 매도 사유를 찾는다. 가장 센 것 하나가 행동을 정한다."""
    m, val = ev["metrics"], ev["valuation"]
    px = m["price"]
    peak = max(peak or 0, px or 0, avg_cost)
    out: list[dict] = []
    if ev["exclusions"]:
        out.append({"rule": "S1 논리 붕괴", "action": "전량 매도", "why": ev["exclusions"]})
    if ev["total"] is not None and ev["total"] < p["exit_score"]:
        out.append({"rule": "S2 펀더멘털 이탈", "action": "전량 매도", "why": [f"종합 점수 {ev['total']} < {p['exit_score']}"]})
    if prev_total is not None and ev["total"] is not None and prev_total - ev["total"] >= 15:
        out.append({"rule": "S2 펀더멘털 이탈", "action": "절반 매도",
                    "why": [f"점수 급락 {prev_total} → {ev['total']} (분기 사이 15점 이상)"]})
    if px:
        ret = px / avg_cost - 1
        if ret <= -p["hard_stop"]:
            out.append({"rule": "S3 손절", "action": "전량 매도", "why": [f"평균 단가 대비 {ret:.1%} ≤ -{p['hard_stop']:.0%}"]})
        elif ret <= -p["stop_loss"] and (ev["grade"] in ("C", "X") or (m["op_growth"] is not None and m["op_growth"] < 0)):
            out.append({"rule": "S3 손절", "action": "전량 매도",
                        "why": [f"평균 단가 대비 {ret:.1%}, 영업이익 감소 또는 등급 하락이 함께 있다"]})
        if val and px >= val["sell"]:
            out.append({"rule": "S4 목표가", "action": "잔량 매도(또는 추적 손절로 전환)",
                        "why": [f"주가 {px:,.0f} ≥ S-RIM 상단 {val['sell']:,}원"]})
        elif val and px >= val["fair"]:
            out.append({"rule": "S4 목표가", "action": "절반 매도", "why": [f"주가 {px:,.0f} ≥ S-RIM 적정가 {val['fair']:,}원"]})
        if peak / avg_cost - 1 >= p["trail_start"] and px <= peak * (1 - p["trail_drop"]):
            out.append({"rule": "S5 추적 손절", "action": "전량 매도",
                        "why": [f"고점 {peak:,.0f}원 대비 {px / peak - 1:.1%} (이익 +{p['trail_start']:.0%} 뒤 -{p['trail_drop']:.0%})"]})
    s = ev["signals"]
    if s["insider_sellers"] >= 2 and s["insider_net_shares"] < 0:
        out.append({"rule": "S6 경고", "action": "비중 축소 검토",
                    "why": [f"최근 180일 임원·주요주주 {s['insider_sellers']}명 순매도"]})
    rank = {"전량 매도": 0, "잔량 매도(또는 추적 손절로 전환)": 1, "절반 매도": 2, "비중 축소 검토": 3}
    out.sort(key=lambda x: rank.get(x["action"], 9))
    action = out[0]["action"] if out else "보유"
    nxt = None
    if action == "보유" and px:
        stop = max(avg_cost * (1 - p["hard_stop"]), peak * (1 - p["trail_drop"]) if peak / avg_cost - 1 >= p["trail_start"] else 0)
        nxt = {"stop_price": round(stop), "take_profit": [val["fair"], val["sell"]] if val else None,
               "review": "다음 정기보고서 제출 직후 점수를 다시 계산한다"}
    return {"action": action, "return_pct": round((px / avg_cost - 1) * 100, 1) if px else None, "signals": out,
            "next": nxt}


def decide(ev: dict, avg_cost: float | None = None, peak: float | None = None, prev_total: float | None = None) -> dict:
    p = ev["params"]
    if avg_cost:
        return {"holding": True, **sell_signals(ev, p, avg_cost, peak, prev_total)}
    return {"holding": False, **buy_plan(ev, p)}


# ── 여러 종목: 선별과 포트폴리오 ───────────────────────────────────────────

def rank(evals: list[dict], params: dict | None = None, pick: int | None = None) -> list[dict]:
    """A·B 등급만 점수순으로, 업종 비중 상한을 지키며 고른다. 비중은 등급별 상한을 합이 1을 넘지 않게 맞춘다."""
    p = {**PARAMS, **(params or {})}
    pick = pick or p["max_positions"]
    ok = sorted((e for e in evals if e["grade"] in ("A", "B")), key=lambda e: -(e["total"] or 0))
    chosen, by_sector = [], {}
    for e in ok:
        sec = (e["corp"] or {}).get("sector") or "기타"
        cap = p["max_weight_a"] if e["grade"] == "A" else p["max_weight_b"]
        if by_sector.get(sec, 0) + cap > p["sector_cap"] + 1e-9:
            continue
        by_sector[sec] = by_sector.get(sec, 0) + cap
        chosen.append({"corp": e["corp"], "grade": e["grade"], "total": e["total"], "weight": cap,
                       "price": e["metrics"]["price"], "valuation": e["valuation"], "upside_pct": e["upside_pct"],
                       "plan": buy_plan(e, p)["action"]})
        if len(chosen) >= pick:
            break
    tot = sum(c["weight"] for c in chosen)
    if tot > 1:
        for c in chosen:
            c["weight"] = round(c["weight"] / tot, 3)
    return chosen


# ── 출력 ─────────────────────────────────────────────────────────────────

def _won(x: float | None) -> str:
    if x is None:
        return "-"
    return f"{x / 1e12:,.1f}조" if abs(x) >= 1e12 else f"{x / 1e8:,.0f}억"


def _signed(x: float | None) -> str:
    return "-" if x is None else f"{x:+.1f}%"


def _price_txt(x: float | None) -> str:
    return "-" if not x else f"{x:,.0f}원"


def render(ev: dict, dec: dict) -> str:
    c, m, v, s = ev["corp"] or {}, ev["metrics"], ev["valuation"], ev["scores"]
    L = [f"## {c.get('corp_name')} ({c.get('stock_code')}) — 등급 {ev['grade']}, 종합 {ev['total']}점",
         f"기준: {m['period']} · {ev.get('basis') or ''} · 판단일 {ev.get('asof')}", "",
         "| 요인 | 점수 | 근거 |", "|---|---:|---|",
         f"| 질 (30%) | {s['quality']} | ROE {m['roe']}% (3년 가중 {m['roe_hist']}%), 영업이익률 {m['opm']}%, "
         f"영업현금/순이익 {m['ocf_to_np']}, 부채비율 {m['debt_ratio']}% |",
         f"| 성장 (20%) | {s['growth']} | 매출 {m['rev_growth']}%, 영업이익 {m['op_growth']}% (누적 YoY), 매출 2년 CAGR {m['rev_cagr_2y']}% |",
         f"| 가치 (30%) | {s['value']} | PER {m['per']}, PBR {m['pbr']}, FCF 수익률 {m['fcf_yield']}%, 적정가까지 {_signed(ev['upside_pct'])} |",
         f"| 주주·신호 (20%) | {s['shareholder']} | 자사주 공시 {ev['signals']['buyback_filings']}건, 악재 공시 "
         f"{ev['signals']['negative_filings']}건, 내부자 순매매 {ev['signals']['insider_net_shares']:+,.0f}주, 배당수익률 {m['div_yield']}% |",
         "", f"매출 {_won(m['revenue'])} · 영업이익 {_won(m['op'])} · 지배순이익 {_won(m['np_parent'])} · "
             f"시가총액 {_won(m['mcap'])} · 주가 {_price_txt(m['price'])}"]
    if v:
        L.append(f"S-RIM (r={v['r']:.0%}, ROE {v['roe_used']}%): 매수가 {v['buy']:,}원 · 적정가 {v['fair']:,}원 · 상단 {v['sell']:,}원")
    if ev["exclusions"]:
        L += ["", "**제외 사유**"] + [f"- {x}" for x in ev["exclusions"]]
    L += ["", f"**판단: {dec['action']}**"]
    if dec.get("holding"):
        L.append(f"수익률 {dec['return_pct']}%")
        for sg in dec["signals"]:
            L.append(f"- [{sg['rule']}] {sg['action']}: {'; '.join(sg['why'])}")
        if dec.get("next"):
            n = dec["next"]
            L.append(f"- 유지 조건: 손절선 {n['stop_price']:,}원, 이익 실현 {n['take_profit']}, {n['review']}")
    else:
        for w in dec.get("why", []):
            L.append(f"- {w}")
        if dec.get("tranches"):
            L.append(f"- 목표 비중 {dec['target_weight']:.1%}, 지금 들어갈 몫 {dec['first_portion']:.0%} · "
                     f"손절선 {dec['stop_loss']:,}원 · 이익 실현 {dec['take_profit'][0]:,} / {dec['take_profit'][1]:,}원")
            for t in dec["tranches"]:
                L.append(f"  - {t['step']}차 {t['portion']:.0%}: {t['when']}")
    neg = [e for e in ev["events"] if e["kind"] in ("severe", "dilution", "negative")]
    pos = [e for e in ev["events"] if e["kind"] in ("buyback", "positive")]
    if neg or pos:
        L += ["", "**최근 1년 공시 사건**"]
        L += [f"- ({e['kind']}) {e['date']} {e['title']} {e['url']}" for e in (neg + pos)[:10]]
    if ev["sources"]:
        L += ["", "출처: " + " · ".join(f"[{s['what']}]({s['url']})" for s in ev["sources"])]
    L += ["", "_공시 숫자를 규칙대로 계산한 참고 자료이며 투자 권유가 아니다._"]
    return "\n".join(L)


# ── CLI ──────────────────────────────────────────────────────────────────

def _resolve(q: str) -> dict:
    import corp_registry
    res = corp_registry.resolve(q)
    if res["status"] != "ok":
        sys.exit(json.dumps({"error": res["message"], "candidates": [c.get("display") for c in res["candidates"]]},
                            ensure_ascii=False))
    return res["corp"]


def universe(market: str | None, top_mcap: int | None) -> list[dict]:
    """번들 상장사 목록에서 고른다. 시가총액 순위(mcap_rank)가 있는 종목만, 순위순으로."""
    import corp_registry
    rows = corp_registry.load().listed
    mk = {"kospi": "유가", "kosdaq": "코스닥"}.get(market or "")
    rows = [r for r in rows if (not mk or r.get("market") == mk) and str(r.get("mcap_rank") or "").isdigit()]
    rows.sort(key=lambda r: int(r["mcap_rank"]))
    rows = [r for r in rows if not re.search(r"리츠|스팩|기업인수목적", r.get("corp_name", ""))]
    return rows[:top_mcap] if top_mcap else rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DART 공시 기반 종목 선별·매수·매도 판단")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("analyze", "evaluate"):
        s = sub.add_parser(name)
        s.add_argument("target", help="analyze: 회사명·종목코드 / evaluate: facts JSON 경로")
        s.add_argument("--avg-cost", type=float, help="보유 중이면 평균 매입 단가(원)")
        s.add_argument("--peak", type=float, help="보유 후 최고 종가(원)")
        s.add_argument("--prev-total", type=float, help="직전 분기 종합 점수")
        s.add_argument("--r", type=float, help="S-RIM 요구수익률 (기본 0.08)")
        s.add_argument("--json", action="store_true", help="마크다운 대신 JSON")
        s.add_argument("--save-facts", help="모은 사실을 이 경로에 저장 (analyze)")
    s = sub.add_parser("screen")
    s.add_argument("--market", choices=["kospi", "kosdaq"])
    s.add_argument("--top-mcap", type=int, default=100, help="시가총액 상위 몇 종목을 볼지 (기본 100)")
    s.add_argument("--pick", type=int, default=10)
    s.add_argument("--r", type=float)
    s.add_argument("--out", help="평가 전체를 JSON으로 저장")
    a = ap.parse_args(argv)
    params = {"required_return": a.r} if getattr(a, "r", None) else None

    if a.cmd in ("analyze", "evaluate"):
        if a.cmd == "evaluate":
            facts = json.loads(Path(a.target).read_text(encoding="utf-8"))
        else:
            try:
                facts = collect(_resolve(a.target))
            except (RuntimeError, LookupError, ConnectionError) as e:   # 키 없음·보고서 없음·DART 장애
                print(json.dumps({"error": str(e)}, ensure_ascii=False))
                return 1
            if a.save_facts:
                Path(a.save_facts).write_text(json.dumps(facts, ensure_ascii=False, indent=1), encoding="utf-8")
        ev = evaluate(facts, params)
        dec = decide(ev, a.avg_cost, a.peak, a.prev_total)
        if a.json:
            print(json.dumps({"evaluation": ev, "decision": dec}, ensure_ascii=False, indent=1, default=str))
        else:
            print(render(ev, dec))
        return 0

    evals, errors = [], []
    corps = universe(a.market, a.top_mcap)
    for i, c in enumerate(corps, 1):
        print(f"[{i}/{len(corps)}] {c['corp_name']}", file=sys.stderr)
        try:
            evals.append(evaluate(collect(c), params))
        except Exception as e:   # 한 종목 실패로 전체를 멈추지 않는다
            errors.append({"corp": c["corp_name"], "error": f"{type(e).__name__}: {e}"})
    picks = rank(evals, params, a.pick)
    if a.out:
        Path(a.out).write_text(json.dumps({"evaluations": evals, "picks": picks, "errors": errors},
                                          ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"| # | 종목 | 등급 | 점수 | 주가 | 매수가 | 적정가 | 여력 | 비중 | 지금 |\n|---|---|---|---:|---:|---:|---:|---:|---:|---|")
    for i, c in enumerate(picks, 1):
        v = c["valuation"] or {}
        print(f"| {i} | {c['corp']['corp_name']} | {c['grade']} | {c['total']} | {c['price'] or 0:,.0f} | "
              f"{v.get('buy', 0):,} | {v.get('fair', 0):,} | {c['upside_pct']}% | {c['weight']:.0%} | {c['plan']} |")
    excluded = [e for e in evals if e["grade"] == "X"]
    print(f"\n평가 {len(evals)}개 · 선정 {len(picks)}개 · 제외(X) {len(excluded)}개 · 실패 {len(errors)}개")
    return 0


if __name__ == "__main__":
    sys.exit(main())
