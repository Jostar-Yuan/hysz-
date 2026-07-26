# 指南针 0AMV 爬虫 — 完整工作流程

**最后更新**: 2026-07-26

---

## 一、目标

从指南针 App 获取活跃市值 (0AMV / Z_SK0AMV) 数据。

---

## 二、可用方案

### 方案A: 实时数据 — Relay 抓取（需要 MuMu）

采集当前交易日的活跃市值，存入 `active_mv_compass` 表。

**架构**:
```
MuMu模拟器(App)
  → [iptables REDIRECT] → Android:18081
  → [adb reverse] → Windows:18081
  → [Python relay] → 真实服务器:8081
```

**操作步骤**:
```bash
# 1. 连接ADB
adb connect 127.0.0.1:16384 && adb root

# 2. 杀App
adb shell am force-stop com.ez08.compass

# 3. 启动 relay (监听 18081 → 服务器:8081)
python -c "..."  # 或 python daily_review.py --fetch

# 4. adb reverse
adb reverse tcp:18081 tcp:18081

# 5. iptables
adb shell iptables -t nat -F OUTPUT
adb shell iptables -t nat -A OUTPUT -p tcp --dport 8081 -j REDIRECT --to-ports 18081

# 6. 启动App
adb shell monkey -p com.ez08.compass 1

# 7. 等待60秒，relay自动捕获

# 8. 清理
adb shell iptables -t nat -F OUTPUT
adb reverse --remove tcp:18081
```

**关键脚本**: `daily_review.py --fetch`

---

### 方案B: 历史数据 — 用户操作触发K线（需要 MuMu）

采集多年历史日线，存入 `active_mv_history` 表。

**方法**: 启动 relay 后，用户在 MuMu 上进入 0AMV 的 K 线/日线页面，服务器推送历史 OHLCV 数据。

**脚本**: `mitm_relay.py` — 启动 relay 等待用户操作

**数据量**: 约 1000 条日线，覆盖 2022-03-28 ~ 2026-07-24（4.3年）

---

### 方案C: 收评分析 — 纯 Tushare + DB（不需要 MuMu）

读取已入库的活跃市值历史 + Tushare 实时行情，输出全市场分析报告。

**脚本**: `market_review.py`

```bash
python market_review.py
```

输出: 指数表现 + 市场宽度 + 活跃市值分析 + 行业板块轮动 + Z哥框架判断

---

## 三、网络协议参考

### 3.1 传输层
- 协议: TCP, 端口: 8081
- 帧格式: `0xFE` + 4字节大端长度 + 二进制载荷
- 服务器IP: DNS轮询，已知 ~9 个IP

### 3.2 关键API
- `ez08.auth.connect8` — 认证（RSA密钥交换 + RC4会话加密）
- `ez08.zntr.hq.stockdetail2.q2` — 批量实时行情
- `ez08.zntr.hq.kline.p` — 历史K线（服务器推送，非客户端请求）

### 3.3 数据解析
- stockdetail2.p: field 3 = 昨收, field 4 = 今收 (值÷10)
- kline.p: 嵌套list, 每条: 08(date) 10(open) 18(close) 20(high) 28(low)

---

## 四、数据库

路径: `data/stock_data.db`

### active_mv_compass — 实时活跃市值
| 字段 | 说明 |
|------|------|
| trade_date | 交易日 YYYYMMDD |
| prev_close | 昨收 |
| latest | 今收/最新价 |
| change_pct | 涨跌幅% |

### active_mv_history — 历史日线
| 字段 | 说明 |
|------|------|
| trade_date | 交易日 |
| open_val | 开盘 |
| close_val | 收盘 |
| high | 最高 |
| low | 最低 |

---

## 五、脚本索引

```
scripts/compass_crawler/
├── daily_review.py     # 日度收评 (--fetch 可主动抓取)
├── market_review.py    # 全市场收评 (指数+板块+活跃市值)
├── mitm_relay.py       # MITM relay (拦截+修改请求)
├── fetch_0amv.py       # 原始 relay 抓取脚本
├── compass_client.py   # 独立客户端 (auth未完成)
└── captures/archive/   # 历史抓包归档
```

---

## 六、收评框架

基于 Z 哥体系 (`knowledge/market-macro.md`):

| 指标 | 阈值 | 操作 |
|------|------|------|
| 活跃市值日涨 > +4% | STRONG_BULLISH | 逐步建仓 |
| 活跃市值日跌 < -2.3% | STRONG_BEARISH | 逐步减仓 |
| 活跃市值日跌 < -1.5% | WARNING | 检查持仓 |
| 三阶段模型 | 垃圾66%/舒适24%/高波动10% | 对应当前阶段 |
| 2026年 | 投机交易年 | 做波段、屁胡哲学 |
