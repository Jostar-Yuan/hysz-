# 活跃市值 (0AMV) 数据采集与分析

基于指南针 App 的活跃市值数据采集、历史回填、每日收评系统。

## 快速开始

### 实时采集（需 MuMu 模拟器）
```bash
python daily_review.py --fetch
```

### 全市场收评（纯数据，不需要模拟器）
```bash
python market_review.py
```

### 历史数据回填（需 MuMu + 手动操作）
```bash
python mitm_relay.py
# 然后在 MuMu 上进入 0AMV K线页面
```

## 文件说明

| 文件 | 功能 |
|------|------|
| `WORKFLOW.md` | 完整工作流程文档 |
| `PROGRESS.md` | 开发进度记录 |
| `daily_review.py` | 活跃市值每日收评 + relay 抓取 |
| `market_review.py` | 全市场收评（指数/板块/活跃市值/Z哥框架） |
| `mitm_relay.py` | MITM relay，拦截并修改请求 |
| `fetch_0amv.py` | 原始 relay 抓取脚本 |

## 依赖

- Python 3.10+
- tushare (需 Token)
- cryptography
- ADB (需 MuMu 模拟器运行中)
- openpyxl, pandas, sqlite3

## 活跃市值分析框架

基于 Z 哥（zettaranc/万千）活跃市值概率框架:

| 信号 | 阈值 | 操作 |
|------|------|------|
| 强烈看多 | 日涨 > +4% | 逐步建仓 |
| 强烈看空 | 日跌 < -2.3% | 逐步减仓 |
| 预警 | 日跌 < -1.5% | 检查持仓 |

> 准确率约 70%，七赢三亏。一致性铁律：卖用 -2.3%，买必须用 +4%。
