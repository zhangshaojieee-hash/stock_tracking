#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双轨策略 CLI(不 import monitor/webui; 不读取任何飞书 Webhook)。

输出固定带 ``feishu_pushed: false``; 报告只写 stdout 或 --out 文件,
由外部定时 Agent 自行决定是否发送。

用法见 ``--help``; 离线模式 ``--offline`` 不发起任何网络请求。
"""
import argparse
import json
import os
import sys
import time

import holdings
import strategy_engine as engine
import quant_kit as qk

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

SCHEMA_VERSION = "1.0"


def _load_db(db_path):
    """惰性导入 db; 返回 db 模块或 None(离线/无库)。"""
    try:
        import db
        if db_path and db_path != os.path.join(BASE, "data.db"):
            db.DB_PATH = db_path
        return db
    except Exception:
        return None


def _fetch_klines_offline(db, code, tf, n):
    """只读本地缓存(kscan_kline / research_kline 口径); 无网络。"""
    if db is None:
        return []
    try:
        rows = db.kscan_load(code, tf, n)
        if rows:
            return rows
    except Exception:
        rows = []
    try:
        import sqlite3
        path = getattr(db, "DB_PATH", os.path.join(BASE, "data.db"))
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT label,o,c,h,l,v FROM research_kline "
            "WHERE code=? AND tf=? ORDER BY label DESC LIMIT ?", (code, tf, n))
        rows = [[r[0], r[1], r[2], r[3], r[4], r[5]] for r in reversed(cur.fetchall())]
        conn.close()
        return rows
    except Exception:
        return []


def _fetch_klines_live(db, code, tf, n, offline):
    """实时拉取; 失败降级本地缓存; 单只超时不中断整体。offline 直接读缓存。"""
    if offline:
        return _fetch_klines_offline(db, code, tf, n)
    try:
        import requests
        url = (f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?"
               f"param={code},{tf},,,{n},qfq")
        r = requests.get(url, timeout=8)
        data = r.json().get("data", {}).get(code, {})
        rows = data.get(f"qfq{tf}") or data.get(tf)
        if rows and len(rows) > 1:
            return [[row[0], float(row[1]), float(row[2]), float(row[3]),
                     float(row[4]), float(row[5])] for row in rows]
    except Exception:
        pass
    return _fetch_klines_offline(db, code, tf, n)


def _collect_candidates(db, mode, offline, no_trend_fallback):
    """从本地涨停池/信号缓存构造候选 dict; 离线可用空列表兜底。"""
    candidates = []
    if db is None:
        return candidates
    try:
        _, rows = db.zt_pool_rows()
    except Exception:
        rows = []
    for r in rows:
        cand = {
            "code": r.get("code"), "name": r.get("name"),
            "sector": r.get("hybk") or "", "price": r.get("price"),
            "score": r.get("score") or 0, "tags": r.get("tags") or "",
            "sec_streak_days": r.get("sec_streak_days") or 0,
            "bias5": 0.0, "atr": 0.0, "capital": 500_000,
            "fin": {}, "held": False,
        }
        candidates.append(cand)
    return candidates


def _evaluate_holdings(holdings_list, db, offline, mode):
    """对台账持仓逐条诊断; 返回 holdings_eval 列表。"""
    out = []
    for h in holdings_list:
        klines = _fetch_klines_offline(db, h["code"], "day", 80)
        bench_closes = []
        weekly = _fetch_klines_offline(db, h["code"], "week", 40)
        if mode == "weekly":
            res = engine.evaluate_monthly_holding(h, klines, bench_closes, weekly)
        else:
            res = engine.evaluate_short_holding(h, klines)
        out.append({"code": h["code"], "name": h["name"],
                    "strategy": h["strategy"], **res})
    return out


def _build_report(args, db):
    offline = args.offline
    holdings_list = holdings.load_holdings(args.holdings) if args.holdings else []
    mood_history = []
    bench_klines = []
    if db is not None:
        try:
            mood_rows = db.zt_mood_map()
            mood_history = [mood_rows[d] for d in sorted(mood_rows)]
        except Exception:
            mood_history = []
        bench_klines = _fetch_klines_offline(db, args.bench, "day", 120)

    regime = engine.evaluate_regime(bench_klines, mood_history)
    holdings_eval = _evaluate_holdings(holdings_list, db, offline, args.mode)

    candidates = _collect_candidates(db, args.mode, offline, args.no_trend_fallback)
    held_codes = {h["code"] for h in holdings_list}
    for c in candidates:
        c["held"] = c["code"] in held_codes

    if args.mode == "weekly":
        ranked = engine.rank_monthly_candidates(
            candidates, top_n=min(regime["monthly_max"], qk.DEFAULT_TOP_N),
            max_per_sector=qk.MAX_PER_SECTOR)
        target_n = regime["monthly_max"]
    else:
        ranked = engine.rank_short_candidates(
            candidates, short_max=regime["short_max"],
            top_n=min(regime["short_max"], qk.DEFAULT_TOP_N),
            max_per_sector=qk.MAX_PER_SECTOR)
        target_n = regime["short_max"]

    filtered_stats = ranked.get("filtered_stats") or {}
    picks = ranked.get("picks") or []
    empty_reason = ranked.get("empty_reason")

    warnings = list(regime.get("warnings") or [])
    if not candidates:
        warnings.append("无本地候选池记录; 离线模式下本期精选为空")

    ai_summary = ""
    if not args.no_deepseek:
        # 可选 DeepSeek 仅补充解读; 一期离线默认跳过。接口失败不影响硬结论。
        ai_summary = ""

    result = {
        "schema_version": SCHEMA_VERSION,
        "mode": args.mode,
        "strategy": "monthly" if args.mode == "weekly" else "short",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "as_of_date": time.strftime("%Y-%m-%d", time.localtime()),
        "regime": regime,
        "holdings_eval": holdings_eval,
        "picks": picks,
        "target_n": target_n,
        "total_candidates": ranked.get("total_candidates", 0),
        "filtered_stats": filtered_stats,
        "empty_reason": empty_reason,
        "warnings": warnings,
        "ai_summary": ai_summary,
        "feishu_pushed": False,
    }
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="双轨量化选股与持仓复核 CLI(零自动飞书推送)")
    parser.add_argument("--mode", choices=["weekly", "daily"], default="weekly")
    parser.add_argument("--holdings", help="持仓 xlsx/csv 路径")
    parser.add_argument("--capital", type=float, default=500_000)
    parser.add_argument("--bench", default="sh000300")
    parser.add_argument("--format", choices=["markdown", "json"], default="json")
    parser.add_argument("--out", help="输出文件路径(缺省写 stdout)")
    parser.add_argument("--db-path", help="SQLite 库路径(默认 data.db)")
    parser.add_argument("--refresh-zt", action="store_true", help="刷新涨停池(一期离线保留参数)")
    parser.add_argument("--no-trend-fallback", action="store_true")
    parser.add_argument("--no-deepseek", action="store_true")
    parser.add_argument("--offline", action="store_true", help="不发起任何网络请求")
    parser.add_argument("--init-holdings", help="生成空白持仓模板后退出")
    args = parser.parse_args(argv)

    if args.init_holdings:
        ext = os.path.splitext(args.init_holdings)[1].lower()
        if ext == ".csv":
            holdings.write_template_csv(args.init_holdings)
        else:
            holdings.write_template_xlsx(args.init_holdings)
        print(f"持仓模板已生成: {args.init_holdings}")
        return 0

    db = _load_db(args.db_path)
    result = _build_report(args, db)

    if args.format == "markdown":
        body = engine.render_markdown_report(result)
    else:
        body = json.dumps(result, ensure_ascii=False, indent=2)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(body)
    else:
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
