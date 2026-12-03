# `a100_research`: 本地实盘 / Google Drive → A100 数学模型可行性与诊断套件

支持双数据源输入：既可直接从 **Google Drive** 消费 `meteora-data-collector` 输出的每日冻结 Parquet 数据仓库，也可通过内置 `export-live` 桥接器将本地 `./start.sh` 积累的 `data/raw` 与 `data/live` 观测快照一键无损导出为同规格 Parquet 数据集（`catalog.json` + 6 张 Zstd Parquet 表 + `manifest.json`），在 A100 上完成：

1. **严格校验与因果构建**：SHA256 + Arrow Schema 校验、本地 NVMe 缓存（避免 Drive FUSE 拖慢）、`poolIntervals` 断档隔离、因果滚动成交窗口与严格时间切分（Train / Validation / Frozen Test + Purge）。
2. **A100 GPU 批量参数筛选 + 整数账本精确复核**：在 GPU（`torch.float64` CUDA）上并行筛选数百组策略/状态参数，再对 Incumbent 与 Top-K 候选使用与本地 JS Paper 同口径的 **128-bit 整数 Q64 份额与手续费账本** 在样本外做精确复核，并通过 Validation 门禁后才单次评估 Frozen Test。
3. **事后上界（Oracle）与 O01–O07 算法消融**：自动计算池子理论经济上限，定位是**参数适配可行**、**算法结构瓶颈（O01–O07）**还是**池子本身不具备经济性**。

---

## 一、运行方式

### 方式 0：本地 `./start.sh` 启动前预检与快照导出上云（新增闭环）
```bash
# 1. 启动前只读环境体检（自动隐去 RPC 密钥，检查 Node 22、SDK、IDL 与配置文件）
uv run python -m a100_research.cli preflight-live

# 2. 将本地 ./start.sh 积累的 data/raw 与 data/live 快照增量导出为 A100 Parquet 数据仓
uv run python -m a100_research.cli export-live \
  --output-dir ~/Library/CloudStorage/GoogleDrive-*/My\ Drive/MeteoraResearch/datasets/study-local-live
```

### 方式 A：Google Colab A100（推荐）
直接打开 [`colab_a100_runner.ipynb`](colab_a100_runner.ipynb)，挂载 Google Drive 后按顺序执行即可。结果会自动回写到 Drive 下的 `MeteoraResearch/a100_reports/run-.../`。

### 方式 B：独立 A100 云主机 / 本地 CLI
先用 `rclone` 同步 Drive 数据集（或直接使用 `export-live` 产出的本地目录），然后执行：

```bash
# 1. 扫描可用的 Study
uv run python -m a100_research.cli inspect --drive-root /data/MeteoraResearch

# 2. 运行完整评估（自动启用 CUDA / A100，本地无 GPU 时自动回退 CPU）
uv run python -m a100_research.cli run \
  --study-root /data/MeteoraResearch/datasets/study-local-live \
  --output-dir /data/a100_reports \
  --cache-dir /tmp/dlmm_cache \
  --device auto \
  --max-configs 512 \
  --top-k 16
```

---

## 二、每次运行的输出产物（日志与报告）

每次运行会在 `<output-dir>/run-YYYYMMDD-HHMMSS-<id>/` 下生成完整可追溯产物：

| 文件 | 内容说明 |
|---|---|
| `run.log` | 人类可读的实时运行日志（时间、GPU 型号、数据统计、切分、结论） |
| `events.jsonl` | 结构化 JSON Lines 运行事件流 |
| `data_audit.json` | 选定的 daily revision 哈希、覆盖率、`feeState` 覆盖、解码质量、Train/Val/Test 时间边界 |
| `sweep_results.csv` / `sweep_results.json` | 全部参数筛选结果与 Top-K 样本外精确复核明细 + 静态对照组（Spot / Curve / Bid-Ask / HODL） |
| `ablation_diagnostics.json` | 事后 Oracle 上界、O01–O07 消融指标、30s Swap Markout 与归因拆解 |
| `best_tuning.json` | 若结论为参数可行，导出与本地 JS `strategyTuning()` 兼容的调优参数；否则标记 `NOT_RECOMMENDED` |
| `feasibility_report.md` | 中文综合可行性诊断报告 |

---

## 三、四类可行性结论（`verdictCode`）

- **`PARAM_ADAPTATION_FEASIBLE`**：在严格样本外 Val 与 Frozen Test 上均取得正 Net Alpha，且跑赢默认参数与静态对照组，未增加风险越限。可将 `best_tuning.json` 回填本地 Paper 前向实验验证。
- **`ALGORITHM_BOTTLENECK`**：事后 Oracle 上界为正（池子本身有机会），但调参无法在样本外稳定获利。报告会直接指出瓶颈所在（如 O01 五路径失真、O03/O05 手续费预测偏差、O02 状态高频切换、O04 Active Bin 映射拒绝、O07 逆向选择毒流）。
- **`POOL_ECONOMICS_UNFAVORABLE`**：事后动态 Oracle 上界本身也无明显正超额收益，手续费不足以覆盖无常损失与操作成本，属于标的/行情问题而非调参或算法问题。
- **`INSUFFICIENT_DATA_OR_COVERAGE`**：样本量不足或时间覆盖率过低，需继续采集后再判断。
