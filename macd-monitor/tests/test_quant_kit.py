#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""quant_kit 公共筛选/风控/仓位/横截面标准化单测。"""
import os
import sys
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import quant_kit as qk


def _klines(n=150, close_start=10.0, step=0.02, vol=1_000_000):
    rows = []
    price = close_start
    day = datetime(2026, 1, 1)
    for i in range(n):
        open_, close = price, price + step
        high, low = close + 0.05, open_ - 0.05
        rows.append([(day + timedelta(days=i)).strftime("%Y-%m-%d"),
                     open_, close, high, low, vol])
        price = close
    return rows


def test_universe_filters():
    ok = {"code": "sh600000", "name": "浦发银行"}
    assert qk.universe_reason(ok, _klines()) is None
    st = dict(ok, name="*ST某某")
    assert qk.universe_reason(st, _klines()) == "st"
    assert qk.universe_reason(ok, _klines(80)) == "new_listed"
    illiquid = _klines(150)
    for k in illiquid:
        k[5] = 100  # 极低成交
    assert qk.universe_reason(ok, illiquid) == "illiquid"


def test_volume_price_indicators():
    rows = _klines()
    obv = qk.obv(rows)
    assert len(obv) == len(rows) and obv[-1] > obv[0]
    assert -1 <= qk.cmf(rows) <= 1
    assert qk.vwap(rows) > 0


def test_risk_reward_and_regime():
    rr = qk.risk_reward(entry=10, stop=9, target=12)
    assert abs(rr - 2.0) < 1e-9
    bench_up = [100 + i * 0.1 for i in range(60)]
    assert qk.regime_allows_left(bench_up, "退潮") is True
    bench_down = [120 - i * 0.1 for i in range(60)]
    assert qk.regime_allows_left(bench_down, "冰点") is False


def test_valid_bounce_structure():
    rows = _klines(40)
    # 人为制造第二低点更低、中间存在反弹
    rows[10][4], rows[10][3] = 9.6, 10.4
    rows[20][4], rows[20][3] = 9.4, 10.1
    atr = qk.atr(rows)
    assert qk.valid_bounce(rows, 10, 20, atr, -0.2, -0.05) is True


def test_cross_section_normalization():
    vals = [1.0, 2.0, 3.0, 4.0]
    ranks = qk.rank_values(vals)
    assert all(0 <= x <= 1 for x in ranks)
    z = qk.zscore_values(vals)
    assert abs(sum(z) / len(z)) < 1e-9


def test_auction_and_position():
    assert qk.auction_tradable({"premium_pct": 4, "amount_ratio": 0.1,
                                "sector_strength": 1})[0]
    assert not qk.auction_tradable({"premium_pct": 9, "amount_ratio": 0.1})[0]
    shares = qk.suggest_position(500_000, 10, 0.5, risk_pct=0.01, max_weight=0.2)
    assert shares > 0 and shares % 100 == 0
    assert qk.position_cap("冰点") == 0.2
    assert qk.position_cap("强势") == 1.0


if __name__ == "__main__":
    test_universe_filters()
    test_volume_price_indicators()
    test_risk_reward_and_regime()
    test_valid_bounce_structure()
    test_cross_section_normalization()
    test_auction_and_position()
    print("QUANT_KIT TESTS PASS")
