#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""종목 선별·매수·매도 엔진(strategy.py) 회귀 테스트. DART와 주가는 흉내 내고 네트워크 없이 돈다.

    python3 -m unittest tests.test_strategy -v
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "assets"
sys.path.insert(0, str(ASSETS))
os.environ.setdefault("DART_CACHE_DIR", tempfile.mkdtemp())

import strategy as st  # noqa: E402

TODAY = dt.date(2026, 12, 8)
CORP = {"corp_code": "00000001", "corp_name": "건강전자", "stock_code": "999990", "market": "유가",
        "sector": "전자부품 제조업", "fiscal_month": 12}

EOK = 100_000_000   # 1억 원


def acc(sj, aid, nm, cur, prv=None, prv2=None, add=None, add_prev=None, q_prev=None):
    r = {"sj_div": sj, "account_id": aid, "account_nm": nm, "currency": "KRW",
         "thstrm_amount": f"{cur:,}" if cur is not None else ""}
    for k, v in (("frmtrm_amount", prv), ("bfefrmtrm_amount", prv2), ("thstrm_add_amount", add),
                 ("frmtrm_add_amount", add_prev), ("frmtrm_q_amount", q_prev)):
        if v is not None:
            r[k] = f"{v:,}"
    return r


def annual_items(scale=1.0, op_sign=1, equity=None, liabilities=None):
    e = lambda x: int(x * scale * EOK)
    eq = equity if equity is not None else e(8000)
    return [
        acc("IS", "ifrs-full_Revenue", "매출액", e(10000), e(9000), e(8000)),
        acc("IS", "dart_OperatingIncomeLoss", "영업이익", op_sign * e(1500), op_sign * e(1200), e(900)),
        acc("IS", "ifrs-full_ProfitLoss", "당기순이익", e(1200), e(1000), e(800)),
        acc("IS", "ifrs-full_ProfitLossAttributableToOwnersOfParent", "지배주주순이익", e(1150), e(950), e(760)),
        acc("BS", "ifrs-full_Assets", "자산총계", e(14000), e(12500), e(11000)),
        acc("BS", "ifrs-full_Liabilities", "부채총계", liabilities if liabilities is not None else e(6000), e(5500), e(5000)),
        acc("BS", "ifrs-full_Equity", "자본총계", eq, e(7000), e(6000)),
        acc("BS", "ifrs-full_EquityAttributableToOwnersOfParent", "지배주주자본", eq, e(6800), e(5800)),
        acc("BS", "ifrs-full_IssuedCapital", "자본금", e(500), e(500), e(500)),
        acc("CF", "ifrs-full_CashFlowsFromUsedInOperatingActivities", "영업활동현금흐름", e(1600), e(1300), e(1000)),
        acc("CF", "ifrs-full_PurchaseOfPropertyPlantAndEquipment", "유형자산의 취득", -e(600), -e(500), -e(400)),
    ]


def q3_items():
    e = lambda x: int(x * EOK)
    return [   # 3분기: 손익은 3개월(thstrm)·누적(add), 전년 같은 기간 누적(frmtrm_add)
        acc("IS", "ifrs-full_Revenue", "매출액", e(2900), add=e(8400), add_prev=e(7400), q_prev=e(2600)),
        acc("IS", "dart_OperatingIncomeLoss", "영업이익", e(480), add=e(1350), add_prev=e(1100), q_prev=e(400)),
        acc("IS", "ifrs-full_ProfitLoss", "분기순이익", e(380), add=e(1050), add_prev=e(900), q_prev=e(320)),
        acc("IS", "ifrs-full_ProfitLossAttributableToOwnersOfParent", "지배주주순이익", e(370), add=e(1000),
            add_prev=e(860), q_prev=e(300)),
        acc("BS", "ifrs-full_Liabilities", "부채총계", e(6200), e(6000)),
        acc("BS", "ifrs-full_Equity", "자본총계", e(8900), e(8000)),
        acc("BS", "ifrs-full_EquityAttributableToOwnersOfParent", "지배주주자본", e(8900), e(8000)),
        acc("BS", "ifrs-full_IssuedCapital", "자본금", e(500), e(500)),
        acc("CF", "ifrs-full_CashFlowsFromUsedInOperatingActivities", "영업활동현금흐름", e(1400), e(1150)),
        acc("CF", "ifrs-full_PurchaseOfPropertyPlantAndEquipment", "유형자산의 취득", -e(450), -e(420)),
    ]


def ok(rows, **extra):
    return {"status": "000", "message": "정상", "list": rows, **extra}


class FakeClient:
    api_key = "SECRETKEY"

    def __init__(self, events=(), annual=None, quarter=True, insiders=(), shares=20_000_000, treasury=1_000_000):
        self.events = list(events)
        self.annual = annual if annual is not None else annual_items()
        self.quarter = quarter
        self.insiders = list(insiders)
        self.shares, self.treasury = shares, treasury
        self.calls = []

    def latest_periodic_report(self, corp_code, fiscal_month=12, lookback_days=460, annual_only=False):
        if annual_only or not self.quarter:
            return {"bsns_year": "2025", "reprt_code": "11011", "label": "4Q25", "report_nm": "사업보고서 (2025.12)",
                    "rcept_no": "20260310000001", "rcept_dt": "20260310", "period_end": "2025.12"}
        return {"bsns_year": "2026", "reprt_code": "11014", "label": "3Q26", "report_nm": "분기보고서 (2026.09)",
                "rcept_no": "20261113000001", "rcept_dt": "20261113", "period_end": "2026.09"}

    def get_financial_statements(self, corp_code, bsns_year, reprt_code="11011", fs_div="CFS"):
        self.calls.append(("fs", bsns_year, reprt_code, fs_div))
        if fs_div != "CFS":
            return {"status": "013"}
        return ok(self.annual if reprt_code == "11011" else q3_items())

    def list_disclosures(self, corp_code=None, bgn_de=None, end_de=None, page_no=1, page_count=10, pblntf_ty=None):
        rows = [{"rcept_dt": d, "report_nm": t, "rcept_no": f"2026{i:010d}"} for i, (d, t) in enumerate(self.events)]
        return ok(rows, total_page=1)

    def _get(self, endpoint, **p):
        self.calls.append((endpoint, p))
        if endpoint == "stockTotqySttus.json":
            return ok([{"se": "보통주", "istc_totqy": f"{self.shares:,}", "tesstk_co": f"{self.treasury:,}",
                        "distb_stock_co": f"{self.shares - self.treasury:,}"}])
        if endpoint == "alotMatter.json":
            return ok([{"se": "주당 현금배당금(원)", "stock_knd": "보통주", "thstrm": "1,500", "frmtrm": "1,200"},
                       {"se": "(연결)현금배당성향(%)", "thstrm": "25.0", "frmtrm": "24.0"}])
        if endpoint == "hyslrSttus.json":
            return ok([{"nm": "홍길동", "stock_knd": "보통주", "bsis_posesn_stock_qota_rt": "30.00",
                        "trmend_posesn_stock_qota_rt": "30.00"},
                       {"nm": "계", "stock_knd": "보통주", "bsis_posesn_stock_qota_rt": "40.00",
                        "trmend_posesn_stock_qota_rt": "41.50"}])
        if endpoint == "elestock.json":
            return ok(self.insiders)
        if endpoint == "majorstock.json":
            return ok([{"rcept_dt": "20261001", "repror": "국민연금공단", "stkrt_irds": "1.02", "report_resn": "단순투자"}])
        return {"status": "013"}


def price(close):
    return lambda code: {"date": "20261207", "close": close, "w52_high": int(close * 1.3), "w52_low": int(close * 0.8)}


def facts_for(close=60_000, **kw):
    return st.collect(CORP, client=FakeClient(**kw), price_fn=price(close), today=TODAY)


class FilingClassifyTest(unittest.TestCase):
    def test_kinds(self):
        c = st.classify_filing
        self.assertEqual(c("주요사항보고서(전환사채권발행결정)"), "dilution")
        self.assertEqual(c("[기재정정]주요사항보고서(유상증자결정)"), "dilution")
        self.assertEqual(c("주요사항보고서(자기주식취득결정)"), "buyback")
        self.assertEqual(c("주식소각결정"), "buyback")
        self.assertEqual(c("횡령ㆍ배임혐의발생"), "severe")
        self.assertEqual(c("감사보고서제출(감사의견거절)"), "severe")
        self.assertEqual(c("현금ㆍ현물배당결정"), "positive")
        self.assertEqual(c("최대주주변경"), "negative")
        self.assertIsNone(c("분기보고서 (2026.09)"))
        self.assertIsNone(c("유상증자결정 철회"))


class CollectTest(unittest.TestCase):
    def test_collect_builds_ttm_and_reads_every_source(self):
        f = facts_for()
        self.assertEqual(f["basis"], "연결")
        self.assertEqual(f["annual"]["cur"]["revenue"], 10000 * EOK)
        self.assertEqual(f["ttm"]["cum"]["revenue"], 8400 * EOK)
        self.assertEqual(f["ttm"]["cum_prev"]["revenue"], 7400 * EOK)
        self.assertEqual(f["ttm"]["cf_cum"]["ocf"], 1400 * EOK)
        self.assertEqual(f["shares"], {"issued": 20_000_000, "treasury": 1_000_000, "float": 19_000_000})
        self.assertEqual(f["dividend"]["dps"], 1500)
        self.assertEqual(f["holders"], {"begin": 40.0, "end": 41.5})
        self.assertEqual(f["price"]["close"], 60_000)
        self.assertTrue(all(s["url"].startswith(st.VIEW_URL) for s in f["sources"]))
        json.dumps(f)   # 저장해 두고 evaluate로 다시 쓸 수 있어야 한다

    def test_falls_back_to_separate_statements(self):
        class OFS(FakeClient):
            def get_financial_statements(self, corp_code, bsns_year, reprt_code="11011", fs_div="CFS"):
                return {"status": "013"} if fs_div == "CFS" else ok(annual_items())
        f = st.collect(CORP, client=OFS(quarter=False), price_fn=price(60_000), today=TODAY)
        self.assertEqual(f["basis"], "별도")
        self.assertIsNone(f["ttm"])


class DeriveTest(unittest.TestCase):
    def test_ttm_math(self):
        m = st.derive(facts_for())
        self.assertEqual(m["revenue"], (10000 + 8400 - 7400) * EOK)      # FY + 올해 누적 − 작년 누적
        self.assertEqual(m["op"], (1500 + 1350 - 1100) * EOK)
        self.assertEqual(m["rev_growth"], 13.5)                         # 8400/7400
        self.assertEqual(m["shares_out"], 19_000_000)
        self.assertEqual(m["mcap"], 60_000 * 19_000_000)
        self.assertEqual(m["fcf"], (1600 + 1400 - 1150) * EOK - (600 + 450 - 420) * EOK)
        self.assertAlmostEqual(m["per"], round(60_000 * 19_000_000 / ((1150 + 1000 - 860) * EOK), 1))
        self.assertEqual(m["debt_ratio"], round(6200 / 8900 * 100, 1))

    def test_srim_order_and_formula(self):
        v = st.srim(1000.0, 18.0, 10.0, 0.08)
        self.assertLess(v["buy"], v["fair"])
        self.assertLess(v["fair"], v["sell"])
        self.assertEqual(v["sell"], round((1000 + 1000 * 0.10 * 1.0 / 0.08) / 10))
        low = st.srim(1000.0, 4.0, 10.0, 0.08)    # ROE < r 이면 가치 < 자본, 순서는 여전히 오름차순
        self.assertLess(low["sell"], 100)
        self.assertLessEqual(low["buy"], low["fair"])
        self.assertIsNone(st.srim(-5.0, 10.0, 10.0, 0.08))


class EvaluateTest(unittest.TestCase):
    def test_healthy_cheap_company_is_a_buy(self):
        f = facts_for(close=30_000, events=[("20260901", "주요사항보고서(자기주식취득결정)")])
        ev = st.evaluate(f)
        self.assertEqual(ev["exclusions"], [])
        self.assertEqual(ev["grade"], "A", ev["scores"])
        d = st.decide(ev)
        self.assertEqual(d["action"], "매수")
        self.assertAlmostEqual(sum(t["portion"] for t in d["tranches"]), 1.0)
        self.assertLessEqual(d["target_weight"], st.PARAMS["max_weight_a"])
        self.assertLess(d["stop_loss"], 30_000)
        self.assertIn("매수", st.render(ev, d))

    def test_expensive_company_waits(self):
        ev = st.evaluate(facts_for(close=400_000))
        d = st.decide(ev)
        self.assertIn(d["action"], ("대기", "관망"))
        self.assertLess(ev["scores"]["value"], 30)

    def test_exclusions(self):
        ev = st.evaluate(facts_for(events=[("20260501", "횡령ㆍ배임혐의발생")]))
        self.assertEqual(ev["grade"], "X")
        self.assertEqual(st.decide(ev)["action"], "제외")
        ev = st.evaluate(facts_for(events=[("20260201", "주요사항보고서(유상증자결정)"),
                                           ("20260801", "주요사항보고서(전환사채권발행결정)")]))
        self.assertTrue(any("희석" in x for x in ev["exclusions"]))
        ev = st.evaluate(facts_for(quarter=False, annual=annual_items(equity=300 * EOK, liabilities=3000 * EOK)))
        self.assertTrue(any("자본잠식" in x for x in ev["exclusions"]))
        self.assertTrue(any("부채비율" in x for x in ev["exclusions"]))

    def test_missing_data_does_not_score_zero(self):
        f = facts_for()
        f["price"] = None
        ev = st.evaluate(f)
        self.assertIsNone(ev["metrics"]["per"])
        self.assertIsNone(ev["valuation"] and ev["upside_pct"])
        self.assertIsNone(ev["scores"]["value"])          # 가치 지표는 모두 주가가 필요하다: 0점이 아니라 빠진다
        self.assertIsNotNone(ev["total"])                 # 종합 점수는 남은 요인의 가중치로 다시 나눈다
        self.assertEqual(st.decide(ev)["action"], "관망")

    def test_financial_sector_skips_debt_ratio(self):
        f = facts_for(quarter=False, annual=annual_items(liabilities=80000 * EOK))
        f["corp"]["sector"] = "은행 및 저축기관"
        self.assertFalse(any("부채비율" in x for x in st.evaluate(f)["exclusions"]))


class SellTest(unittest.TestCase):
    def setUp(self):
        self.ev = st.evaluate(facts_for(close=60_000))

    def _with_price(self, close):
        ev = json.loads(json.dumps(self.ev, default=str))
        ev["metrics"]["price"] = close
        return ev

    def test_hold_when_nothing_triggers(self):
        d = st.decide(self._with_price(60_000), avg_cost=58_000)
        self.assertEqual(d["action"], "보유", d["signals"])
        self.assertEqual(d["next"]["stop_price"], round(58_000 * (1 - st.PARAMS["hard_stop"])))

    def test_hard_stop(self):
        d = st.decide(self._with_price(40_000), avg_cost=58_000)
        self.assertEqual(d["action"], "전량 매도")
        self.assertTrue(any(s["rule"] == "S3 손절" for s in d["signals"]))

    def test_take_profit_ladder(self):
        v = self.ev["valuation"]
        d = st.decide(self._with_price(v["fair"] + 1), avg_cost=v["buy"])
        self.assertEqual(d["action"], "절반 매도")
        d = st.decide(self._with_price(v["sell"] + 1), avg_cost=v["buy"])
        self.assertTrue(d["action"].startswith("잔량 매도"))

    def test_trailing_stop(self):
        d = st.decide(self._with_price(50_000), avg_cost=40_000, peak=70_000)   # +75% 고점 뒤 -28.6%
        self.assertTrue(any(s["rule"] == "S5 추적 손절" for s in d["signals"]))

    def test_thesis_break_beats_everything(self):
        ev = st.evaluate(facts_for(close=60_000, events=[("20261201", "회생절차개시신청")]))
        d = st.decide(ev, avg_cost=30_000)
        self.assertEqual(d["signals"][0]["rule"], "S1 논리 붕괴")
        self.assertEqual(d["action"], "전량 매도")

    def test_insider_cluster_selling_warns(self):
        ins = [{"rcept_dt": "20261101", "repror": "김임원", "isu_exctv_ofcps": "부사장", "sp_stock_lmp_irds_cnt": "-5,000"},
               {"rcept_dt": "20261105", "repror": "이임원", "isu_exctv_ofcps": "전무", "sp_stock_lmp_irds_cnt": "-3,000"}]
        ev = st.evaluate(facts_for(close=60_000, insiders=ins))
        self.assertEqual(ev["signals"]["insider_sellers"], 2)
        d = st.decide(ev, avg_cost=59_000)
        self.assertTrue(any(s["rule"] == "S6 경고" for s in d["signals"]))


class RankTest(unittest.TestCase):
    def test_sector_cap_and_order(self):
        evs = []
        for i, close in enumerate((25_000, 26_000, 27_000, 28_000, 29_000)):
            ev = st.evaluate(facts_for(close=close))
            ev["corp"] = {**ev["corp"], "corp_name": f"종목{i}"}
            evs.append(ev)
        picks = st.rank(evs)
        self.assertTrue(all(p["grade"] in ("A", "B") for p in picks))
        self.assertEqual([p["total"] for p in picks], sorted((p["total"] for p in picks), reverse=True))
        self.assertLessEqual(sum(p["weight"] for p in picks), st.PARAMS["sector_cap"] + 1e-9)   # 모두 같은 업종

    def test_evaluate_cli_offline(self):
        f = facts_for(close=30_000)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
            json.dump(f, fh, ensure_ascii=False)
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(st.main(["evaluate", fh.name, "--json"]), 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["decision"]["action"], "매수")


if __name__ == "__main__":
    unittest.main()
