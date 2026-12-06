#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""底背离信号质量模型(元标签, Meta-Labeling, López de Prado 2018)

框架:
- 主模型(方向): MACD底背离做多信号(monitor.detect_divergences)
- 元模型(质量): 学习"该信号是否值得做", 对每个信号输出 0-100 质量分
- 标签: 三重障碍法(Triple-Barrier) —— 上障碍=+2*ATR, 下障碍=-1*ATR,
  垂直障碍=确认日后10根K线; 先触上障碍计胜
- 特征: 只用确认日及之前的OHLCV数据(严格无未来函数)
- 部署: LogisticRegression 权重序列化到 model.json, 线上纯Python打分

无前视保证:
- 所有特征仅索引 <= cidx(确认日) 的数据
- 标签仅用 cidx+1 之后的数据
- 训练/验证按确认日时间切分(walk-forward)
"""
import json
import math
import os
import re
from bisect import bisect_right

import quant_kit as qk

BASE = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(BASE, "model.json")
DAY_MODEL_PATH = os.path.join(BASE, "model_day.json")

# 日线候选模型只使用市场状态特征，避免把形态和市场状态混在一个线性模型中。
DAY_FEATURES = [
    "ret20", "ret60", "ma60_pos", "ma20_slope", "atr_pct",
    "idx_ma60_pos", "idx_ret20",
]

# 特征名(顺序即模型系数顺序)
FEATURES = [
    "rsi14",          # 确认日RSI(14), 超卖程度
    "dif_inc_n",      # 背离强度: (dif2-dif1)/ATR, DIF抬升越多动能修复越好
    "zero_depth",     # 零轴深度: dif2/price2, 越负越超卖
    "price_drop",     # 新低幅度: price2/price1-1, 前置跌幅
    "ret20",          # 确认日前20根累计收益(下跌深度)
    "ret60",          # 确认日前60根累计收益
    "vol_ratio",      # 确认日量能/20日均量
    "vol_shrink",     # 二次探底缩量: 低点2附近量/两低点间均量
    "ma60_pos",       # 长期趋势位置: close/MA60-1
    "ma20_slope",     # MA20十根斜率
    "atr_pct",        # ATR(14)/price 波动率状态
    "off_low",        # 脱离低点幅度: 确认日收盘/低点2-1
    "pivot_gap",      # 形态时长: ln(两低点间隔根数)
    "hist_rise",      # MACD柱拐头(0/1): hist[cidx]>hist[cidx-1]
    "score",          # 原共振分
    "kdj_gold",       # KDJ金叉共振(0/1)
    "week_align",     # 周线同向(0/1)
    "vol_engulf",     # 放量反包(0/1)
    # --- 大盘环境/情绪/行业上下文(ctx, 确认日当日快照, 严格对齐) ---
    "idx_ma60_pos",   # 上证指数收盘/MA60-1: 大盘趋势位置
    "idx_ret20",      # 上证指数近20交易日收益: 大盘阶段动能
    "mood_temp",      # 涨停情绪温度(0-100, 缺失填中性50)
    "mood_zb_rate",   # 涨停炸板率(小数, 缺失填中性0.3)
    "ind_momentum",   # 确认日所属行业涨停股平均涨幅(行业动量)
]

# 特征交互项(基于线性模型系数重要性前6的两两乘积):
# 捕捉"深度超跌 x 高波动"等非线性组合, walk-forward AUC +0.005,
# 高分桶(>=60)样本外胜率 +3pct 且单调性改善
INTERACTIONS = [
    ("zero_depth", "ret60"), ("zero_depth", "rsi14"), ("zero_depth", "atr_pct"),
    ("zero_depth", "ma60_pos"), ("zero_depth", "ret20"), ("ret60", "rsi14"),
    ("ret60", "atr_pct"), ("ret60", "ma60_pos"), ("ret60", "ret20"),
    ("rsi14", "atr_pct"), ("rsi14", "ma60_pos"), ("rsi14", "ret20"),
    ("atr_pct", "ma60_pos"), ("atr_pct", "ret20"), ("ma60_pos", "ret20"),
    ("idx_ma60_pos", "zero_depth"),   # 深度超跌 x 弱市(跌势末端)
    ("idx_ret20", "rsi14"),           # 大盘动能 x 超卖修复
    ("mood_temp", "zero_depth"),      # 情绪温度 x 超跌深度
]

# 展开后特征名(模型系数的实际顺序)
EXPANDED = FEATURES + [f"{a}*{b}" for a, b in INTERACTIONS]


def expand_features(feat):
    """基础特征dict -> 展开向量(基础18维 + 交互15维), 供训练/打分共用"""
    vals = [float(feat[f]) for f in FEATURES]
    for a, b in INTERACTIONS:
        vals.append(float(feat[a]) * float(feat[b]))
    return vals


def cross_section_rank(feat_rows):
    """同日横截面 Rank 标准化, 缓解牛熊切换期线性截距漂移。

    feat_rows: [{feature: value}, ...]; 返回附加 *_rank 字段的新列表。
    训练脚本可在进入模型前调用; 线上纯 Python 打分接口保持向后兼容。
    """
    if not feat_rows:
        return []
    cols = {f: [float(row.get(f, 0.0) or 0.0) for row in feat_rows]
            for f in FEATURES}
    ranks = {f: qk.rank_values(cols[f]) for f in FEATURES}
    out = []
    for i, row in enumerate(feat_rows):
        new_row = dict(row)
        for f in FEATURES:
            new_row[f"{f}_rank"] = ranks[f][i]
        out.append(new_row)
    return out


# ---------------- 技术指标(纯Python, 只依赖历史) ----------------

def ema_series(vals, n):
    """EMA序列(与monitor.calc_macd同口径)"""
    k = 2 / (n + 1)
    out, e = [], None
    for v in vals:
        e = v if e is None else e + (v - e) * k
        out.append(e)
    return out


def macd_series(closes):
    dif = [f - s for f, s in zip(ema_series(closes, 12), ema_series(closes, 26))]
    dea = ema_series(dif, 9)
    hist = [2 * (d - e) for d, e in zip(dif, dea)]
    return dif, dea, hist


def rsi_series(closes, n=14):
    """Wilder RSI, 只依赖过去"""
    out = [None] * len(closes)
    gain = loss = 0.0
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        g, l = max(ch, 0), max(-ch, 0)
        if i <= n:
            gain += g
            loss += l
            if i == n:
                gain /= n
                loss /= n
                out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
        else:
            gain = (gain * (n - 1) + g) / n
            loss = (loss * (n - 1) + l) / n
            out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def atr_series(highs, lows, closes, n=14):
    """Wilder ATR"""
    out = [None] * len(closes)
    trs = [highs[0] - lows[0]]
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    if len(trs) <= n:
        return out
    a = sum(trs[1:n + 1]) / n
    out[n] = a
    for i in range(n + 1, len(closes)):
        a = (a * (n - 1) + trs[i]) / n
        out[i] = a
    return out


def ma_val(closes, i, n):
    """closes[i-n+1..i]的简单均值"""
    if i + 1 < n:
        return None
    return sum(closes[i - n + 1:i + 1]) / n


# ---------------- 特征计算(无未来函数的核心) ----------------

def build_features(klines, sig, ctx=None):
    """对单个底背离信号计算特征向量。

    klines: [[date, open, close, high, low, volume], ...] 前复权
    sig: {date1, date2, price1, price2, dif1, dif2, score, tags,
          confirm, confirm_close}
    ctx: {idx: 上证指数OHLCV列表, mood: {temp, zb_rate}, ind_mom: float}
         指数数据必须能严格对齐到确认日, 对不上返回None(丢弃样本, 防止
         静默填充引入偏差); 情绪缺失用中性值填充(仅近90天有数据)。
    返回 dict(特征名->值) 或 None(数据不足)。只用索引<=cidx的数据。
    """
    dates = [k[0] for k in klines]
    confirm = sig.get("confirm")
    if confirm not in dates:
        return None
    cidx = dates.index(confirm)
    if cidx < 65:      # 指标预热下限
        return None
    date1, date2 = sig.get("date1"), sig.get("date2")
    if date1 not in dates or date2 not in dates:
        return None
    p1, p2 = dates.index(date1), dates.index(date2)
    if not (0 < p1 < p2 <= cidx):
        return None

    # --- 指数特征: 严格对齐, 对不上丢弃样本, 防止静默填充 ---
    ctx = ctx or {}
    idx = ctx.get("idx")
    if not idx:
        return None
    idx_dates = [k[0] for k in idx]
    if confirm not in idx_dates:
        return None
    ii = idx_dates.index(confirm)
    if ii < 60:
        return None
    idx_c = [k[2] for k in idx]
    idx_ma60 = sum(idx_c[ii - 59:ii + 1]) / 60.0
    # --- 情绪特征: 仅近90天有数据, 缺失用中性值填充 ---
    mood = ctx.get("mood") or {}

    closes = [k[2] for k in klines]
    highs = [k[3] for k in klines]
    lows = [k[4] for k in klines]
    vols = [k[5] for k in klines]

    dif, dea, hist = macd_series(closes)
    rsi = rsi_series(closes, 14)
    atr = atr_series(highs, lows, closes, 14)
    if rsi[cidx] is None or atr[cidx] is None or not atr[cidx]:
        return None

    price2 = sig.get("price2") or closes[p2]
    dif2, dif1 = sig.get("dif2"), sig.get("dif1")
    if dif2 is None:
        dif2 = dif[p2]
    if dif1 is None:
        dif1 = dif[p1]
    price1 = sig.get("price1") or closes[p1]
    a = atr[cidx]

    def _mean(seg):
        return sum(seg) / len(seg) if seg else 0.0

    vol20 = _mean([v for v in vols[cidx - 20:cidx] if v > 0]) or 1.0
    seg_span = vols[p1:p2 + 1] or [1.0]
    near_low = vols[max(0, p2 - 3):p2 + 4] or [1.0]
    ma60 = ma_val(closes, cidx, 60)
    ma20_now = ma_val(closes, cidx, 20)
    ma20_prev = ma_val(closes, cidx - 10, 20)
    tags = set((sig.get("tags") or "").split(","))

    feat = {
        "rsi14": rsi[cidx],
        "dif_inc_n": (dif2 - dif1) / a,
        "zero_depth": dif2 / price2,
        "price_drop": price2 / price1 - 1,
        "ret20": closes[cidx] / closes[cidx - 20] - 1,
        "ret60": closes[cidx] / closes[cidx - 60] - 1,
        "vol_ratio": vols[cidx] / vol20,
        "vol_shrink": _mean(near_low) / (_mean(seg_span) or 1.0),
        "ma60_pos": closes[cidx] / ma60 - 1 if ma60 else 0.0,
        "ma20_slope": ma20_now / ma20_prev - 1 if ma20_now and ma20_prev else 0.0,
        "atr_pct": a / closes[cidx],
        "off_low": closes[cidx] / price2 - 1,
        "pivot_gap": math.log(max(p2 - p1, 1)),
        "hist_rise": 1.0 if hist[cidx] > hist[cidx - 1] else 0.0,
        "score": float(sig.get("score") or 0),
        "kdj_gold": 1.0 if "kdj_gold" in tags else 0.0,
        "week_align": 1.0 if "week_align" in tags else 0.0,
        "vol_engulf": 1.0 if "vol_engulf" in tags else 0.0,
        # --- ctx 上下文特征(指数取确认日及之前, 情绪缺失填中性) ---
        "idx_ma60_pos": idx_c[ii] / idx_ma60 - 1.0 if idx_ma60 else 0.0,
        "idx_ret20": (idx_c[ii] / idx_c[ii - 20] - 1.0
                      if ii >= 20 and idx_c[ii - 20] else 0.0),
        "mood_temp": (float(mood["temp"])
                      if mood.get("temp") is not None else 50.0),
        "mood_zb_rate": (float(mood["zb_rate"]) / 100.0
                         if mood.get("zb_rate") is not None else 0.3),
        "ind_momentum": float(ctx.get("ind_mom") or 0.0),
    }
    return feat


# ---------------- 三重障碍标签 ----------------

def triple_barrier_label(klines, cidx, atr_val, span=10,
                        up_mult=2.0, dn_mult=1.0):
    """三重障碍元标签: 自确认日收盘起, span根内先触上障碍(2*ATR)计1,
    先触下障碍(1*ATR)计0; 同根双触按开盘方向判断; 未触按到期收盘方向。"""
    closes = [k[2] for k in klines]
    entry = closes[cidx]
    up = entry * (1 + up_mult * atr_val / entry)
    dn = entry * (1 - dn_mult * atr_val / entry)
    end = min(cidx + span, len(klines) - 1)
    for j in range(cidx + 1, end + 1):
        hi, lo = klines[j][3], klines[j][4]
        hit_up, hit_dn = hi >= up, lo <= dn
        if hit_up and hit_dn:      # 同根双触: 按开盘位置近似
            return 1 if klines[j][1] > entry else 0
        if hit_up:
            return 1
        if hit_dn:
            return 0
    if end <= cidx:                # 无后续数据
        return None
    return 1 if closes[end] > entry else 0


# ---------------- 模型加载与打分(线上推理, 不依赖sklearn) ----------------

_MODEL = {"loaded": False, "mean": None, "std": None, "coef": None,
         "intercept": 0.0, "threshold": 50.0, "auc": None, "trained_at": "",
         "lo": None, "hi": None}
_DAY_MODEL = {"loaded": False}


def load_model(path=MODEL_PATH):
    is_day = (os.path.basename(path).startswith("model_day") or
              os.path.basename(path).startswith("day-"))
    target = _DAY_MODEL if is_day else _MODEL
    try:
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
        target.update(m)
        target["loaded"] = True
    except Exception:
        target["loaded"] = False
    return target["loaded"]


def _score_with_model(features, model, feature_names):
    """按指定特征子集执行线上纯Python LogisticRegression推理。"""
    if not model.get("loaded"):
        return None
    if (not model.get("std") or not model.get("mean")
            or not model.get("coef")):
        return None
    try:
        x = [float(features[name]) for name in feature_names]
    except (KeyError, TypeError, ValueError):
        return None
    if len(x) != len(model["coef"]):
        return None
    for i, v in enumerate(x):
        if math.isnan(v):
            return None
        lo = model["lo"][i] if model.get("lo") else None
        hi = model["hi"][i] if model.get("hi") else None
        if lo is not None and v < lo:
            v = lo
        if hi is not None and v > hi:
            v = hi
        sd = model["std"][i]
        x[i] = (v - model["mean"][i]) / (sd if sd > 1e-12 else 1.0)
    z = model["intercept"]
    for c, xi in zip(model["coef"], x):
        z += c * xi
    p = 1 / (1 + math.exp(-max(-30, min(30, z))))
    return round(p * 100, 1)


def model_score(features, path=MODEL_PATH):
    """使用默认模型对特征打分。"""
    if not _MODEL["loaded"] and not load_model():
        return None
    return _score_with_model(features, _MODEL, EXPANDED)


def _active_path(tf):
    try:
        from model_catalog import active_model_path
        return active_model_path(tf)
    except Exception:
        return DAY_MODEL_PATH if tf == "day" else MODEL_PATH


def model_score_for_tf(features, tf):
    """按周期加载当前激活模型; 加载失败时回退默认模型。"""
    path = _active_path(tf)
    is_day = tf == "day"
    target = _DAY_MODEL if is_day else _MODEL
    if not target.get("loaded") or target.get("_path") != path:
        if not load_model(path):
            return model_score(features)
        target["_path"] = path
    names = target.get("feature_names") or (DAY_FEATURES if is_day else EXPANDED)
    return _score_with_model(features, target, names) or model_score(features)


def _calibrated_score(raw100, model):
    if raw100 is None:
        return None
    bk = ((model.get("wf") or {}).get("buckets")) or []
    if not bk:
        return raw100
    try:
        pts = []
        for b in bk:
            win = b.get("win")
            if b.get("win") is None:
                continue
            key = str(b.get("key") or b.get("label") or "")
            nums = re.findall(r"\d+(?:\.\d+)?", key)
            if not nums:
                continue
            hi = 100.0 if key.startswith(">=") else float(nums[-1])
            pts.append((hi, float(b["win"])))
        pts.sort()
        xs, ys = [], []
        for hi, win in pts:
            if xs and hi <= xs[-1]:
                continue
            xs.append(hi)
            ys.append(win)
        if len(xs) < 2:
            return raw100
        xs = [0.0] + xs
        ys = [ys[0]] + ys
        i = min(bisect_right(xs, float(raw100)) - 1, len(xs) - 2)
        i = max(i, 0)
        t = (float(raw100) - xs[i]) / (xs[i + 1] - xs[i])
        return round(ys[i] + max(0.0, min(1.0, t)) * (ys[i + 1] - ys[i]), 1)
    except Exception:
        return raw100


def calibrated_score(raw100):
    """把默认模型分映射为样本外真实胜率。"""
    return _calibrated_score(raw100, _MODEL)


def calibrated_score_for_tf(raw100, tf):
    """按信号周期使用对应模型的样本外校准桶。"""
    if tf == "day" and _DAY_MODEL.get("loaded"):
        return _calibrated_score(raw100, _DAY_MODEL)
    return calibrated_score(raw100)
