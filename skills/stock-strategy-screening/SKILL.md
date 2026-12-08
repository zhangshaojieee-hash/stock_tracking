# stock-strategy-screening

双轨（月级周调仓 / 短线日调仓）量化选股与持仓复核技能。CLI 只产出报告与结构化 JSON，
**零自动飞书推送**；是否发送由外部定时 Agent 决定。

## 标准 CLI 命令

在 `macd-monitor/` 目录下执行。

### 周日晚（月级 monthly）

```bash
python3 strategy_runner.py --mode weekly --holdings holdings.xlsx \
  --capital 500000 --bench sh000300 --format markdown
```

### 交易日晚（短线 short）

```bash
python3 strategy_runner.py --mode daily --holdings holdings.xlsx \
  --capital 500000 --bench sh000300 --format markdown
```

### 常用参数

| 参数 | 说明 |
| --- | --- |
| `--mode weekly\|daily` | weekly=月级周调仓；daily=短线日调仓 |
| `--holdings <xlsx\|csv>` | 持仓台账路径（唯一事实源） |
| `--capital` | 总资金，默认 500000 |
| `--bench` | 基准指数，默认 sh000300 |
| `--format markdown\|json` | 报告格式 |
| `--out <path>` | 写文件；缺省写 stdout |
| `--db-path <path>` | 指定 SQLite 库（默认 data.db） |
| `--refresh-zt` | 刷新涨停池（离线模式保留参数） |
| `--no-trend-fallback` | 关闭趋势补位兜底 |
| `--no-deepseek` | 跳过 AI 文字总结 |
| `--offline` | 不发起任何网络请求，只读本地缓存 |
| `--init-holdings <path>` | 生成空白持仓模板后退出 |

## 持仓 Excel / CSV 字段定义与容错

标准列（别名自动识别）：

| 标准列 | 别名 | 必填 | 规则 |
| --- | --- | --- | --- |
| `代码` | 股票代码/证券代码/code/symbol | 必填 | 补 6 位并统一 `sh/sz/bj` 前缀；兼容 `600519`、`000001.SZ`、`SH600519` |
| `名称` | 股票名称/name | 可选 | 留空回填标准化代码 |
| `策略` | 周期/持仓类型/方案/strategy | 推荐 | 月/月级/周/方案一/monthly → `monthly`；短/短线/天/日/方案二/short → `short` |
| `买入日期` | 买入日/建仓日期/entry_date | 推荐 | 兼容 `YYYY-MM-DD`、`YYYY/MM/DD`、`YYYYMMDD`、Excel 序列号 |
| `成本价` | 买入价/成本/entry_price | 推荐 | 去千分位与货币符号 |
| `持仓股数` | 股数/数量/shares/qty | 可选 | 整数股数 |
| `自定义止损` | 止损价/止损/stop_price | 可选 | 填值优先于默认止损线 |
| `状态` | 持仓状态/status | 可选 | `已平仓/已卖出/已清仓/closed/sold` 自动跳过 |
| `备注` | 说明/note | 可选 | 人工备注 |

`.xlsx` 优先读取 `持仓 / 当前持仓 / holdings / positions` 工作表；`已平仓 / 已卖出 / 已清仓 / closed / sold`
状态行自动过滤，不参与筛选。

## 卖出动作枚举

### 月级（weekly）

- `卖出(硬止损)`：收盘 ≤ 自定义止损，或成本 −1.1×ATR（不宽于 −10%），或浮亏 ≥10%。
- `卖出(移动止盈)`：最高浮盈 ≥12% 启动；跌破止盈锚点或峰顶回撤 ≥10%。
- `卖出(结构破位)`：跌破 MA60 且 20 日 RS<0；或周线走弱且失守 MA20。
- `卖出(时间止损)`：持有 ≥45 天、浮盈 <3% 且位于 MA20 下方。
- `建议换仓`：持有 ≥10 天、浮盈 <8% 且动能落后新候选中位数 ≥15 分。
- `减仓/警惕`：连续两日破 MA20，或周线警示。
- `继续持有`：结构健康。

### 短线（daily）

- `卖出(硬止损)`：收盘 ≤ 自定义止损，或浮亏 ≥5%。
- `继续持有`（涨停格局）：当日涨停直接格局，不触发时间止损。
- `卖出(移动止盈)`：最高浮盈 ≥8% 后跌破 MA5 或峰顶回撤 ≥5%。
- `卖出(动能衰竭)`：放量长上影（上影 ≥4% 且量比 ≥1.8x），或放量中阴跌破 MA5。
- `卖出(时间止损)`：持有 ≥3 个交易日仍浮盈 <2%。
- `减仓/警惕`：5 日乖离 ≥12%，或收盘破 MA5。
- `继续持有`：站稳 MA5 上方。

## JSON 输出契约（schema_version = "1.0"）

固定字段：

```
mode, strategy, generated_at, as_of_date, regime, holdings_eval, picks,
target_n, total_candidates, filtered_stats, empty_reason, warnings,
ai_summary, feishu_pushed
```

- `feishu_pushed` 恒为布尔 `false`；模块内不出现飞书推送调用。
- `regime`：`regime / position_cap / monthly_max / short_max / temp / stage / reason / warnings`。
- `picks`：候选列表，含 `code / name / sector / score / max_entry_price / stop_price / suggested_shares`。
- `filtered_stats`：剔除原因计数（st / non_a_share / star_market / eps_non_positive / negative_ocf / already_held / one_word / rotten_board / tail_board …）。

## 定时 Agent 编排建议

1. 外部调度器在周日晚 / 交易日晚调用对应 CLI，读取 stdout JSON 或 `--out` 文件。
2. Agent 解析 `regime`、`holdings_eval`、`picks`、`warnings`；硬止损动作与 Top 截断由引擎保证，AI 摘要仅补充解读。
3. 是否发送到飞书/其他渠道由 Agent 自行决定；CLI 本身不推送。
4. 离线复盘：`--offline --no-deepseek`；实时运行去掉 `--offline`，单只行情超时不中断整体。
