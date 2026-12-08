# 量化选股与持仓系统演进路线图

> 本期（一期）已落地范围：`macd-monitor/` 下的公共量化工具增强、涨停池评分与弱情绪截断、
> 持仓台账（Excel/CSV 唯一事实源）、双轨策略引擎与无推送 CLI。二期及以后仅为规划，不在本期实现代码。

## 一期（已落地）

- 公共工具 `quant_kit.py`：VWAP / anchored VWAP、乖离率、财务排雷与质量加分、板块连续性、追高价上限、行业分散截断。
- 涨停池 `zt.py` / `db.py`：封单成交额比评分、近 3 日板块连续性加分与标签、近 N 日池快照查询。
- Web 既有漏洞修复：确认根切片防前视、周线止损倍数 1.1、AI 选股 Top5 与情绪名额截断、买不到样本剔除。
- `holdings.py`：纯标准库 xlsx/csv 持仓解析与模板生成。
- `strategy_engine.py`：体制门控、月级/短线持仓诊断、候选排序、Markdown 渲染。
- `strategy_runner.py`：离线可跑 CLI，JSON 契约固定 `feishu_pushed: false`，零自动飞书推送。

## 二期：组合级 Walk-Forward 回测（规划，未实现）

复用底座：`db.py` 的 `research_kline` 表（日线为唯一原始来源，周线仅由日线聚合，无未来函数污染）。

计划新建模块：`macd-monitor/portfolio_backtest.py` + `macd-monitor/wf_calibrate.py`。

核心能力：

1. **真实组合账户仿真器**：现金 + 持仓 + 每日净值曲线；支持 `--track monthly`（周调仓）与 `--track short`（日调仓）。
2. **严格 A 股交易约束**：T+1 不可当日卖出；买入遇开盘高开超阈值或一字涨停记为 `missed_fill` 跳过；卖出遇一字跌停顺延至下一可成交日；显式扣减买 0.20% / 卖 0.30%（含印花税与滑点）。
3. **滚动 Walk-Forward 验证**：如 24 个月训练 / 6 个月样本外盲测步进；对 `MONTHLY_ATR_STOP_MULT`、移动止盈启动线、换仓缓冲、短线时间止损做邻域敏感性扫描，淘汰单点过拟合参数。
4. **绩效与分体制归因**：CAGR、相对沪深 300 超额 Alpha、MaxDD、Sharpe、Calmar、月度胜率、盈亏比、年化换手、成本拖累与 `missed_fill_rate`。

## 三期：事件排雷 + 市场宽度 + 竞价过滤（规划，未实现）

复用底座：`db.py` 的 `news_article` 表；`webui.py` 已有 RSS 采集与 `tickers / industries / event_tags / sentiment_score / sentiment_label / source_tier` 标注字段。

计划新建/增强模块：

1. **`macd-monitor/event_risk.py`**：近 7 天（短线 3 天）扫描匹配标的/行业的权威负面公告（立案调查、退市风险、业绩暴雷/预亏、大额减持、问询函、财务造假、停牌核查）。新候选一票否决计入 `filtered_stats["event_risk"]`；现有持仓强制升级 `urgency="HIGH"`；业绩预增/回购/增持等利好仅给受控软加分（+3~+6）。通过可选参数 `event_map=None` 接入 `strategy_engine.py`，保持向后兼容。
2. **体制增强**：从 `kscan_kline` / `research_kline` 聚合全市场站上 MA20 占比（复用 `quant_kit.market_breadth()`）与 `macro.py` 宏观指标，减少单指数失真。
3. **竞价模式**：`strategy_runner.py` 新增 `--mode auction --watchlist <daily.json>`，次日 09:25 集合竞价调用 `quant_kit.auction_tradable()` 输出最终可出手名单。

## 四期：横截面排序模型升级 + 实盘闭环监控（规划，未实现）

1. **特征与模型升级**（基于 `train_rigorous.py` / `model.py`）：全特征改为同日横截面 Rank 分位数（消除牛熊截距漂移），升级 Ridge + LightGBM 排序集成；使用 Purged K-Fold + Embargo 防标签重叠泄露，并做概率校准。
2. **模型漂移监控**（`macd-monitor/drift_monitor.py`）：滚动统计近 20/60 日 Rank IC 与样本外回撤；退化时在报告 `warnings` 自动触发降权/半仓提醒。
3. **Excel 实盘闭环**：解析持仓 Excel 中 `已平仓` Sheet，自动统计实盘胜率与成交滑点偏差。
