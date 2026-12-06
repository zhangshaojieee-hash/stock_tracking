#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小样本真实行情冒烟验证: 不跑全市场回测, 检查新增指标/风控逻辑可计算、无异常。

运行: python3 tests/validate_market_sample.py
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import quant_kit as qk
import webui

SAMPLE = [
    ("sh600036", "招商银行"), ("sz000001", "平安银行"),
    ("sz300750", "宁德时代"), ("sh601318", "中国平安"),
    ("sz000858", "五粮液"), ("sz002594", "比亚迪"),
]


def main():
    idx = webui.fetch_kline("sh000001", "day", 250)
    bench = [k[2] for k in idx]
    print(f"index bars={len(idx)}")
    failures = 0
    for code, name in SAMPLE:
        try:
            klines = webui.fetch_kline(code, "day", 250)
            stock = {"code": code, "name": name}
            reason = qk.universe_reason(stock, klines)
            closes = [k[2] for k in klines]
            highs = [k[3] for k in klines]
            atr_value = qk.atr(klines)
            cmf = qk.cmf(klines)
            vwap_now = qk.vwap(klines)
            rs = qk.rs_slope(closes, bench)
            entry = closes[-1]
            low2 = min(k[4] for k in klines[-20:])
            stop = low2 - qk.ATR_STOP_MULT * atr_value
            target = max(highs[-60:-1] or highs)
            rr = qk.risk_reward(entry, stop, target)
            print(f"{code} {name}: bars={len(klines)} reason={reason or 'pass'} "
                  f"atr={atr_value:.3f} cmf={cmf:.3f} vwap_close={vwap_now > entry} "
                  f"rs={rs:.4f} rr={rr:.2f}")
            if reason:
                print("  -> filtered by universe; indicator math still completed")
        except Exception as e:
            failures += 1
            print(f"FAIL {code} {name}: {e!r}")
    breadth = qk.market_breadth([[k[2] for k in webui.fetch_kline(c, "day", 60)]
                                 for c, _ in SAMPLE])
    print(f"sample breadth={breadth:.2f}")
    if failures:
        raise SystemExit(f"{failures} sample(s) failed")
    print("MARKET_SAMPLE_VALIDATION_PASS")


if __name__ == "__main__":
    main()
