#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite 存储层: 底背离信号 + 信号跟踪(复盘统计)
- WAL 模式, 线程局部连接(ThreadingHTTPServer 多线程/扫描线程/回填线程各持一个)
- 首次启动自动从旧 div_hist.json 导入历史信号, 导入后改名 .bak 保留
- 信号按 (code, tf, date2) 去重, 每日扫描 UPSERT 刷新最新快照与共振评分
"""
import json
import os
import re
import sqlite3
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data.db")
LEGACY_DIV_HIST = os.path.join(BASE, "div_hist.json")
SIGNAL_KEEP_DAYS = 730   # 信号保留2年(供复盘统计), 到期清理

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS div_signal(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL, tf TEXT NOT NULL, date2 TEXT NOT NULL,
  name TEXT, price REAL,
  date1 TEXT, price1 REAL, price2 REAL,
  dif1 REAL, dif2 REAL, dif_inc REAL, confirm TEXT,
  chg3 REAL, chg5 REAL,                 -- 低点2后3/5周期涨幅(表格展示, 自price2)
  score REAL DEFAULT 0, tags TEXT DEFAULT '',
  confirm_close REAL,                  -- 确认日收盘价(跟踪基准)
  scan_first TEXT, scan_last TEXT,
  UNIQUE(code, tf, date2)
);
CREATE INDEX IF NOT EXISTS idx_div_confirm ON div_signal(confirm);
CREATE INDEX IF NOT EXISTS idx_div_scan_last ON div_signal(scan_last);
CREATE INDEX IF NOT EXISTS idx_div_confirm_tf ON div_signal(confirm DESC, tf);
-- 信号跟踪: 确认日收盘后N个交易日收益%(自confirm_close), 供复盘统计
CREATE TABLE IF NOT EXISTS signal_track(
  signal_id INTEGER PRIMARY KEY REFERENCES div_signal(id) ON DELETE CASCADE,
  fwd3 REAL, fwd5 REAL, fwd10 REAL, fwd20 REAL, fwd60 REAL,
  upd TEXT
);
CREATE INDEX IF NOT EXISTS idx_track_upd ON signal_track(upd);
CREATE INDEX IF NOT EXISTS idx_sig_track_fwd20
  ON signal_track(fwd20) WHERE fwd20 IS NOT NULL;

-- AI选股结果: 每个选股日(pick_date)一组, rank 1-10; source: ai=deepseek精选 / model=模型分降级
CREATE TABLE IF NOT EXISTS ai_pick(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pick_date TEXT NOT NULL, rank INTEGER,
  code TEXT NOT NULL, name TEXT, tf TEXT DEFAULT 'day', price REAL,
  ml_score REAL, score REAL, tags TEXT,
  reason TEXT, source TEXT, created TEXT,
  UNIQUE(pick_date, code)
);
CREATE INDEX IF NOT EXISTS idx_ai_pick_date ON ai_pick(pick_date);

-- 涨停股池: 每个交易日一份快照(东财涨停池, 已剔除科创板/ST/北交所)
-- score=短线动能分, tags=结构标签(首板/2连板/早封/板块效应...)
CREATE TABLE IF NOT EXISTS zt_pool(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL, code TEXT NOT NULL, name TEXT,
  price REAL, pct REAL, ltsz REAL, hs REAL,
  lbc INTEGER, fbt INTEGER, zbc INTEGER,
  days INTEGER, ct INTEGER, hybk TEXT, fund REAL,
  score REAL, tags TEXT,
  UNIQUE(date, code)
);
CREATE INDEX IF NOT EXISTS idx_zt_pool_date ON zt_pool(date);

-- 市场情绪快照: 每交易日一条
CREATE TABLE IF NOT EXISTS zt_mood(
  date TEXT PRIMARY KEY,
  zt_n INTEGER, dt_n INTEGER, zb_n INTEGER,
  max_lbc INTEGER, lbc2_n INTEGER, zb_rate REAL,
  temp REAL, stage TEXT, created TEXT
);

-- AI选股成绩跟踪: 自选股日收盘价(涨停价)起算 fwd1/3/5 收盘收益%
CREATE TABLE IF NOT EXISTS ai_pick_track(
  pick_date TEXT NOT NULL, code TEXT NOT NULL,
  fwd1 REAL, fwd3 REAL, fwd5 REAL, upd TEXT,
  PRIMARY KEY(pick_date, code)
);

-- 财务质量缓存: 现金转化率ccr=每股经营现金流/每股收益(近4期, 东财业绩报表)
-- 利润<=0时ccr=NULL(亏损); 7天过期重拉(财报按季度更新)
CREATE TABLE IF NOT EXISTS fin_quality(
  code TEXT PRIMARY KEY,
  eps REAL, ocf_ps REAL, ccr REAL, ccr_avg REAL,
  report_date TEXT, updated TEXT
);

-- 全市场扫描K线缓存: 每标的每周期一份, 每日扫描最多一次网络拉取;
-- 列序与 webui.fetch_kline 完全一致 [date, open, close, high, low, volume]
CREATE TABLE IF NOT EXISTS kline_scan_cache(
  code TEXT NOT NULL, tf TEXT NOT NULL, label TEXT NOT NULL,
  o REAL, c REAL, h REAL, l REAL, v REAL,
  PRIMARY KEY(code, tf, label)
);
CREATE INDEX IF NOT EXISTS idx_ksc ON kline_scan_cache(code, tf, label DESC);
-- meta: 最近一次全量刷新时间(超7天强制全量, 修正前复权漂移)
CREATE TABLE IF NOT EXISTS kline_scan_meta(
  code TEXT NOT NULL, tf TEXT NOT NULL,
  full_date TEXT, full_ts REAL,
  PRIMARY KEY(code, tf)
);

-- 研究/回测专用行情: 日线为唯一原始来源, 周线只由研究日线聚合生成;
-- 不读取或覆盖实时扫描表中的直接周线。
CREATE TABLE IF NOT EXISTS research_kline(
  code TEXT NOT NULL, tf TEXT NOT NULL, label TEXT NOT NULL,
  o REAL NOT NULL, c REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL, v REAL NOT NULL,
  PRIMARY KEY(code, tf, label)
);
CREATE INDEX IF NOT EXISTS idx_research_kline
  ON research_kline(code, tf, label DESC);

-- 展示用股票资料缓存: 不参与训练和模型特征，仅用于底背离列表行业/概念展示
-- primary_business=最新财报主营利润最高的业务, 用作每只股票的唯一代表分类
CREATE TABLE IF NOT EXISTS stock_profile(
  code TEXT PRIMARY KEY,
  industry TEXT DEFAULT '',
  region TEXT DEFAULT '',
  concepts TEXT DEFAULT '',
  primary_concept TEXT DEFAULT '',
  primary_business TEXT DEFAULT '',
  fetched_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stock_profile_fetched
  ON stock_profile(fetched_at);

-- 不可变的底背离扫描快照: 保存扫描当时的完整信号行, 不随后续扫描覆盖
CREATE TABLE IF NOT EXISTS div_snapshot(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  captured_at REAL NOT NULL,
  captured_date TEXT NOT NULL,
  scan_date TEXT NOT NULL,
  data_asof TEXT NOT NULL,
  trigger TEXT NOT NULL DEFAULT 'auto',
  row_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_div_snapshot_captured
  ON div_snapshot(captured_at DESC);
CREATE TABLE IF NOT EXISTS div_snapshot_row(
  snapshot_id INTEGER NOT NULL REFERENCES div_snapshot(id) ON DELETE CASCADE,
  code TEXT NOT NULL,
  tf TEXT NOT NULL,
  date2 TEXT NOT NULL,
  row_json TEXT NOT NULL,
  PRIMARY KEY(snapshot_id, code, tf, date2)
);
CREATE INDEX IF NOT EXISTS idx_div_snapshot_row_snapshot
  ON div_snapshot_row(snapshot_id);
-- 早于默认4根确认的展示版本, 与主信号表和跟踪收益完全隔离
CREATE TABLE IF NOT EXISTS div_snapshot_lag_row(
  snapshot_id INTEGER NOT NULL REFERENCES div_snapshot(id) ON DELETE CASCADE,
  lag INTEGER NOT NULL,
  code TEXT NOT NULL,
  tf TEXT NOT NULL,
  date2 TEXT NOT NULL,
  row_json TEXT NOT NULL,
  PRIMARY KEY(snapshot_id, lag, code, tf, date2)
);
CREATE INDEX IF NOT EXISTS idx_div_snapshot_lag_row
  ON div_snapshot_lag_row(snapshot_id, lag);

-- Immutable full-market golden-spoon scan snapshots; independent of div_signal.
CREATE TABLE IF NOT EXISTS golden_spoon_snapshot(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  captured_at REAL NOT NULL,
  scan_date TEXT NOT NULL,
  data_asof TEXT NOT NULL,
  rule TEXT NOT NULL DEFAULT 'strict',
  timeframe TEXT NOT NULL DEFAULT 'day',
  row_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS golden_spoon_snapshot_row(
  snapshot_id INTEGER NOT NULL REFERENCES golden_spoon_snapshot(id) ON DELETE CASCADE,
  code TEXT NOT NULL,
  start_date TEXT NOT NULL,
  row_json TEXT NOT NULL,
  PRIMARY KEY(snapshot_id, code, start_date)
);
CREATE INDEX IF NOT EXISTS idx_golden_spoon_snapshot_date
  ON golden_spoon_snapshot(captured_at DESC);

CREATE TABLE IF NOT EXISTS research_build_meta(
  id INTEGER PRIMARY KEY CHECK(id=1),
  built_at TEXT NOT NULL,
  rule_version TEXT NOT NULL,
  source_daily_rows INTEGER NOT NULL,
  research_daily_rows INTEGER NOT NULL,
  research_weekly_rows INTEGER NOT NULL,
  invalid_daily_rows INTEGER NOT NULL,
  excluded_week_rows INTEGER NOT NULL,
  code_count INTEGER NOT NULL,
  source_min TEXT,
  source_max TEXT
);

-- RSS资讯缓存与可解释标注: 来源、实体、事件和情绪均保留原始JSON
CREATE TABLE IF NOT EXISTS news_article(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  guid TEXT NOT NULL UNIQUE,
  dedup_key TEXT,
  source_rank INTEGER DEFAULT 0,
  title TEXT NOT NULL,
  summary TEXT DEFAULT '',
  content TEXT DEFAULT '',
  link TEXT DEFAULT '',
  source TEXT DEFAULT '',
  published_at TEXT,
  fetched_at TEXT NOT NULL,
  tickers TEXT DEFAULT '[]',
  industries TEXT DEFAULT '[]',
  event_tags TEXT DEFAULT '[]',
  sentiment_score REAL,
  sentiment_label TEXT,
  sentiment_confidence REAL,
  source_tier TEXT DEFAULT 'neutral',
  hour_tier TEXT,
  hour_label TEXT,
  note TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_published ON news_article(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_news_source ON news_article(source);
CREATE INDEX IF NOT EXISTS idx_news_sentiment ON news_article(sentiment_label);
"""


def conn():
    c = getattr(_local, "conn", None)
    if c is None:
        c = sqlite3.connect(DB_PATH, timeout=20)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA foreign_keys=ON")
        _local.conn = c
    return c


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _news_source_rank(source):
    """Return a stable priority for choosing one article across sources."""
    source = str(source or "")
    if "财联社" in source:
        return 100
    if "澎湃" in source:
        return 90
    if "新浪" in source:
        return 80
    if "东方财富" in source:
        return 75
    if "36氪" in source:
        return 70
    return 50


def _news_dedup_key(title, published_at):
    """Normalize title and date so syndicated copies share one identity."""
    normalized = re.sub(r"[\W_]+", "", str(title or "").casefold(), flags=re.UNICODE)
    if not normalized:
        return ""
    day = str(published_at or "")[:10]
    return f"{day}|{normalized}" if day else normalized


def _migrate_news_dedup(c):
    """Backfill keys and remove old cross-source duplicates once at startup."""
    rows = c.execute(
        "SELECT id, title, published_at, source, source_rank FROM news_article "
        "ORDER BY id"
    ).fetchall()
    winners = {}
    remove_ids = []
    for row in rows:
        key = _news_dedup_key(row[1], row[2])
        rank = max(int(row[4] or 0), _news_source_rank(row[3]))
        current = winners.get(key)
        candidate = (rank, row[0])
        if current is None or candidate > current[0]:
            if current is not None:
                remove_ids.append(current[1])
            winners[key] = (candidate, row[0])
        else:
            remove_ids.append(row[0])
    if remove_ids:
        c.executemany("DELETE FROM news_article WHERE id=?", ((row_id,) for row_id in remove_ids))
    for key, (_, row_id) in winners.items():
        c.execute("UPDATE news_article SET dedup_key=?, source_rank=? WHERE id=?",
                  (key, _news_source_rank(c.execute(
                      "SELECT source FROM news_article WHERE id=?", (row_id,)).fetchone()[0]), row_id))
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_news_dedup_key ON news_article(dedup_key)")


def init():
    """建表 + 旧JSON一次性导入 + 过期清理(启动时调用一次)"""
    with conn() as c:
        c.executescript(SCHEMA)
        pcols = {r[1] for r in c.execute("PRAGMA table_info(stock_profile)")}
        if "primary_concept" not in pcols:
            c.execute("ALTER TABLE stock_profile ADD COLUMN primary_concept TEXT DEFAULT ''")
        if "primary_business" not in pcols:
            c.execute("ALTER TABLE stock_profile ADD COLUMN primary_business TEXT DEFAULT ''")
        # 增量迁移: 模型质量分(元标签模型输出, 0-100, NULL=未打分)
        cols = {r[1] for r in c.execute("PRAGMA table_info(div_signal)")}
        if "ml_score" not in cols:
            c.execute("ALTER TABLE div_signal ADD COLUMN ml_score REAL")
        # 增量迁移: AI选股附加字段(涨停结构JSON: lbc/hs/ltsz/fbt/hybk等)
        acols = {r[1] for r in c.execute("PRAGMA table_info(ai_pick)")}
        if "extra" not in acols:
            c.execute("ALTER TABLE ai_pick ADD COLUMN extra TEXT")
        ncols = {r[1] for r in c.execute("PRAGMA table_info(news_article)")}
        if "dedup_key" not in ncols:
            c.execute("ALTER TABLE news_article ADD COLUMN dedup_key TEXT")
        if "source_rank" not in ncols:
            c.execute("ALTER TABLE news_article ADD COLUMN source_rank INTEGER DEFAULT 0")
        gcols = {r[1] for r in c.execute("PRAGMA table_info(golden_spoon_snapshot)")}
        if "rule" not in gcols:
            c.execute("ALTER TABLE golden_spoon_snapshot ADD COLUMN rule TEXT NOT NULL DEFAULT 'strict'")
        if "timeframe" not in gcols:
            c.execute("ALTER TABLE golden_spoon_snapshot ADD COLUMN timeframe TEXT NOT NULL DEFAULT 'day'")
        _migrate_news_dedup(c)
    _migrate_legacy()
    prune()
    prune_zt()


def _migrate_legacy():
    if not os.path.exists(LEGACY_DIV_HIST):
        return
    days = _load_json(LEGACY_DIV_HIST, {}).get("days", {})
    if not isinstance(days, dict):
        days = {}
    # 同一信号(按第二低点去重)取首末扫描日; 后扫描日的chg3/chg5可能从None变为有值
    merged = {}
    for d in sorted(days):
        for r in days[d]:
            key = (r.get("code"), r.get("tf"), r.get("date2"))
            if not all(key):
                continue
            if key in merged:
                row = merged[key]
                row["scan_last"] = d
                if r.get("chg3") is not None:
                    row["chg3"] = r.get("chg3")
                if r.get("chg5") is not None:
                    row["chg5"] = r.get("chg5")
            else:
                merged[key] = {**r, "scan_first": d, "scan_last": d}
    with conn() as c:
        for r in merged.values():
            _upsert_signal(c, r)
    try:
        os.replace(LEGACY_DIV_HIST, LEGACY_DIV_HIST + ".bak")
    except OSError:
        pass


def _upsert_signal(c, r):
    """单条信号UPSERT: 保留scan_first/confirm_close(首次), 刷新其余快照字段;
    ml_score由扫描时的模型打分提供, 未提供时保留旧值"""
    c.execute(
        """INSERT INTO div_signal(code, tf, date2, name, price, date1, price1, price2,
               dif1, dif2, dif_inc, confirm, chg3, chg5, score, tags,
               confirm_close, scan_first, scan_last, ml_score)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(code, tf, date2) DO UPDATE SET
               name=excluded.name, price=excluded.price, date1=excluded.date1,
               price1=excluded.price1, price2=excluded.price2,
               dif1=excluded.dif1, dif2=excluded.dif2, dif_inc=excluded.dif_inc,
               confirm=excluded.confirm, chg3=excluded.chg3, chg5=excluded.chg5,
               score=excluded.score, tags=excluded.tags,
               scan_last=excluded.scan_last,
               ml_score=COALESCE(excluded.ml_score, div_signal.ml_score)""",
        (r["code"], r["tf"], r["date2"], r.get("name"), r.get("price"),
         r.get("date1"), r.get("price1"), r.get("price2"),
         r.get("dif1"), r.get("dif2"), r.get("dif_inc"),
         r.get("confirm"), r.get("chg3"), r.get("chg5"),
         r.get("score", 0) or 0, r.get("tags", "") or "",
         r.get("confirm_close"), r.get("scan_first"), r.get("scan_last"),
         r.get("ml_score")))
    sig_id = c.execute(
        "SELECT id FROM div_signal WHERE code=? AND tf=? AND date2=?",
        (r["code"], r["tf"], r["date2"])).fetchone()
    if sig_id and r.get("confirm_close") is not None:
        c.execute("INSERT OR IGNORE INTO signal_track(signal_id) VALUES(?)",
                  (sig_id[0],))


def upsert_signals(rows, scan_date):
    """批量写入一个扫描日的信号(每日扫描完成后调用)"""
    with conn() as c:
        for r in rows:
            if r.get("_lag_only"):
                continue
            r = {k: v for k, v in r.items() if not k.startswith("_")}
            r = {**r, "scan_first": scan_date, "scan_last": scan_date}
            _upsert_signal(c, r)


def prune():
    """清理超过 SIGNAL_KEEP_DAYS 未再扫到的信号(及其跟踪行)"""
    with conn() as c:
        c.execute("DELETE FROM div_signal WHERE scan_last < date('now', ?)",
                  (f"-{SIGNAL_KEEP_DAYS} day",))


def last_scan_date():
    with conn() as c:
        row = c.execute("SELECT MAX(scan_last) FROM div_signal").fetchone()
        return row[0] if row else None


def create_div_snapshot(rows, scan_date, data_asof, trigger="auto"):
    """保存一份不可变的底背离扫描快照, 返回快照ID。

    The default four-bar rows remain the canonical snapshot. Earlier confirmation
    variants are stored separately so historical signal and tracking tables are
    never rewritten.
    """
    captured_at = time.time()
    all_rows = [dict(row) for row in (rows or [])]
    clean = [row for row in all_rows if not row.get("_lag_only")]
    with conn() as c:
        cur = c.execute(
            """INSERT INTO div_snapshot
               (captured_at, captured_date, scan_date, data_asof, trigger, row_count)
               VALUES(?,?,?,?,?,?)""",
            (captured_at, time.strftime("%Y-%m-%d", time.localtime(captured_at)),
             str(scan_date), str(data_asof), str(trigger), len(clean)))
        snapshot_id = cur.lastrowid
        c.executemany(
            """INSERT OR REPLACE INTO div_snapshot_row
               (snapshot_id, code, tf, date2, row_json)
               VALUES(?,?,?,?,?)""",
            [(snapshot_id, str(row.get("code") or ""), str(row.get("tf") or ""),
              str(row.get("date2") or ""),
              json.dumps({k: v for k, v in row.items() if not k.startswith("_")},
                         ensure_ascii=False))
             for row in clean
             if row.get("code") and row.get("tf") and row.get("date2")])
        lag_rows = []
        for row in all_rows:
            variants = list(row.get("_lag_rows") or [])
            if row.get("_lag_only"):
                variants.append(row)
            for variant in variants:
                lag = int(variant.get("lag") or 0)
                if lag not in (2, 3) or not row.get("code") or not row.get("tf") or not row.get("date2"):
                    continue
                variant_row = {k: v for k, v in variant.items()
                               if not k.startswith("_")}
                lag_rows.append((snapshot_id, lag, str(row["code"]), str(row["tf"]),
                                 str(row["date2"]), json.dumps(variant_row, ensure_ascii=False)))
        if lag_rows:
            c.executemany(
                """INSERT OR REPLACE INTO div_snapshot_lag_row
                   (snapshot_id, lag, code, tf, date2, row_json)
                   VALUES(?,?,?,?,?,?)""", lag_rows)
    return snapshot_id


def div_snapshots(limit=60):
    """返回最近的不可变底背离扫描快照元数据。"""
    with conn() as c:
        rows = c.execute(
            """SELECT id, captured_at, captured_date, scan_date, data_asof,
                      trigger, row_count
               FROM div_snapshot ORDER BY captured_at DESC LIMIT ?""",
            (max(1, min(int(limit or 60), 365)),)).fetchall()
    return [dict(row) for row in rows]


def create_golden_spoon_snapshot(rows, scan_date, data_asof, rule="strict", timeframe="day"):
    """Persist an immutable golden-spoon state snapshot without touching other signals."""
    captured_at = time.time()
    # Keep insufficient-history rows too; an empty start_date is a valid marker
    # for a scanned stock without a qualifying event.
    clean = [dict(row) for row in (rows or []) if row.get("code")]
    with conn() as c:
        cur = c.execute(
            "INSERT INTO golden_spoon_snapshot(captured_at,scan_date,data_asof,rule,timeframe,row_count) VALUES(?,?,?,?,?,?)",
            (captured_at, str(scan_date), str(data_asof), str(rule), str(timeframe), len(clean)))
        snapshot_id = cur.lastrowid
        c.executemany(
            "INSERT INTO golden_spoon_snapshot_row(snapshot_id,code,start_date,row_json) VALUES(?,?,?,?)",
            [(snapshot_id, str(row["code"]), str(row.get("start_date") or ""),
              json.dumps(row, ensure_ascii=False)) for row in clean])
    return snapshot_id


def golden_spoon_snapshots(limit=60, rule=None, timeframe="day"):
    with conn() as c:
        query = "SELECT id,captured_at,scan_date,data_asof,rule,timeframe,row_count FROM golden_spoon_snapshot"
        args = []
        if rule in ("strict", "wide"):
            query += " WHERE rule=?"
            args.append(rule)
        if timeframe in ("day", "week"):
            query += " AND timeframe=?" if args else " WHERE timeframe=?"
            args.append(timeframe)
        query += " ORDER BY captured_at DESC LIMIT ?"
        args.append(max(1, min(int(limit or 60), 365)))
        rows = c.execute(query, args).fetchall()
    return [dict(row) for row in rows]


def golden_spoon_snapshot_rows(snapshot_id):
    with conn() as c:
        meta = c.execute(
            "SELECT id,captured_at,scan_date,data_asof,rule,timeframe,row_count FROM golden_spoon_snapshot WHERE id=?",
            (int(snapshot_id),)).fetchone()
        if not meta:
            return None, []
        rows = c.execute(
            "SELECT row_json FROM golden_spoon_snapshot_row WHERE snapshot_id=? ORDER BY code,start_date",
            (int(snapshot_id),)).fetchall()
    out = []
    for row in rows:
        try:
            out.append(json.loads(row[0]))
        except (TypeError, ValueError):
            continue
    return dict(meta), out


def div_snapshot_rows(snapshot_id, lag=4):
    """读取指定快照中的信号行；新确认结构只支持2/3/4根。"""
    lag = int(lag) if str(lag).isdigit() else 4
    lag = lag if lag in (2, 3, 4) else 4
    with conn() as c:
        meta = c.execute(
            """SELECT id, captured_at, captured_date, scan_date, data_asof,
                      trigger, row_count
               FROM div_snapshot WHERE id=?""", (int(snapshot_id),)).fetchone()
        if not meta:
            return None, []
        if lag < 4:
            rows = c.execute(
                """SELECT row_json FROM div_snapshot_lag_row
                   WHERE snapshot_id=? AND lag=?""", (int(snapshot_id), lag)).fetchall()
            if not rows:
                rows = c.execute(
                    "SELECT row_json FROM div_snapshot_row WHERE snapshot_id=?",
                    (int(snapshot_id),)).fetchall()
                # Old snapshots predate the lag table. Use cached market labels
                # to provide a read-only compatibility view without rewriting data.
                labels_by_key = {}
                for cached in c.execute(
                    "SELECT code,tf,label FROM kline_scan_cache "
                    "WHERE tf IN ('day','week')"
                ).fetchall():
                    key = (str(cached["code"]), str(cached["tf"]))
                    labels_by_key.setdefault(key, []).append(cached["label"])
                for labels in labels_by_key.values():
                    labels.sort()
            else:
                labels_by_key = {}
        else:
            rows = c.execute(
                "SELECT row_json FROM div_snapshot_row WHERE snapshot_id=?",
                (int(snapshot_id),)).fetchall()
            labels_by_key = {}
    out = []
    for row in rows:
        try:
            item = json.loads(row["row_json"])
        except (TypeError, ValueError):
            continue
        if lag < 4 and not item.get("lag"):
            key = (str(item.get("code") or ""), str(item.get("tf") or ""))
            labels = labels_by_key.get(key, [])
            try:
                next_index = labels.index(item["date2"]) + lag
            except (ValueError, KeyError):
                continue
            if next_index >= len(labels):
                continue
            item["confirm"] = labels[next_index]
            item["confirm_close"] = None
        item.pop("confirm_variants", None)
        item["lag"] = lag
        item["scan"] = meta["scan_date"]
        item["snapshot_id"] = meta["id"]
        out.append(item)
    return dict(meta), out


def div_rows(keep_days=30):
    """表格展示: 最近 keep_days 个扫描日内出现过的信号(按确认日期倒序)"""
    with conn() as c:
        rows = c.execute(
            """SELECT s.code, s.name, s.price, s.tf,
                      CASE s.tf WHEN 'day' THEN '日线' ELSE '周线' END AS tf_name,
                      s.date1, s.date2, s.price1, s.price2,
                      s.dif1, s.dif2, s.dif_inc, s.chg3, s.chg5,
                      s.confirm, s.score, s.tags, s.ml_score, s.scan_last AS scan,
                      COALESCE(p.industry, '') AS industry,
                      COALESCE(p.region, '') AS region,
                      COALESCE(p.concepts, '') AS concepts,
                      COALESCE(p.primary_concept, '') AS primary_concept,
                      COALESCE(p.primary_business, '') AS primary_business
               FROM div_signal s
               LEFT JOIN stock_profile p ON p.code=s.code
               WHERE s.scan_last >= date('now', ?)
               ORDER BY s.confirm DESC, s.code DESC""",
            (f"-{keep_days} day",)).fetchall()
    return [dict(r) for r in rows]


def stock_profiles(codes):
    """返回展示用资料缓存: {code: row}."""
    codes = [str(code) for code in codes if code]
    if not codes:
        return {}
    out = {}
    with conn() as c:
        # Keep the IN list below SQLite's conservative variable limit.
        for start in range(0, len(codes), 500):
            batch = codes[start:start + 500]
            marks = ",".join("?" for _ in batch)
            rows = c.execute(
                f"SELECT code, industry, region, concepts, primary_concept, "
                f"primary_business, fetched_at FROM stock_profile WHERE code IN ({marks})", batch).fetchall()
            out.update({row["code"]: dict(row) for row in rows})
    return out


def save_stock_profiles(rows):
    """保存展示资料，不改变训练数据或信号模型字段。"""
    clean = [r for r in rows if r.get("code")]
    if not clean:
        return
    with conn() as c:
        c.executemany(
            """INSERT OR REPLACE INTO stock_profile
               (code, industry, region, concepts, primary_concept, primary_business, fetched_at)
               VALUES(?,?,?,?,?,?,?)""",
            [(r["code"], r.get("industry", ""), r.get("region", ""),
              r.get("concepts", ""), r.get("primary_concept", ""),
              r.get("primary_business", ""), float(r.get("fetched_at") or time.time()))
             for r in clean])


def pending_track(min_confirm=None, limit=2000):
    """待回填信号: 跟踪行缺失或任一fwd为空; 只取最近400天内的(保证800根K线能覆盖)"""
    q = """SELECT s.id, s.code, s.tf, s.confirm, s.confirm_close
           FROM div_signal s
           LEFT JOIN signal_track t ON t.signal_id = s.id
           WHERE (t.signal_id IS NULL OR t.fwd3 IS NULL OR t.fwd5 IS NULL
                  OR t.fwd10 IS NULL OR t.fwd20 IS NULL OR t.fwd60 IS NULL)
             AND s.confirm >= date('now', '-400 day')
             AND (:mc IS NULL OR s.confirm >= :mc)
           ORDER BY s.confirm DESC LIMIT :lim"""
    with conn() as c:
        rows = c.execute(q, {"mc": min_confirm, "lim": limit}).fetchall()
    return [dict(r) for r in rows]


def update_track(signal_id, fwd):
    """写入/覆盖信号跟踪收益; fwd为{fwd3..fwd60}, None字段也写入(显式未知)"""
    cols = ["fwd3", "fwd5", "fwd10", "fwd20", "fwd60"]
    vals = tuple(fwd.get(n) for n in cols)
    with conn() as c:
        exists = c.execute("SELECT 1 FROM signal_track WHERE signal_id=?",
                           (signal_id,)).fetchone()
        if exists:
            sets = ",".join(f"{n}=?" for n in cols)
            c.execute(f"UPDATE signal_track SET {sets},upd=date('now')"
                      " WHERE signal_id=?", vals + (signal_id,))
        else:
            c.execute(
                f"INSERT INTO signal_track(signal_id,{','.join(cols)},upd)"
                " VALUES(?,?,?,?,?,?,date('now'))",
                (signal_id, *vals))


# ---------------- AI选股结果 ----------------

def save_ai_picks(pick_date, rows):
    """保存一组选股结果(同日覆盖); rows=[{code,name,price,score,tags,reason,source,extra},...]
    extra为涨停结构JSON(lbc/hs/ltsz/fbt/hybk等), 供前端展示"""
    now = time.strftime("%Y-%m-%d %H:%M")
    with conn() as c:
        c.execute("DELETE FROM ai_pick WHERE pick_date=?", (pick_date,))
        for i, r in enumerate(rows, 1):
            extra = r.get("extra")
            c.execute(
                """INSERT OR REPLACE INTO ai_pick
                   (pick_date, rank, code, name, tf, price, ml_score, score,
                    tags, reason, source, created, extra)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pick_date, i, r["code"], r.get("name"), "day", r.get("price"),
                 r.get("ml_score"), r.get("score"), r.get("tags") or "",
                 r.get("reason") or "", r.get("source") or "model", now,
                 json.dumps(extra, ensure_ascii=False) if extra else None))
        # 覆盖选股结果时同步清掉旧成绩, 由回填线程重新跟踪
        c.execute("DELETE FROM ai_pick_track WHERE pick_date=?", (pick_date,))


def last_ai_pick_date():
    """最近一次选股日期(无结果返回None)"""
    with conn() as c:
        return c.execute("SELECT MAX(pick_date) FROM ai_pick").fetchone()[0]


def ai_picks_latest():
    """最近一次选股结果: (pick_date, rows按rank排序, extra已并入row)"""
    with conn() as c:
        d = c.execute("SELECT MAX(pick_date) FROM ai_pick").fetchone()[0]
        if not d:
            return None, []
        rows = c.execute(
            """SELECT rank, code, name, price, ml_score, score, tags,
                      reason, source, created, extra FROM ai_pick
               WHERE pick_date=? ORDER BY rank""", (d,)).fetchall()
    out = []
    for r in rows:
        row = dict(r)
        try:
            row["extra"] = json.loads(row.pop("extra") or "{}") or {}
        except Exception:
            row["extra"] = {}
        out.append(row)
    return d, out


def pending_pick_track(limit=200):
    """待回填成绩的选股: 选股日之后已有新K线 且 fwd尚未全部就绪"""
    q = """SELECT p.pick_date, p.code, p.price
           FROM ai_pick p LEFT JOIN ai_pick_track t
             ON t.pick_date=p.pick_date AND t.code=p.code
           WHERE p.pick_date >= date('now', '-90 day')
             AND (t.fwd1 IS NULL OR t.fwd3 IS NULL OR t.fwd5 IS NULL)
             AND p.pick_date < date('now')
           ORDER BY p.pick_date DESC LIMIT ?"""
    with conn() as c:
        return [dict(r) for r in c.execute(q, (limit,)).fetchall()]


def update_pick_track(pick_date, code, fwd):
    """写入选股跟踪收益; fwd为{fwd1,fwd3,fwd5}, None字段显式未知(标的已退市等)"""
    cols = ["fwd1", "fwd3", "fwd5"]
    vals = tuple(fwd.get(n) for n in cols)
    with conn() as c:
        c.execute(
            """INSERT INTO ai_pick_track(pick_date, code, fwd1, fwd3, fwd5, upd)
               VALUES(?,?,?,?,?,date('now'))
               ON CONFLICT(pick_date, code)
               DO UPDATE SET fwd1=excluded.fwd1, fwd3=excluded.fwd3,
                             fwd5=excluded.fwd5, upd=excluded.upd""",
            (pick_date, code, *vals))


def pick_hist_stats(days=30):
    """近N个选股日的成绩汇总: 次日/3日/5日胜率与平均收益(收益>0计胜);
    by_source按来源拆分(ai=deepseek精选 / model=动能分降级), 供对比展示"""
    with conn() as c:
        base = c.execute(
            "SELECT MAX(pick_date) FROM ai_pick").fetchone()[0]
        if not base:
            return None
        rows = c.execute(
            """SELECT t.fwd1, t.fwd3, t.fwd5 FROM ai_pick_track t
               WHERE t.pick_date > date(?, ?)""",
            (base, f"-{days} day")).fetchall()

        def _agg(rows):
            o = {"n": len(rows)}
            for n in (1, 3, 5):
                vals = [r[f"fwd{n}"] for r in rows if r[f"fwd{n}"] is not None]
                o[f"win{n}"] = (round(sum(v > 0 for v in vals) / len(vals) * 100, 1)
                                if vals else None)
                o[f"avg{n}"] = round(sum(vals) / len(vals), 2) if vals else None
            return o

        out = _agg(rows)
        out["by_source"] = {}
        for src in ("ai", "model"):
            srows = c.execute(
                """SELECT t.fwd1, t.fwd3, t.fwd5
                   FROM ai_pick_track t
                   JOIN ai_pick p ON p.pick_date=t.pick_date AND p.code=t.code
                   WHERE t.pick_date > date(?, ?) AND p.source=?""",
                (base, f"-{days} day", src)).fetchall()
            out["by_source"][src] = _agg(srows)
        return out


def pick_hist_series(days=30):
    """近N个选股日逐日5日胜率走势(按source分组): [{date, ai:{n,win5},
    model:{n,win5}}, ...], 供前端折线卡片"""
    with conn() as c:
        base = c.execute(
            "SELECT MAX(pick_date) FROM ai_pick").fetchone()[0]
        if not base:
            return []
        rows = c.execute(
            """SELECT t.pick_date d, p.source src,
                      SUM(t.fwd5 IS NOT NULL) n,
                      ROUND(AVG(CASE WHEN t.fwd5 IS NULL THEN NULL
                                    WHEN t.fwd5>0 THEN 1.0 ELSE 0.0 END)*100, 1) win5
               FROM ai_pick_track t
               JOIN ai_pick p ON p.pick_date=t.pick_date AND p.code=t.code
               WHERE t.pick_date > date(?, ?)
               GROUP BY d, src ORDER BY d""",
            (base, f"-{days} day")).fetchall()
    by_date = {}
    for r in rows:
        by_date.setdefault(r["d"], {})[r["src"]] = {"n": r["n"], "win5": r["win5"]}
    return [{"date": d, **v} for d, v in sorted(by_date.items())]


# ---------------- 涨停股池与情绪 ----------------

def save_zt_day(day, mood):
    """保存一个交易日的涨停池+情绪快照(同日覆盖)"""
    now = time.strftime("%Y-%m-%d %H:%M")
    d = day["date"]
    with conn() as c:
        c.execute("DELETE FROM zt_pool WHERE date=?", (d,))
        c.executemany(
            """INSERT OR REPLACE INTO zt_pool
               (date, code, name, price, pct, ltsz, hs, lbc, fbt, zbc,
                days, ct, hybk, fund, score, tags)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(d, r["code"], r["name"], r["price"], r["pct"], r["ltsz"],
              r["hs"], r["lbc"], r["fbt"], r["zbc"], r["days"], r["ct"],
              r["hybk"], r["fund"], r["score"], r["tags"]) for r in day["zt"]])
        c.execute(
            """INSERT OR REPLACE INTO zt_mood(date, zt_n, dt_n, zb_n, max_lbc,
               lbc2_n, zb_rate, temp, stage, created)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (d, mood["zt_n"], mood["dt_n"], mood["zb_n"], mood["max_lbc"],
             mood["lbc2_n"], mood["zb_rate"], mood["temp"], mood["stage"], now))


def last_zt_date():
    """最近一份涨停池快照日期"""
    with conn() as c:
        return c.execute("SELECT MAX(date) FROM zt_pool").fetchone()[0]


def zt_pool_rows(date=None):
    """指定日(默认最近一份)涨停池明细, 按动能分降序"""
    with conn() as c:
        d = date or last_zt_date()
        if not d:
            return None, []
        rows = c.execute(
            """SELECT code, name, price, pct, ltsz, hs, lbc, fbt, zbc,
                      days, ct, hybk, fund, score, tags
               FROM zt_pool WHERE date=? ORDER BY score DESC, lbc DESC""",
            (d,)).fetchall()
        return d, [dict(r) for r in rows]


def zt_mood_of(date=None):
    """指定日(默认最近一份)情绪快照"""
    with conn() as c:
        d = date or last_zt_date()
        if not d:
            return None
        r = c.execute("SELECT * FROM zt_mood WHERE date=?", (d,)).fetchone()
        return dict(r) if r else None


def zt_mood_map():
    """全量情绪快照: {date: {temp, zb_rate, ...}}(供训练/回填按确认日取情绪)"""
    with conn() as c:
        return {r["date"]: dict(r) for r in c.execute(
            "SELECT * FROM zt_mood").fetchall()}


def prune_zt(keep_days=90):
    """过期涨停池清理(保留90天供复盘)"""
    with conn() as c:
        c.execute("DELETE FROM zt_pool WHERE date < date('now', ?)",
                  (f"-{keep_days} day",))
        c.execute("DELETE FROM zt_mood WHERE date < date('now', ?)",
                  (f"-{keep_days} day",))


# ---------------- RSS资讯缓存 ----------------

def news_upsert(rows, keep_days=30):
    """写入资讯并按规范化标题+日期跨来源去重，优先保留高质量来源。"""
    if not rows:
        return 0
    update_sql = """UPDATE news_article SET
        guid=?, title=?, summary=?, content=?, link=?, source=?, published_at=?, fetched_at=?,
        tickers=?, industries=?, event_tags=?, sentiment_score=?, sentiment_label=?,
        sentiment_confidence=?, source_tier=?, hour_tier=?, hour_label=?, note=?,
        dedup_key=?, source_rank=? WHERE id=?"""
    insert_sql = """INSERT INTO news_article(
        guid,dedup_key,source_rank,title,summary,content,link,source,published_at,fetched_at,
        tickers,industries,event_tags,sentiment_score,sentiment_label,
        sentiment_confidence,source_tier,hour_tier,hour_label,note)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
    with conn() as c:
        for r in rows:
            title = r.get("title", "")
            source = r.get("source", "")
            published_at = r.get("published_at")
            dedup_key = _news_dedup_key(title, published_at)
            source_rank = _news_source_rank(source)
            values = (r["guid"], title, r.get("summary", ""), r.get("content", ""),
                      r.get("link", ""), source, published_at, r.get("fetched_at"),
                      json.dumps(r.get("tickers", []), ensure_ascii=False),
                      json.dumps(r.get("industries", []), ensure_ascii=False),
                      json.dumps(r.get("event_tags", []), ensure_ascii=False),
                      r.get("sentiment_score"), r.get("sentiment_label"),
                      r.get("sentiment_confidence"), r.get("source_tier", "neutral"),
                      r.get("hour_tier"), r.get("hour_label"), r.get("note"),
                      dedup_key, source_rank)
            existing = c.execute(
                "SELECT id, source_rank FROM news_article WHERE dedup_key=? OR guid=? "
                "ORDER BY source_rank DESC, id LIMIT 1", (dedup_key, r["guid"])).fetchone()
            if existing is None:
                c.execute(insert_sql, (r["guid"], dedup_key, source_rank, *values[1:-2]))
            elif source_rank >= int(existing[1] or 0):
                c.execute(update_sql, (*values, existing[0]))
        c.execute("DELETE FROM news_article WHERE fetched_at < datetime('now', ?)",
                  (f"-{int(keep_days)} day",))
    return len(rows)


def news_list(page=1, page_size=30, keyword="", source="", sentiment="",
              ticker="", event=""):
    """查询资讯流并返回列表、总数和情绪汇总。"""
    page = max(1, int(page)); page_size = max(1, min(100, int(page_size)))
    where = []
    params = []
    if keyword:
        like = f"%{keyword}%"
        where.append("(title LIKE ? OR summary LIKE ? OR content LIKE ? OR source LIKE ?)")
        params.extend([like, like, like, like])
    if source:
        where.append("source=?"); params.append(source)
    if sentiment in ("利好", "利空", "中性"):
        where.append("sentiment_label=?"); params.append(sentiment)
    if ticker:
        where.append("tickers LIKE ?"); params.append(f"%{ticker}%")
    if event:
        where.append("event_tags LIKE ?"); params.append(f"%{event}%")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with conn() as c:
        total = c.execute("SELECT COUNT(*) FROM news_article" + clause, params).fetchone()[0]
        offset = (page - 1) * page_size
        rows = c.execute(
            "SELECT * FROM news_article" + clause +
            " ORDER BY published_at DESC, id DESC LIMIT ? OFFSET ?",
            params + [page_size, offset]).fetchall()
        summary = c.execute(
            "SELECT COUNT(*), SUM(sentiment_label='利好'), SUM(sentiment_label='利空'), "
            "SUM(sentiment_label='中性'), AVG(sentiment_score) FROM news_article" + clause,
            params).fetchone()
    out = []
    for row in rows:
        item = dict(row)
        for key in ("tickers", "industries", "event_tags"):
            try:
                item[key] = json.loads(item[key] or "[]")
            except (TypeError, ValueError):
                item[key] = []
        out.append(item)
    return {"items": out, "total": total, "page": page, "page_size": page_size,
            "summary": {"total": summary[0] or 0, "positive": summary[1] or 0,
                        "negative": summary[2] or 0, "neutral": summary[3] or 0,
                        "score": round(summary[4], 3) if summary[4] is not None else None}}


def news_sources():
    with conn() as c:
        rows = c.execute("SELECT source, COUNT(*) n FROM news_article "
                         "GROUP BY source ORDER BY n DESC, source").fetchall()
    return [{"name": r[0], "count": r[1]} for r in rows]


def news_stats():
    with conn() as c:
        latest, total = c.execute("SELECT MAX(published_at), COUNT(*) FROM news_article").fetchone()
    return {"latest": latest, "total": total or 0}


# ---------------- 财务质量(现金转化率)缓存 ----------------

def fin_all():
    """全量财务质量缓存: {code: row}"""
    with conn() as c:
        return {r["code"]: dict(r)
                for r in c.execute("SELECT * FROM fin_quality")}


def save_fin(f):
    """写入/覆盖一只股票的现金转化率快照"""
    with conn() as c:
        c.execute(
            """INSERT INTO fin_quality(code, eps, ocf_ps, ccr, ccr_avg,
                                       report_date, updated)
               VALUES(?,?,?,?,?,?,date('now'))
               ON CONFLICT(code) DO UPDATE SET
                 eps=excluded.eps, ocf_ps=excluded.ocf_ps, ccr=excluded.ccr,
                 ccr_avg=excluded.ccr_avg, report_date=excluded.report_date,
                 updated=excluded.updated""",
            (f["code"], f.get("eps"), f.get("ocf_ps"), f.get("ccr"),
             f.get("ccr_avg"), f.get("report_date")))


def _agg(c, where, params):
    """聚合: 各周期样本数/胜率/平均收益(收益>0计胜; NULL未成熟不计入胜率分母)"""
    sel = []
    for n in (3, 5, 10, 20, 60):
        sel.append(f"SUM(fwd{n} IS NOT NULL)")
        sel.append(f"ROUND(AVG(CASE WHEN fwd{n} IS NULL THEN NULL"
                   f" WHEN fwd{n}>0 THEN 1.0 ELSE 0.0 END)*100, 1)")
        sel.append(f"ROUND(AVG(fwd{n}), 2)")
    row = c.execute(
        f"SELECT {','.join(sel)} FROM div_signal s JOIN signal_track t"
        f" ON t.signal_id=s.id WHERE {where}", params).fetchone()
    out = {}
    for i, n in enumerate((3, 5, 10, 20, 60)):
        cnt, win, avg = row[i * 3], row[i * 3 + 1], row[i * 3 + 2]
        out[f"n{n}"] = cnt or 0
        out[f"win{n}"] = win
        out[f"avg{n}"] = avg
    return out


def historical_div_backtest(snapshot_id, lag=4, horizons=(1, 3, 5, 10)):
    """回测一个历史底背离快照, 收益从确认日收盘价起算。

    只使用扫描缓存中确认日之后的已收盘K线; 未走满某个周期的样本
    保留在样本总数中, 但不进入该周期的胜率/均收益分母。
    """
    try:
        snapshot_id = int(snapshot_id)
    except (TypeError, ValueError):
        return {"snapshot": None, "lag": 4, "horizons": list(horizons),
                "overall": {}, "by_score": [], "by_tf": [], "sample_count": 0}
    lag = int(lag) if str(lag).isdigit() else 4
    lag = lag if lag in (2, 3, 4) else 4
    horizons = tuple(sorted({int(n) for n in horizons if int(n) > 0}))
    if not horizons:
        horizons = (1, 3, 5, 10)
    with conn() as c:
        meta = c.execute(
            "SELECT id, scan_date, captured_at, data_asof, row_count "
            "FROM div_snapshot WHERE id=?", (snapshot_id,)).fetchone()
        if not meta:
            return {"snapshot": None, "lag": lag, "horizons": list(horizons),
                    "overall": {}, "by_score": [], "by_tf": [], "sample_count": 0}
        if lag == 4:
            rows = c.execute(
                "SELECT row_json FROM div_snapshot_row WHERE snapshot_id=?",
                (snapshot_id,)).fetchall()
        else:
            rows = c.execute(
                "SELECT row_json FROM div_snapshot_lag_row "
                "WHERE snapshot_id=? AND lag=?", (snapshot_id, lag)).fetchall()

        samples = []
        max_horizon = max(horizons)
        for raw in rows:
            try:
                item = json.loads(raw[0])
            except (TypeError, ValueError):
                continue
            code = str(item.get("code") or "")
            tf = str(item.get("tf") or "")
            confirm = str(item.get("confirm") or "")[:10]
            if not code or not tf or not confirm:
                continue
            base = item.get("confirm_close")
            try:
                base = float(base) if base is not None else None
            except (TypeError, ValueError):
                base = None
            bars = c.execute(
                "SELECT label,c FROM kline_scan_cache "
                "WHERE code=? AND tf=? AND label>=? "
                "ORDER BY label LIMIT ?", (code, tf, confirm, max_horizon + 1)
            ).fetchall()
            if base is None:
                for label, close in bars:
                    if str(label)[:10] == confirm:
                        try:
                            base = float(close)
                        except (TypeError, ValueError):
                            base = None
                        break
            if base is None or base == 0:
                continue
            future = []
            for label, close in bars:
                if str(label)[:10] > confirm:
                    try:
                        future.append(float(close))
                    except (TypeError, ValueError):
                        continue
                if len(future) >= max_horizon:
                    break
            returns = {}
            for n in horizons:
                returns[str(n)] = (round((future[n - 1] / base - 1) * 100, 2)
                                   if len(future) >= n else None)
            samples.append({"code": code, "tf": tf,
                            "score": item.get("score"), "returns": returns})

    def aggregate(items):
        out = {"samples": len(items)}
        for n in horizons:
            vals = [x["returns"].get(str(n)) for x in items
                    if x["returns"].get(str(n)) is not None]
            out[f"n{n}"] = len(vals)
            out[f"win{n}"] = (round(sum(v > 0 for v in vals) / len(vals) * 100, 1)
                               if vals else None)
            out[f"avg{n}"] = (round(sum(vals) / len(vals), 2) if vals else None)
        return out

    score_groups = ((0, 2), (3, 4), (5, 9))
    by_score = []
    for lo, hi in score_groups:
        items = [x for x in samples
                 if x["score"] is not None and lo <= float(x["score"]) <= hi]
        by_score.append({"key": f"{lo}-{hi}", "name": f"共振分{lo}-{hi}",
                         **aggregate(items)})
    by_tf = []
    for tf, name in (("day", "日线"), ("week", "周线")):
        items = [x for x in samples if x["tf"] == tf]
        if items:
            by_tf.append({"key": tf, "name": name, **aggregate(items)})
    return {"snapshot": dict(meta), "lag": lag, "horizons": list(horizons),
            "sample_count": len(samples), "overall": aggregate(samples),
            "by_score": by_score, "by_tf": by_tf}


def stats():
    """复盘统计: 总览 + 按周期/共振分/月份分层"""
    with conn() as c:
        total = c.execute(
            "SELECT COUNT(*) FROM div_signal s JOIN signal_track t"
            " ON t.signal_id=s.id").fetchone()[0]
        span = c.execute("SELECT MIN(confirm), MAX(confirm) FROM div_signal").fetchone()
        out = {"total": total, "from": span[0], "to": span[1],
               "overall": _agg(c, "1=1", ())}
        # 分层: 周期(只列有样本的周期; 周线由日线本地聚合扫描)
        out["by_tf"] = []
        for tf, name in (("day", "日线"), ("week", "周线")):
            a = _agg(c, "s.tf=?", (tf,))
            if (a.get("n5") or 0) > 0:
                out["by_tf"].append({"key": tf, "name": name, **a})
        # 分层: 共振分 0-2 / 3-4 / 5-9
        out["by_score"] = []
        for lo, hi in ((0, 2), (3, 4), (5, 9)):
            a = _agg(c, "s.score BETWEEN ? AND ?", (lo, hi))
            out["by_score"].append(
                {"key": f"{lo}-{hi}", "name": f"共振分{lo}-{hi}", **a})
        # 分层: 模型质量分(元标签模型, NULL=未打分单独一档)
        out["by_ml"] = []
        for lo, hi in ((0, 40), (40, 60), (60, 101)):
            a = _agg(c, "s.ml_score >= ? AND s.ml_score < ?", (lo, hi))
            out["by_ml"].append(
                {"key": f"{lo}-{hi}", "name": f"模型分{lo}-{hi}", **a})
        a = _agg(c, "s.ml_score IS NULL", ())
        out["by_ml"].append({"key": "na", "name": "未打分", **a})
        # 分层: 确认月份(近12个月)
        out["by_month"] = []
        rows = c.execute(
            """SELECT substr(confirm,1,7) ym, COUNT(*) n,
                      ROUND(AVG(CASE WHEN t.fwd5 IS NULL THEN NULL
                                    WHEN t.fwd5>0 THEN 1.0 ELSE 0.0 END)*100,1) win5,
                      ROUND(AVG(t.fwd5),2) avg5,
                      ROUND(AVG(t.fwd20),2) avg20
               FROM div_signal s JOIN signal_track t ON t.signal_id=s.id
               GROUP BY ym ORDER BY ym DESC LIMIT 12""").fetchall()
        for r in rows:
            out["by_month"].append({"key": r[0], "n": r[1],
                                    "win5": r[2], "avg5": r[3], "avg20": r[4]})
        return out


# ---------------- 全市场扫描K线缓存 ----------------

def kscan_load(code, tf, n):
    """读最近n根K线(时间升序), 列序与 webui.fetch_kline 一致: [date,o,c,h,l,v]"""
    with conn() as c:
        rows = c.execute(
            """SELECT label,o,c,h,l,v FROM kline_scan_cache
               WHERE code=? AND tf=? ORDER BY label DESC LIMIT ?""",
            (code, tf, int(n))).fetchall()
    return [[r[0], r[1], r[2], r[3], r[4], r[5]] for r in reversed(rows)]


def kscan_last(code, tf):
    """缓存中最新K线日期(无缓存返回None)"""
    with conn() as c:
        r = c.execute(
            "SELECT MAX(label) FROM kline_scan_cache WHERE code=? AND tf=?",
            (code, tf)).fetchone()
    return r[0] if r else None


def kscan_full_ts(code, tf):
    """最近一次全量刷新时间戳(进程重启后仍可用, 避免重启后全量风暴)"""
    with conn() as c:
        r = c.execute(
            "SELECT full_ts FROM kline_scan_meta WHERE code=? AND tf=?",
            (code, tf)).fetchone()
    return float(r[0]) if r and r[0] else 0.0


def kscan_save(code, tf, bars, full=True):
    """合并写入K线; full=False仅更新数据, 不重置全量校正计时器."""
    with conn() as c:
        c.executemany(
            """INSERT OR REPLACE INTO kline_scan_cache(code,tf,label,o,c,h,l,v)
               VALUES(?,?,?,?,?,?,?,?)""",
            [(code, tf, b[0], b[1], b[2], b[3], b[4], b[5]) for b in bars])
        if full:
            c.execute(
                """INSERT INTO kline_scan_meta(code,tf,full_date,full_ts)
                   VALUES(?,?,date('now','localtime'),?)
                   ON CONFLICT(code,tf) DO UPDATE SET
                     full_date=excluded.full_date, full_ts=excluded.full_ts""",
                (code, tf, time.time()))


def kscan_prune(days=1200):
    """修剪过期K线缓存(保留足够日线生成周线MACD历史)"""
    with conn() as c:
        c.execute("DELETE FROM kline_scan_cache WHERE label < date('now', ?)",
                  (f"-{days} day",))
