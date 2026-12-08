#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双轨策略核心引擎(纯标准库, 无网络, 不 import monitor/webui)。

- 市场体制门控 evaluate_regime
- 月级持仓诊断 / 候选排序
- 短线持仓诊断 / 候选排序
- Markdown 报告渲染

防前视: 任何时点 t 只切片 klines[:t+1]。所有打分/诊断只接收内存数据结构, 可离线单测。
"""
import math

import quant_kit as qk

# ---------------- 通用辅助 ----------------


def _num(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _ma(closes, n):
    closes = [_num(c) for c in closes]
    if len(closes) < 1:
        return 0.0
    seg = closes[-n:]
    return sum(seg) / len(seg)


def _closes(klines):
    return [_num(k[2]) for k in klines]


def _holding_facts(holding, klines):
    """提取持仓诊断所需事实; 缺字段按中性处理, 不抛异常。"""
    closes = _closes(klines)
    entry = _num(holding.get("entry_price"))
    shares = holding.get("shares") or 0
    last_close = closes[-1] if closes else entry
    high_since = max((_num(k[3]) for k in klines), default=entry)
    entry_date = holding.get("entry_date")
    held_days = len(klines)
    if entry_date:
        held_days = len(klines)
    unreal_pnl_pct = ((last_close / entry - 1) * 100.0) if entry > 0 else 0.0
    peak_pnl_pct = ((high_since / entry - 1) * 100.0) if entry > 0 else 0.0
    return {
        "entry": entry, "last_close": last_close, "shares": shares,
        "high_since": high_since, "held_days": held_days,
        "unreal_pnl_pct": unreal_pnl_pct, "peak_pnl_pct": peak_pnl_pct,
        "closes": closes,
    }


# ---------------- 体制门控 ----------------

def evaluate_regime(bench_klines, mood_history):
    """四档市场体制与名额/仓位门控。

    bench_klines: 基准日K行列表 [date, open, close, high, low, volume]。
    mood_history: 情绪 dict 列表(最新在最后, 键 temp/stage/zt_n/dt_n/max_lbc)。
    返回 dict: regime, position_cap, monthly_max, short_max, temp, stage,
               reason, warnings。
    """
    warnings = []
    bench_closes = _closes(bench_klines)
    mood = mood_history[-1] if mood_history else {}
    temp = _num(mood.get("temp"), 0.0)
    stage = str(mood.get("stage") or "")
    ma20 = _ma(bench_closes, 20) if len(bench_closes) >= 2 else 0.0
    ma60 = _ma(bench_closes, 60) if len(bench_closes) >= 2 else 0.0
    last = bench_closes[-1] if bench_closes else 0.0
    above_ma20 = last > ma20 if ma20 else True
    above_ma60 = last > ma60 if ma60 else True
    below_ma60 = not above_ma60

    reason = ""
    # 1) 冰点空仓: temp<15 或 (冰点且破 MA60)
    if temp < 15 or (stage == "冰点" and below_ma60):
        regime = "冰点空仓"
        position_cap = 0.20
        monthly_max, short_max = 2, 0
        reason = "温度<15 或冰点破MA60, 强制短线空仓"
    # 2) 弱势防守: 退潮或破 MA60 且 temp<38
    elif (stage == "退潮" or below_ma60) and temp < 38:
        regime = "弱势防守"
        position_cap = 0.35
        monthly_max, short_max = 3, 2
        reason = "退潮/破MA60 且温度<38, 防守降仓"
    # 3) 强攻期: 站上 MA20 与 MA60 且 temp>=60
    elif above_ma20 and above_ma60 and temp >= 60:
        regime = "强攻期"
        position_cap = 0.75
        monthly_max, short_max = 5, 5
        reason = "站上MA20/MA60 且温度>=60, 可积极配置"
    else:
        regime = "震荡轮动"
        position_cap = 0.55
        monthly_max, short_max = 5, 5
        reason = "其余情形, 区间震荡轮动"

    if not bench_closes:
        warnings.append("基准K线缺失, 体制判断按中性填充")
    if not mood:
        warnings.append("情绪历史缺失, 温度/阶段按中性填充")

    return {
        "regime": regime,
        "position_cap": position_cap,
        "monthly_max": monthly_max,
        "short_max": short_max,
        "temp": temp,
        "stage": stage,
        "reason": reason,
        "warnings": warnings,
    }


# ---------------- 月级持仓诊断 (2.3.2) ----------------

def evaluate_monthly_holding(holding, klines, bench_closes=None, weekly_klines=None):
    """月级持仓诊股, 7 分支按优先级判定。

    返回 dict: action, reason, urgency, details。
    action ∈ {卖出(硬止损), 卖出(移动止盈), 卖出(结构破位), 卖出(时间止损),
              建议换仓, 减仓/警惕, 继续持有}
    """
    facts = _holding_facts(holding, klines)
    closes = facts["closes"]
    entry = facts["entry"]
    atr_value = qk.atr(klines) if klines else 0.0
    custom_stop = _num(holding.get("stop_price")) or None
    ma20 = _ma(closes, 20)
    ma60 = _ma(closes, 60)
    last = facts["last_close"]
    peak = facts["high_since"]
    held = facts["held_days"]
    pnl = facts["unreal_pnl_pct"]
    peak_pnl = facts["peak_pnl_pct"]
    urgency = "NORMAL"
    details = {}

    def _ret(action, reason, urgency="NORMAL", details=None):
        return {"action": action, "reason": reason, "urgency": urgency,
                "details": details or {}}

    # 1) 卖出(硬止损): 收盘<=自定义止损 或 成本-1.1*ATR(不宽于-10%) 或浮亏>=10%
    atr_stop = entry - qk.MONTHLY_ATR_STOP_MULT * atr_value if entry > 0 else 0.0
    floor_stop = entry * 0.90 if entry > 0 else 0.0
    hard_stop = min([x for x in (custom_stop, atr_stop, floor_stop) if x is not None]
                    or [floor_stop])
    details["hard_stop"] = round(hard_stop, 3)
    if custom_stop is not None and last <= custom_stop:
        return _ret("卖出(硬止损)", "收盘跌破自定义止损", "HIGH", details)
    if last <= hard_stop or pnl <= -10:
        return _ret("卖出(硬止损)", "跌破ATR止损线或浮亏≥10%", "HIGH", details)

    # 2) 卖出(移动止盈): 最高浮盈>=12% 启动移动止盈; 跌破 max(成本*1.01, 峰顶-2*ATR, 峰顶*0.90) 或峰顶回撤>=10%
    if peak_pnl >= 12:
        trail_anchor = max(entry * 1.01, peak - 2 * atr_value, peak * 0.90)
        drawdown = (peak / last - 1) * 100 if last > 0 else 0.0
        details["trail_anchor"] = round(trail_anchor, 3)
        if last <= trail_anchor or drawdown >= 10:
            return _ret("卖出(移动止盈)", "移动止盈触发: 跌破止盈锚点或峰顶回撤≥10%",
                        "HIGH", details)

    # 3) 卖出(结构破位): 跌破 MA60 且 20 日 RS<0; 或周线顶背离/死叉且失守 MA20
    bench = bench_closes or []
    rs20 = qk.rs_slope(closes, bench, 20) if len(bench) >= 20 else 0.0
    weekly_bear = False
    if weekly_klines:
        w_closes = _closes(weekly_klines)
        w_ma20 = _ma(w_closes, 20)
        weekly_bear = len(w_closes) >= 2 and w_closes[-1] < w_ma20
    if last < ma60 and rs20 < 0:
        return _ret("卖出(结构破位)", "跌破MA60 且20日相对强弱为负", "HIGH", details)
    if weekly_bear and last < ma20:
        return _ret("卖出(结构破位)", "周线走弱且失守MA20", "HIGH", details)

    # 4) 卖出(时间止损): 持有>=45天、浮盈<3% 且位于 MA20 下方
    if held >= 45 and pnl < 3 and last < ma20:
        return _ret("卖出(时间止损)", "持有≥45天浮盈不足且运行于MA20下方",
                    "MEDIUM", details)

    # 5) 建议换仓: 持有>=10天、浮盈<8% 且当前分落后新Top5中位数>=15分(由排序层比较)
    new_score = _num(holding.get("score"))
    median_score = _num(holding.get("peer_median_score"))
    if held >= 10 and pnl < 8 and median_score and new_score + 15 < median_score:
        return _ret("建议换仓", "持仓动能落后新候选中位数≥15分", "MEDIUM", details)

    # 6) 减仓/警惕: 连续2日破 MA20, 或周线顶背离/死叉警示
    below_ma20_days = sum(1 for c in closes[-2:] if c < ma20)
    if below_ma20_days >= 2 or weekly_bear:
        return _ret("减仓/警惕", "连续两日跌破MA20 或周线警示", "MEDIUM", details)

    # 7) 继续持有
    details["ma20"] = round(ma20, 3)
    details["ma60"] = round(ma60, 3)
    return _ret("继续持有", "结构健康, 继续持有", "NORMAL", details)


# ---------------- 短线持仓诊断 (2.3.3) ----------------

def evaluate_short_holding(holding, klines):
    """短线持仓诊股, 7 分支按优先级判定。"""
    facts = _holding_facts(holding, klines)
    closes = facts["closes"]
    entry = facts["entry"]
    last = facts["last_close"]
    pnl = facts["unreal_pnl_pct"]
    peak_pnl = facts["peak_pnl_pct"]
    held = facts["held_days"]
    atr_value = qk.atr(klines) if klines else 0.0
    custom_stop = _num(holding.get("stop_price")) or None
    ma5 = _ma(closes, 5)
    urgency = "NORMAL"
    details = {}

    def _ret(action, reason, urgency="NORMAL", details=None):
        return {"action": action, "reason": reason, "urgency": urgency,
                "details": details or {}}

    # 1) 卖出(硬止损): 收盘<=自定义止损 或浮亏>=5%
    if custom_stop is not None and last <= custom_stop:
        return _ret("卖出(硬止损)", "收盘跌破自定义止损", "HIGH", details)
    if pnl <= -5:
        return _ret("卖出(硬止损)", "浮亏≥5%, 触发短线硬止损", "HIGH", details)

    # 2) 继续持有(涨停格局): 当日涨停直接格局, 不触发时间止损
    if klines:
        nxt = klines[-1]
        o, c, h, l = _num(nxt[1]), _num(nxt[2]), _num(nxt[3]), _num(nxt[4])
        prev_close = closes[-2] if len(closes) >= 2 else entry
        if prev_close and c >= prev_close * 1.099:
            return _ret("继续持有", "当日涨停, 格局持有", "NORMAL", details)

    # 3) 卖出(移动止盈): 最高浮盈>=8% 后跌破 MA5 或峰顶回撤>=5%
    if peak_pnl >= 8:
        peak = facts["high_since"]
        drawdown = (peak / last - 1) * 100 if last > 0 else 0.0
        if last < ma5 or drawdown >= 5:
            return _ret("卖出(移动止盈)", "移动止盈: 跌破MA5 或峰顶回撤≥5%",
                        "HIGH", details)

    # 4) 卖出(动能衰竭): 放量长上影(上影>=4% 且量比>=1.8x) 或放量中阴跌破 MA5
    if len(klines) >= 2:
        nxt, prev = klines[-1], klines[-2]
        o, c, h, l, v = (_num(nxt[1]), _num(nxt[2]), _num(nxt[3]),
                          _num(nxt[4]), _num(nxt[5]))
        prev_v = _num(prev[5])
        upper_shadow = (h - max(o, c)) / c * 100 if c > 0 else 0.0
        vol_ratio = v / prev_v if prev_v > 0 else 1.0
        if upper_shadow >= 4 and vol_ratio >= 1.8:
            return _ret("卖出(动能衰竭)", "放量长上影, 动能衰竭", "HIGH", details)
        if c < o and c < ma5 and vol_ratio >= 1.5:
            return _ret("卖出(动能衰竭)", "放量中阴跌破MA5", "HIGH", details)

    # 5) 卖出(时间止损): 持有>=3 个交易日仍浮盈<2%
    if held >= 3 and pnl < 2:
        return _ret("卖出(时间止损)", "持有≥3日浮盈不足2%, 短线时间止损",
                    "MEDIUM", details)

    # 6) 减仓/警惕: 5日乖离>=12% 或收盘破 MA5
    bias5 = qk.bias_pct(closes, 5)
    if bias5 >= 12 or last < ma5:
        return _ret("减仓/警惕", "乖离过高或跌破MA5, 警惕回调", "MEDIUM", details)

    # 7) 继续持有: 站稳 MA5 上方
    details["ma5"] = round(ma5, 3)
    details["bias5"] = round(bias5, 2)
    return _ret("继续持有", "站稳MA5上方, 继续持有", "NORMAL", details)


# ---------------- 候选硬剔除 ----------------

def _is_st(code, name):
    return "ST" in str(name or "").upper()


def _hard_exclude_reason(cand):
    code = str(cand.get("code") or "").lower()
    name = str(cand.get("name") or "")
    if _is_st(code, name):
        return "st"
    if not code.startswith(("sh", "sz")):
        return "non_a_share"
    if code.startswith(("sh688", "sh689")):
        return "star_market"
    fin = cand.get("fin") or {}
    reason = qk.fundamental_reject_reason(fin)
    if reason:
        return reason
    if cand.get("held"):
        return "already_held"
    return None


def _score_monthly(cand):
    """综合分: ML 35% + 共振 25% + RS量价 20% + CCR 10% + 周期优先 10%。"""
    ml = _num(cand.get("ml_score")) / 100.0
    resonance = _num(cand.get("resonance_score")) / 100.0
    rs_vol = _num(cand.get("rs_vol_score")) / 100.0
    ccr = max(0.0, min(1.0, (qk.fundamental_bonus(cand.get("fin") or {}) + 3) / 13.0))
    cycle = 1.0 if cand.get("cycle_priority") else 0.0
    score = (0.35 * ml + 0.25 * resonance + 0.20 * rs_vol + 0.10 * ccr + 0.10 * cycle)
    return round(score * 100, 2)


# ---------------- 月级候选排序 ----------------

def rank_monthly_candidates(candidates, top_n=qk.DEFAULT_TOP_N,
                            max_per_sector=qk.MAX_PER_SECTOR):
    """合并周/日共振; 硬剔除; 综合分排序; 行业截断; 附介入价/止损/ATR股数。"""
    filtered = {}
    pool = []
    held_codes = {c.get("code") for c in (candidates or []) if c.get("held")}
    for cand in candidates or []:
        reason = _hard_exclude_reason(cand)
        if reason:
            filtered[reason] = filtered.get(reason, 0) + 1
            continue
        cand = dict(cand)
        cand["score"] = _score_monthly(cand)
        ref = _num(cand.get("price") or cand.get("entry_price"))
        cand["max_entry_price"] = qk.max_entry_price(ref, qk.MONTHLY_MAX_CHASE_PCT)
        atr_value = _num(cand.get("atr"))
        cand["stop_price"] = round(ref - qk.MONTHLY_ATR_STOP_MULT * atr_value, 3) \
            if ref > 0 and atr_value > 0 else cand.get("stop_price")
        capital = _num(cand.get("capital"), 500_000)
        cand["suggested_shares"] = qk.suggest_position(capital, ref, atr_value)
        pool.append(cand)
    top_n = min(int(top_n), len(pool)) if pool else int(top_n)
    selected = qk.select_top_diversified(pool, top_n=top_n,
                                        max_per_sector=max_per_sector,
                                        score_key="score", sector_key="sector")
    return {"picks": selected, "filtered_stats": filtered,
            "total_candidates": len(candidates or [])}


# ---------------- 短线候选排序 ----------------

def rank_short_candidates(candidates, short_max, top_n=qk.DEFAULT_TOP_N,
                          max_per_sector=qk.MAX_PER_SECTOR):
    """短线候选; short_max==0 直接返回空仓提示结构。"""
    empty = {"picks": [], "filtered_stats": {}, "total_candidates": len(candidates or []),
             "empty_reason": None}
    if short_max == 0:
        empty["empty_reason"] = "冰点空仓: 短线名额为 0, 强制空仓"
        return empty
    filtered = {}
    pool = []
    for cand in candidates or []:
        reason = _hard_exclude_reason(cand)
        if reason:
            filtered[reason] = filtered.get(reason, 0) + 1
            continue
        tags = str(cand.get("tags") or "")
        if "一字通道板" in tags:
            filtered["one_word"] = filtered.get("one_word", 0) + 1
            continue
        if "烂板" in tags:
            filtered["rotten_board"] = filtered.get("rotten_board", 0) + 1
            continue
        if "尾盘板" in tags:
            filtered["tail_board"] = filtered.get("tail_board", 0) + 1
            continue
        cand = dict(cand)
        # 动能分 + 3日主线连续性加分; 5日乖离过热扣分
        base = _num(cand.get("score"))
        streak_bonus = min(6, 2 * _num(cand.get("sec_streak_days")))
        bias5 = _num(cand.get("bias5"))
        bias_penalty = 0.0
        if bias5 > 15:
            bias_penalty = 8
        elif bias5 > 10:
            bias_penalty = 4
        cand["score"] = round(base + streak_bonus - bias_penalty, 2)
        ref = _num(cand.get("price") or cand.get("entry_price"))
        atr_value = _num(cand.get("atr"))
        cand["stop_price"] = round(ref * 0.95, 3) if ref > 0 else cand.get("stop_price")
        capital = _num(cand.get("capital"), 500_000)
        cand["suggested_shares"] = qk.suggest_position(capital, ref, atr_value)
        cand["auction_note"] = "竞价高开+2%~+6%且量能充足介入; >+8%或水下放弃"
        pool.append(cand)
    limit = min(int(short_max), int(top_n))
    selected = qk.select_top_diversified(pool, top_n=limit,
                                         max_per_sector=max_per_sector,
                                         score_key="score", sector_key="sector")
    return {"picks": selected, "filtered_stats": filtered,
            "total_candidates": len(candidates or []), "empty_reason": None}


# ---------------- Markdown 报告 ----------------

def render_markdown_report(result):
    """体制 → 风险提示 → 现有持仓复核表 → Top5 精选表 → 过滤统计 → 可选 AI 摘要。"""
    regime = result.get("regime") or {}
    holdings_eval = result.get("holdings_eval") or []
    picks = result.get("picks") or []
    filtered_stats = result.get("filtered_stats") or {}
    warnings = result.get("warnings") or []
    ai_summary = result.get("ai_summary") or ""
    mode = result.get("mode") or ""

    lines = [f"# 双轨策略报告（{mode}）", ""]
    lines.append(f"## 体制：{regime.get('regime', '--')}")
    lines.append(f"- 仓位上限：{regime.get('position_cap', 0) * 100:.0f}%　"
                 f"月级名额：{regime.get('monthly_max', 0)}　"
                 f"短线名额：{regime.get('short_max', 0)}")
    lines.append(f"- 温度：{regime.get('temp', 0)}　阶段：{regime.get('stage', '--')}")
    lines.append(f"- 说明：{regime.get('reason', '')}")
    lines.append("")

    lines.append("## 风险提示")
    if warnings:
        for w in warnings:
            lines.append(f"- {w}")
    else:
        lines.append("- 无额外体制告警；严格执行硬止损与单行业≤2约束。")
    lines.append("")

    lines.append("## 现有持仓复核")
    if holdings_eval:
        lines.append("| 代码 | 名称 | 策略 | 动作 | 原因 | 紧急度 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for h in holdings_eval:
            lines.append(
                f"| {h.get('code', '')} | {h.get('name', '')} | {h.get('strategy', '')} "
                f"| {h.get('action', '')} | {h.get('reason', '')} | {h.get('urgency', '')} |")
    else:
        lines.append("- 无现有持仓。")
    lines.append("")

    lines.append("## 本期精选 Top")
    if picks:
        lines.append("| 代码 | 名称 | 行业 | 综合分 | 介入价上限 | 止损价 | 建议股数 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for p in picks:
            lines.append(
                f"| {p.get('code', '')} | {p.get('name', '')} | {p.get('sector', '')} "
                f"| {p.get('score', '')} | {p.get('max_entry_price', '')} "
                f"| {p.get('stop_price', '')} | {p.get('suggested_shares', '')} |")
    else:
        lines.append("- 本期无符合条件的候选。")
    lines.append("")

    lines.append("## 过滤统计")
    if filtered_stats:
        for k, v in sorted(filtered_stats.items()):
            lines.append(f"- {k}: {v}")
    else:
        lines.append("- 无过滤记录。")
    lines.append("")

    if ai_summary:
        lines.append("## AI 摘要（补充解读，不推翻硬止损与截断）")
        lines.append(ai_summary)
        lines.append("")
    return "\n".join(lines)
