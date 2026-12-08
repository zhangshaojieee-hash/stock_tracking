#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""量化筛选、风控、仓位与横截面标准化公共工具。

K线行格式与 webui/monitor 保持一致:
[date, open, close, high, low, volume]

本模块只使用标准库, 不引入 LightGBM/pandas, 便于在现有部署环境直接运行。
"""
import math

MIN_LISTED_BARS = 120          # 上市/可交易历史不足 120 根日K 视为次新股
MIN_AVG_AMOUNT = 1.0e8         # 近20日日均成交额下限(元); 成交额缺失时用 成交量*收盘价 估算
ATR_STOP_MULT = 0.75           # 止损 = 第二低点下方 0.75 ATR(日线)
MONTHLY_ATR_STOP_MULT = 1.1    # 月级/周线止损倍数(放宽防中线洗盘扫损)
RR_MIN = 2.0                   # 盈亏比下限
ONE_WAY_COST_PCT = 0.25        # 单边交易成本+滑点(%)
ROUND_TRIP_COST_PCT = ONE_WAY_COST_PCT * 2
ONE_WORD_BOARD_MAX_TURNOVER = 3.0  # 全天换手低于该阈值且开盘封板, 归类为一字通道板
WEAK_STAGES = ("冰点", "退潮")

DEFAULT_TOP_N = 5              # 默认精选数量
MAX_PER_SECTOR = 2             # 单行业最大入选只数
MONTHLY_MAX_CHASE_PCT = 3.5    # 月级候选最高可接受追高幅度(%)


def _num(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def atr(klines, n=14):
    """Wilder ATR; 数据不足时返回最近一根收盘价的 1.5% 作为保守波动率。"""
    if len(klines) < 2:
        return 0.0
    trs = []
    prev_close = _num(klines[0][2])
    for k in klines[1:]:
        high, low, close = _num(k[3]), _num(k[4]), _num(k[2])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
        prev_close = close
    if not trs:
        return 0.0
    period = min(n, len(trs))
    avg = sum(trs[:period]) / period
    for tr in trs[period:]:
        avg = (avg * (period - 1) + tr) / period
    return avg or close * 0.015


def avg_amount(klines, n=20):
    """近 n 根日均成交额(元)。行情接口未给成交额时, 用 成交量(手)*100*收盘价 估算。"""
    window = klines[-n:]
    if not window:
        return 0.0
    amounts = []
    for k in window:
        close, vol = _num(k[2]), _num(k[5])
        amounts.append(vol * 100.0 * close)
    return sum(amounts) / len(amounts)


def universe_reason(stock, klines):
    """返回不可交易原因; None 表示通过硬过滤。

    过滤口径: ST/*ST、历史K线不足120根、近20日日均成交额低于1亿元。
    """
    code = str(stock.get("code") or "").lower()
    name = str(stock.get("name") or "").upper()
    if code[:2] not in ("sh", "sz"):
        return "non_a_share"
    if "ST" in name:
        return "st"
    if len(klines) < MIN_LISTED_BARS:
        return "new_listed"
    if avg_amount(klines) < MIN_AVG_AMOUNT:
        return "illiquid"
    return None


def obv(klines):
    """能量潮 OBV 序列。"""
    out, prev, acc = [], None, 0.0
    for k in klines:
        close, vol = _num(k[2]), _num(k[5])
        if prev is not None:
            if close > prev:
                acc += vol
            elif close < prev:
                acc -= vol
        out.append(acc)
        prev = close
    return out


def cmf(klines, n=20):
    """Chaikin Money Flow; 返回最近 n 根的资金流量值, 区间约 [-1, 1]。"""
    window = klines[-n:]
    mfv, vol_sum = 0.0, 0.0
    for k in window:
        high, low, close, vol = (_num(k[3]), _num(k[4]), _num(k[2]), _num(k[5]))
        range_hl = high - low
        mfm = 0.0 if range_hl <= 0 else ((close - low) - (high - close)) / range_hl
        mfv += mfm * vol
        vol_sum += vol
    return mfv / vol_sum if vol_sum > 0 else 0.0


def vwap(klines, window=20):
    """近 window 根典型价 (H+L+C)/3 的成交量加权均价; window=None 计算整段。"""
    if window is None:
        segment = list(klines)
    else:
        segment = list(klines[-int(window):]) if window else []
    pv, vv = 0.0, 0.0
    for k in segment:
        high, low, close, vol = _num(k[3]), _num(k[4]), _num(k[2]), _num(k[5])
        typical = (high + low + close) / 3.0
        pv += typical * vol
        vv += vol
    return pv / vv if vv > 0 else 0.0


def anchored_vwap(klines, start_idx):
    """自 start_idx 起锚定 VWAP(典型价成交量加权); start_idx 越界返回 0。"""
    if start_idx is None or start_idx < 0 or start_idx >= len(klines):
        return 0.0
    return vwap(klines[start_idx:], window=None)


def bias_pct(closes, n=5):
    """收盘相对 n 日均线乖离率(%); 数据不足返回 0。"""
    closes = [_num(c) for c in closes]
    if len(closes) < 2:
        return 0.0
    n = max(1, int(n))
    segment = closes[-n:]
    ma = sum(segment) / len(segment)
    if ma <= 0:
        return 0.0
    return (closes[-1] / ma - 1.0) * 100.0


def fundamental_reject_reason(fin):
    """财务排雷: eps<=0 返回 "eps_non_positive"; ocf_ps<0 返回 "negative_ocf";
    字段缺失返回 None(不误杀)。fin 为 dict, 键 eps/ocf_ps。"""
    if not isinstance(fin, dict):
        return None
    eps = fin.get("eps")
    ocf = fin.get("ocf_ps")
    if eps is not None:
        try:
            if float(eps) <= 0:
                return "eps_non_positive"
        except (TypeError, ValueError):
            pass
    if ocf is not None:
        try:
            if float(ocf) < 0:
                return "negative_ocf"
        except (TypeError, ValueError):
            pass
    return None


def fundamental_bonus(fin):
    """现金转化率(ccr_avg/ccr)质量加分, 区间 [-3, +10]; 缺失返回 0。"""
    if not isinstance(fin, dict):
        return 0.0
    ccr = fin.get("ccr_avg")
    if ccr is None:
        ccr = fin.get("ccr")
    if ccr is None:
        return 0.0
    try:
        ccr = float(ccr)
    except (TypeError, ValueError):
        return 0.0
    if ccr <= 0:
        return -3.0
    if ccr >= 1.5:
        return 10.0
    # 0~1.5 线性映射到 0~10
    return round(ccr / 1.5 * 10.0, 2)


def sector_continuity(recent_day_pools, sector, min_daily_zt=2):
    """统计近几日板块活跃天数与累计涨停数。

    recent_day_pools: [{date, rows:[...]}], 最近一日在最后; row 含 hybk/sector。
    返回 (streak_days, total_zt); streak_days 为连续活跃尾部天数。
    """
    if not sector:
        return 0, 0
    active_days = 0
    total_zt = 0
    for day in recent_day_pools or []:
        rows = day.get("rows") or []
        cnt = 0
        for r in rows:
            sec = r.get("hybk") or r.get("sector") or ""
            if str(sec) == str(sector):
                cnt += 1
        if cnt >= int(min_daily_zt):
            active_days += 1
            total_zt += cnt
        else:
            active_days = 0
    return active_days, total_zt


def max_entry_price(ref_price, max_chase_pct=MONTHLY_MAX_CHASE_PCT):
    """次日/周一最高可接受介入价 = ref_price*(1+max_chase_pct/100)。"""
    ref = _num(ref_price)
    if ref <= 0:
        return 0.0
    return round(ref * (1.0 + _num(max_chase_pct) / 100.0), 3)


def select_top_diversified(candidates, top_n=DEFAULT_TOP_N,
                          max_per_sector=MAX_PER_SECTOR, score_key="score",
                          sector_key="sector"):
    """按综合分降序取 Top N, 单行业强制 <= max_per_sector; 候选为 dict, 返回列表。"""
    pool = [dict(c) for c in (candidates or [])]
    pool.sort(key=lambda c: -_num(c.get(score_key)))
    out = []
    sector_cnt = {}
    for c in pool:
        sec = str(c.get(sector_key) or "")
        if sector_cnt.get(sec, 0) >= int(max_per_sector):
            continue
        out.append(c)
        sector_cnt[sec] = sector_cnt.get(sec, 0) + 1
        if len(out) >= int(top_n):
            break
    return out


def rs_slope(closes, benchmark, n=20):
    """个股相对基准近 n 根的强弱斜率(归一化)。基准缺失返回 0。"""
    if len(closes) < n or len(benchmark) < n:
        return 0.0
    c, b = closes[-n:], benchmark[-n:]
    ratios = [x / y if y else 1.0 for x, y in zip(c, b)]
    mean_r = sum(ratios) / n
    num = sum((i - (n - 1) / 2) * (r - mean_r) for i, r in enumerate(ratios))
    den = sum((i - (n - 1) / 2) ** 2 for i in range(n))
    return num / den if den else 0.0


def valid_bounce(klines, p1, p2, atr_value, dif1, dif2):
    """底背离结构校验: 第二低点更低 + 两低点之间存在有效反弹波峰。

    反弹门槛: 中间最高价较第一低点反弹 >= 0.5 ATR, 或 DIF 自第一低点明显抬升并接近零轴。
    """
    if p1 < 0 or p2 <= p1 or p2 >= len(klines):
        return False
    low1, low2 = _num(klines[p1][4]), _num(klines[p2][4])
    if low2 > low1:
        return False
    seg_high = max(_num(k[3]) for k in klines[p1:p2 + 1])
    bounce_adr = seg_high - low1
    atr_value = atr_value or 0.0
    price_bounce = atr_value > 0 and bounce_adr >= 0.5 * atr_value
    dif_repair = dif2 > dif1 and dif2 >= -0.25
    return price_bounce or dif_repair


def breakout_confirmed(klines, idx):
    """右侧结构确认: 收盘站上 MA20, 或收复前一根高点且放量。"""
    if idx < 1 or idx >= len(klines):
        return False
    closes = [_num(k[2]) for k in klines[:idx + 1]]
    ma20 = sum(closes[-20:]) / min(20, len(closes))
    close = closes[-1]
    if close > ma20:
        return True
    prev = klines[idx - 1]
    return close > _num(prev[3]) and _num(klines[idx][5]) > _num(prev[5])


def resistance(highs, idx, lookback=60):
    """idx 之前最近的密集前高压力位; 无明显压力时返回 None。"""
    start = max(0, idx - lookback)
    window = highs[start:idx]
    if not window:
        return None
    target = max(window)
    return target if target > highs[idx] else None


def risk_reward(entry, stop, target):
    """盈亏比 = 上方空间 / 下方风险; 风控不足返回 0。"""
    entry, stop, target = _num(entry), _num(stop), _num(target)
    risk = entry - stop
    if risk <= 0:
        return 0.0
    return max(0.0, (target - entry) / risk)


def market_breadth(close_lists, ma_n=20):
    """站上 MA_n 的个股占比; close_lists 为多只个股收盘价序列。"""
    if not close_lists:
        return 0.5
    above = 0
    for closes in close_lists:
        if len(closes) < ma_n:
            continue
        ma = sum(closes[-ma_n:]) / ma_n
        if closes[-1] > ma:
            above += 1
    return above / len(close_lists)


def regime_allows_left(benchmark_closes, mood_stage):
    """左侧抄底信号体制门控: 冰点/退潮且基准跌破 MA60 时不允许左侧信号。"""
    if len(benchmark_closes) < 60:
        return True
    ma60 = sum(benchmark_closes[-60:]) / 60
    weak_market = benchmark_closes[-1] < ma60
    return not (weak_market and mood_stage in WEAK_STAGES)


def rank_values(values):
    """横截面 Rank 标准化, 输出 0~1; 相同取值取平均名次。"""
    vals = [_num(v) for v in values]
    n = len(vals)
    if n == 0:
        return []
    if n == 1:
        return [0.5]
    order = sorted(range(n), key=lambda i: vals[i])
    out = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j < n and vals[order[j]] == vals[order[i]]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        for k in range(i, j):
            out[order[k]] = avg_rank / n
        i = j
    return out


def zscore_values(values):
    """横截面 Z-score; 方差为 0 时返回全 0。"""
    vals = [_num(v) for v in values]
    n = len(vals)
    if n == 0:
        return []
    mean = sum(vals) / n
    var = sum((x - mean) ** 2 for x in vals) / n
    sd = math.sqrt(var)
    return [0.0 if sd == 0 else (x - mean) / sd for x in vals]


def auction_tradable(auction, sector_strength=0.0):
    """次日 9:25 集合竞价二次过滤。

    auction: {premium_pct, amount_ratio, sector_strength?}
    返回 (tradable, reason)。良性溢价 +2%~+6%; >8% 视为一致透支; 水下为弱势。
    """
    premium = _num(auction.get("premium_pct"))
    amount_ratio = _num(auction.get("amount_ratio"))
    sector = _num(auction.get("sector_strength", sector_strength))
    if premium < 0:
        return False, "水下弱势"
    if premium > 8:
        return False, "高开透支"
    if premium < 2 and amount_ratio < 0.05:
        return False, "竞价量能不足"
    if sector < -1:
        return False, "主线板块竞价走弱"
    return True, "良性竞价"


def suggest_position(capital, entry, atr_value, risk_pct=0.01, max_weight=0.20):
    """ATR 波动率平价仓位; 返回股数(整手)。高波动自动降仓。"""
    capital, entry, atr_value = _num(capital), _num(entry), _num(atr_value)
    if entry <= 0 or capital <= 0:
        return 0
    risk_per_share = max(atr_value, entry * 0.01)
    risk_budget = capital * risk_pct
    shares = int(risk_budget // (risk_per_share * 100)) * 100
    cap_shares = int(capital * max_weight // entry // 100) * 100
    return max(0, min(shares, cap_shares))


def position_cap(mood_stage):
    """情绪周期绑定的总仓位上限; 冰点/退潮最多两成。"""
    return 0.20 if mood_stage in WEAK_STAGES else 1.0
