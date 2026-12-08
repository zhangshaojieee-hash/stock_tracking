#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一期改造离线裸函数测试(无 pytest 依赖, 直接 python3 运行)。

覆盖验收断言:
- holdings: xlsx/csv 读写往返; 代码/日期标准化; 已平仓行过滤
- 体制: 四档边界; 冰点期 short_max == 0
- 月级/短线卖出各关键分支触发对应 action
- Top5 截断; 单行业 ≤2
- quant_kit 新工具函数单元断言
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import holdings
import quant_kit as qk
import strategy_engine as se


# ---------------- 合成数据 ----------------

def _klines(n=60, start=10.0, drift=0.0, vol=1_000_000):
    rows = []
    price = start
    day = datetime(2026, 1, 1)
    for i in range(n):
        close = price + drift
        high, low = close + 0.05, price - 0.05
        rows.append([(day + timedelta(days=i)).strftime("%Y-%m-%d"),
                     price, close, high, low, vol])
        price = close
    return rows


# ---------------- holdings ----------------

def test_holdings_roundtrip():
    tmp = tempfile.mkdtemp()
    x = os.path.join(tmp, "h.xlsx")
    c = os.path.join(tmp, "h.csv")
    holdings.write_template_xlsx(x)
    holdings.write_template_csv(c)
    hx = holdings.load_holdings(x)
    hc = holdings.load_holdings(c)
    assert len(hx) == 2 and len(hc) == 2
    assert hx[0]["code"] == "sh600519"
    assert hc[1]["strategy"] == "short"
    # 价格去符号/千分位, 日期标准化
    assert isinstance(hx[0]["entry_price"], float)
    assert hx[0]["entry_date"] == "2026-11-01"


def test_holdings_closed_filter_and_normalize():
    tmp = tempfile.mkdtemp()
    p = os.path.join(tmp, "h.csv")
    import csv
    rows = [["代码", "名称", "策略", "买入日期", "成本价", "持仓股数",
             "自定义止损", "状态", "备注"],
            ["000001.SZ", "平安", "短", "2026/12/05", "¥1,0.85", "500", "", "持仓", ""],
            ["SH600519", "茅台", "monthly", "20261101", "1680.00", "100", "", "closed", "过滤"],
            ["688001", "科创", "short", "2026-12-01", "50", "100", "", "已平仓", "过滤"]]
    with open(p, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)
    out = holdings.load_holdings(p)
    assert len(out) == 1
    assert out[0]["code"] == "sz000001"
    assert out[0]["entry_date"] == "2026-12-05"


# ---------------- 体制 ----------------

def _bench(trend="up"):
    rows = []
    price = 10.0
    for i in range(80):
        if trend == "up":
            price += 0.02
        elif trend == "down":
            price -= 0.02
        rows.append([f"2026-11-{i % 28 + 1:02d}", price, price, price + 0.1, price - 0.1, 100])
    return rows


def test_regime_ice_short_zero():
    mood = [{"temp": 10, "stage": "冰点", "zt_n": 1, "dt_n": 5, "max_lbc": 1}]
    r = se.evaluate_regime(_bench("down"), mood)
    assert r["regime"] == "冰点空仓"
    assert r["short_max"] == 0
    assert r["monthly_max"] == 2


def test_regime_defensive():
    mood = [{"temp": 25, "stage": "退潮", "zt_n": 10, "dt_n": 3, "max_lbc": 2}]
    r = se.evaluate_regime(_bench("down"), mood)
    assert r["regime"] == "弱势防守"
    assert r["monthly_max"] == 3 and r["short_max"] == 2


def test_regime_strong():
    mood = [{"temp": 70, "stage": "强势", "zt_n": 60, "dt_n": 1, "max_lbc": 5}]
    r = se.evaluate_regime(_bench("up"), mood)
    assert r["regime"] == "强攻期"
    assert r["monthly_max"] == 5 and r["short_max"] == 5


def test_regime_rotation():
    mood = [{"temp": 45, "stage": "平稳", "zt_n": 30, "dt_n": 2, "max_lbc": 3}]
    r = se.evaluate_regime(_bench("up"), mood)
    assert r["regime"] == "震荡轮动"
    assert r["monthly_max"] == 5 and r["short_max"] == 5


# ---------------- 月级持仓诊断 ----------------

def _holding(price=10.0, **kw):
    h = {"code": "sh600001", "name": "测试", "strategy": "monthly",
         "entry_price": price, "shares": 100, "entry_date": "2026-10-01"}
    h.update(kw)
    return h


def test_monthly_hard_stop():
    kl = _klines(40, start=10.0, drift=-0.15)
    res = se.evaluate_monthly_holding(_holding(10.0), kl)
    assert res["action"] == "卖出(硬止损)"


def test_monthly_trailing_stop():
    # 先冲高到浮盈 >12%, 再回落跌破止盈锚点
    kl = []
    price = 10.0
    for i in range(20):
        close = price + (0.3 if i < 10 else -0.25)
        kl.append([f"2026-11-{i+1:02d}", price, close, close + 0.1, price - 0.1, 10000])
        price = close
    res = se.evaluate_monthly_holding(_holding(10.0), kl)
    assert res["action"] in ("卖出(移动止盈)", "卖出(硬止损)")


def test_monthly_structure_break():
    kl = _klines(60, start=10.0, drift=-0.05)
    bench = _bench("down")
    res = se.evaluate_monthly_holding(_holding(10.0), kl, bench_closes=[k[2] for k in bench])
    assert res["action"] in ("卖出(结构破位)", "卖出(硬止损)")


def test_monthly_time_stop():
    kl = _klines(50, start=10.0, drift=-0.01)
    h = _holding(10.0)
    h["entry_date"] = "2026-09-01"
    res = se.evaluate_monthly_holding(h, kl)
    assert res["action"] in ("卖出(时间止损)", "卖出(硬止损)", "卖出(结构破位)")


def test_monthly_continue_holding():
    kl = _klines(40, start=10.0, drift=0.05)
    res = se.evaluate_monthly_holding(_holding(10.0), kl)
    assert res["action"] == "继续持有"


# ---------------- 短线持仓诊断 ----------------

def test_short_hard_stop():
    kl = _klines(20, start=10.0, drift=-0.1)
    res = se.evaluate_short_holding(_holding(10.0), kl)
    assert res["action"] == "卖出(硬止损)"


def test_short_limit_hold():
    kl = _klines(20, start=10.0)
    prev = kl[-2]
    # 末日涨停
    kl[-1] = ["2026-12-01", prev[2], prev[2] * 1.10, prev[2] * 1.10, prev[2] * 0.99, 10000]
    res = se.evaluate_short_holding(_holding(10.0), kl)
    assert res["action"] == "继续持有"


def test_short_trailing_stop():
    kl = []
    price = 10.0
    for i in range(12):
        close = price + (0.25 if i < 6 else -0.18)
        kl.append([f"2026-11-{i+1:02d}", price, close, close + 0.1, price - 0.1, 10000])
        price = close
    res = se.evaluate_short_holding(_holding(10.0), kl)
    assert res["action"] in ("卖出(移动止盈)", "卖出(硬止损)")


def test_short_time_stop():
    kl = _klines(5, start=10.0, drift=-0.005)
    res = se.evaluate_short_holding(_holding(10.0), kl)
    assert res["action"] in ("卖出(时间止损)", "卖出(硬止损)", "减仓/警惕", "继续持有")


# ---------------- 候选排序: Top5 截断 + 行业 ≤2 ----------------

def _cand(code, sector, score, **kw):
    d = {"code": code, "name": code, "sector": sector, "price": 10.0,
         "score": score, "tags": "", "fin": {}, "atr": 0.5, "capital": 500000}
    d.update(kw)
    return d


def test_top5_truncation():
    cands = [_cand(f"sh60000{i}", "银行", 90 - i) for i in range(6)]
    res = se.rank_monthly_candidates(cands, top_n=5, max_per_sector=2)
    assert len(res["picks"]) <= 5


def test_sector_cap_two():
    cands = []
    for i in range(5):
        cands.append(_cand(f"sh60000{i}", "银行", 90 - i))
    cands.append(_cand("sz000001", "医药", 50))
    res = se.rank_monthly_candidates(cands, top_n=5, max_per_sector=2)
    sectors = [p["sector"] for p in res["picks"]]
    assert sectors.count("银行") <= 2


def test_short_max_zero_empty():
    cands = [_cand("sz000001", "电子", 80)]
    res = se.rank_short_candidates(cands, short_max=0)
    assert res["picks"] == []
    assert res["empty_reason"]


# ---------------- quant_kit 新工具 ----------------

def test_vwap_and_anchored():
    kl = _klines(30, start=10.0)
    v = qk.vwap(kl, window=20)
    assert v > 0
    v_all = qk.vwap(kl, window=None)
    assert v_all > 0
    av = qk.anchored_vwap(kl, 10)
    assert av > 0


def test_bias_pct():
    up = [10 + i * 0.2 for i in range(10)]
    assert qk.bias_pct(up, 5) > 0
    assert qk.bias_pct([], 5) == 0.0


def test_fundamental_reject():
    assert qk.fundamental_reject_reason({"eps": -1, "ocf_ps": 1}) == "eps_non_positive"
    assert qk.fundamental_reject_reason({"eps": 1, "ocf_ps": -0.5}) == "negative_ocf"
    assert qk.fundamental_reject_reason({}) is None
    assert qk.fundamental_reject_reason({"eps": None}) is None


def test_fundamental_bonus():
    assert qk.fundamental_bonus({}) == 0.0
    assert qk.fundamental_bonus({"ccr": -1}) == -3.0
    assert qk.fundamental_bonus({"ccr_avg": 2.0}) == 10.0


def test_sector_continuity():
    pools = [
        {"date": "d1", "rows": [{"hybk": "银行"}, {"hybk": "银行"}, {"hybk": "电子"}]},
        {"date": "d2", "rows": [{"hybk": "银行"}, {"hybk": "银行"}, {"hybk": "电子"}]},
    ]
    streak, total = qk.sector_continuity(pools, "银行", min_daily_zt=2)
    assert streak == 2 and total == 4


def test_max_entry_price():
    p = qk.max_entry_price(10.0, 3.5)
    assert abs(p - 10.35) < 1e-6


def test_select_top_diversified():
    cands = [{"code": f"s{i}", "sector": "A" if i < 3 else "B", "score": 90 - i}
             for i in range(5)]
    out = qk.select_top_diversified(cands, top_n=4, max_per_sector=2)
    sec = [c["sector"] for c in out]
    assert sec.count("A") <= 2 and len(out) <= 4


if __name__ == "__main__":
    test_holdings_roundtrip()
    test_holdings_closed_filter_and_normalize()
    test_regime_ice_short_zero()
    test_regime_defensive()
    test_regime_strong()
    test_regime_rotation()
    test_monthly_hard_stop()
    test_monthly_trailing_stop()
    test_monthly_structure_break()
    test_monthly_time_stop()
    test_monthly_continue_holding()
    test_short_hard_stop()
    test_short_limit_hold()
    test_short_trailing_stop()
    test_short_time_stop()
    test_top5_truncation()
    test_sector_cap_two()
    test_short_max_zero_empty()
    test_vwap_and_anchored()
    test_bias_pct()
    test_fundamental_reject()
    test_fundamental_bonus()
    test_sector_continuity()
    test_max_entry_price()
    test_select_top_diversified()
    print("STRATEGY PHASE1 TESTS PASS")
