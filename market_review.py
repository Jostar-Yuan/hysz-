#!/usr/bin/env python
"""全市场收评 — 指数 + 板块 + 概念 + 活跃市值 + 涨跌比

整合 Z 哥框架: 三阶段模型、顺周期轮动、活跃市值概率、负反馈监控
用法: python market_review.py [--date 20260724]
"""
import tushare as ts, pandas as pd, sqlite3, os, sys, time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
TZ = timezone(timedelta(hours=8))
SKILL_DIR = Path(__file__).resolve().parent.parent.parent  # compass_crawler -> scripts -> skill_root
DB_PATH = SKILL_DIR / "data" / "stock_data.db"
pro = ts.pro_api(os.environ.get("TUSHARE_TOKEN"))

# ── Z 哥框架阈值 ──────────────────────────────────
AMV_BULLISH = 4.0
AMV_BEARISH = -2.3
AMV_WARNING = -1.5

# 关键指数
KEY_INDICES = {
    "000001.SH": "上证指数", "399001.SZ": "深证成指",
    "399006.SZ": "创业板指", "000688.SH": "科创50",
    "899050.BJ": "北证50",  "000016.SH": "上证50",
    "000905.SH": "中证500", "000852.SH": "中证1000",
}

def ts_now():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M")

def get_latest_trade_date():
    """获取最近交易日"""
    today = datetime.now(TZ).strftime('%Y%m%d')
    cal = pro.trade_cal(exchange='SSE', start_date='20260701', end_date=today, is_open='1')
    dates = sorted(cal['cal_date'].tolist())
    # Return the last date that's not in the future
    for d in reversed(dates):
        if d <= today:
            return d
    return dates[-1] if dates else today

def get_index_data(trade_date):
    """获取关键指数行情"""
    frames = []
    for code, name in KEY_INDICES.items():
        try:
            df = pro.index_daily(trade_date=trade_date, ts_code=code,
                                fields='ts_code,pct_chg,close,vol,amount')
            if df is not None and len(df) > 0:
                df['name'] = name
                frames.append(df)
        except:
            pass
    if frames:
        result = pd.concat(frames, ignore_index=True)
        return result
    return None

def get_market_breadth_mock(trade_date):
    """涨跌家数 — 直接用 daily 数据统计"""
    try:
        df = pro.daily(trade_date=trade_date, fields='ts_code,pct_chg')
        if df is None or len(df) == 0:
            return {"up": 0, "down": 0, "flat": 0, "total": 0, "up_pct": 0, "down_pct": 0}
        up = int((df['pct_chg'] > 0).sum())
        down = int((df['pct_chg'] < 0).sum())
        flat = int((df['pct_chg'] == 0).sum())
        total = len(df)
        return {
            "up": up, "down": down, "flat": flat, "total": total,
            "up_pct": round(up/total*100, 1) if total > 0 else 0,
            "down_pct": round(down/total*100, 1) if total > 0 else 0,
        }
    except:
        return {"up": 0, "down": 0, "flat": 0, "total": 0, "up_pct": 0, "down_pct": 0}

def get_sector_performance(trade_date):
    """行业板块表现 — 从个股数据按行业聚合"""
    try:
        stocks = pro.stock_basic(exchange='', list_status='L', fields='ts_code,name,industry')
        daily = pro.daily(trade_date=trade_date, fields='ts_code,pct_chg,amount')
        merged = daily.merge(stocks[['ts_code','name','industry']], on='ts_code', how='inner')
        industry = merged.groupby('industry').agg(
            avg_pct=('pct_chg', 'mean'),
            up_count=('pct_chg', lambda x: (x > 0).sum()),
            total=('ts_code', 'count'),
            total_amount=('amount', 'sum'),
        ).reset_index()
        industry['up_ratio'] = (industry['up_count'] / industry['total'] * 100).round(1)
        industry['avg_pct'] = industry['avg_pct'].round(2)
        industry = industry[industry['total'] >= 3]
        industry = industry.sort_values('avg_pct', ascending=False)
        return industry
    except:
        return None

def get_active_mv_analysis():
    """活跃市值分析"""
    if not DB_PATH.exists():
        return {"error": "DB not found"}
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='active_mv_compass'")
    has_compass = cur.fetchone()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='active_mv_history'")
    has_history = cur.fetchone()

    if not has_compass and not has_history:
        conn.close()
        return {"error": "无活跃市值数据"}

    # Latest from compass
    result = {"latest_mv": None, "prev_close": None, "daily_pct": None, "range": ""}
    if has_compass:
        cur.execute("SELECT * FROM active_mv_compass ORDER BY trade_date DESC LIMIT 1")
        r = cur.fetchone()
        if r:
            result["latest_mv"] = r['latest']
            result["prev_close"] = r['prev_close']
            result["daily_pct"] = r['change_pct']
            result["range"] = r['range_text'] or ""

    # Weekly/monthly from history
    if has_history:
        cur.execute("SELECT close_val, trade_date FROM active_mv_history ORDER BY trade_date DESC LIMIT 30")
        rows = cur.fetchall()
        if rows:
            latest = rows[0]['close_val']
            # Find 5 trading days ago
            week_ago = rows[4]['close_val'] if len(rows) > 4 else None
            if week_ago:
                result["weekly_pct"] = round((latest - week_ago) / week_ago * 100, 2)
            # Find 20 trading days ago
            month_ago = rows[19]['close_val'] if len(rows) > 19 else None
            if month_ago:
                result["monthly_pct"] = round((latest - month_ago) / month_ago * 100, 2)
            # Consecutive trend
            direction = "up" if rows[0]['close_val'] > rows[1]['close_val'] else "down"
            consecutive = 0
            for i in range(1, len(rows)):
                cur_v = rows[i-1]['close_val']
                prev_v = rows[i]['close_val']
                if (direction == "up" and cur_v > prev_v) or (direction == "down" and cur_v < prev_v):
                    consecutive += 1
                else:
                    break
            result["consecutive"] = consecutive
            result["consecutive_dir"] = direction

    conn.close()

    # ── Z 哥判断 ──
    pct = result.get("daily_pct") or 0
    mv = result.get("latest_mv") or 0
    if pct > AMV_BULLISH:
        result["signal"] = "STRONG_BULLISH"
        result["action"] = "开始逐步建仓，一天筛一两只合格的票慢慢加"
    elif pct < AMV_BEARISH:
        result["signal"] = "STRONG_BEARISH"
        result["action"] = "开始减仓，走坏的先出，创新高的留着"
    elif pct < AMV_WARNING:
        result["signal"] = "WARNING"
        result["action"] = "检查持仓，走坏的票准备减仓"
    elif pct > 0:
        result["signal"] = "NEUTRAL_POSITIVE"
        result["action"] = "持有现有仓位，按战法信号操作"
    else:
        result["signal"] = "NEUTRAL"
        result["action"] = "少折腾，观望为主"

    # 水位
    if mv > 200000: result["water"] = "高位区 (>20万) — 市场活跃，警惕过热"
    elif mv > 150000: result["water"] = "中高位 (15-20万) — 正常波动"
    elif mv > 120000: result["water"] = "中位区 (12-15万) — 中性偏弱"
    elif mv > 100000: result["water"] = "低位区 (10-12万) — 浮筹清洗中"
    else: result["water"] = "极低区 (<10万) — 深度清洗"

    return result


def print_report():
    print("=" * 66)
    print("  全 市 场 收 评")
    print(f"  {ts_now()}")
    print("=" * 66)

    trade_date = get_latest_trade_date()
    print(f"\n  交易日: {trade_date}\n")

    # ── 1. 指数 ──
    print("  ┌─ 关键指数 ─────────────────────────────────┐")
    idx = get_index_data(trade_date)
    if idx is not None and len(idx) > 0:
        # Sort by change
        idx = idx.sort_values('pct_chg', ascending=False)
        for _, r in idx.iterrows():
            bar = "█" * min(int(abs(r['pct_chg'])), 10)
            sign = "+" if r['pct_chg'] > 0 else ""
            print(f"  │ {r['name']:8s}  {sign}{r['pct_chg']:>5.1f}%  {bar:<10s}  {r['close']:>10,.0f} │")
    else:
        print(f"  │ 指数数据获取失败                                    │")
    print("  └────────────────────────────────────────────┘")

    # ── 2. 涨跌比 ──
    breadth = get_market_breadth_mock(trade_date)
    print(f"\n  ┌─ 市场宽度 ─────────────────────────────────┐")
    print(f"  │ 上涨: {breadth['up']:>5} 只 ({breadth['up_pct']}%)                       │")
    print(f"  │ 下跌: {breadth['down']:>5} 只 ({breadth['down_pct']}%)                       │")
    print(f"  │ 平盘: {breadth['flat']:>5} 只                               │")
    up_ratio = breadth['up'] / max(breadth['down'], 1)
    if up_ratio > 3:
        width_signal = "普涨 — 情绪极度亢奋"
    elif up_ratio > 1.5:
        width_signal = "偏强 — 赚钱效应不错"
    elif up_ratio > 0.67:
        width_signal = "分化 — 结构性行情"
    elif up_ratio > 0.33:
        width_signal = "偏弱 — 多数票在跌"
    else:
        width_signal = "普跌 — 恐慌情绪"
    print(f"  │ 判断: {width_signal:<38s} │")
    print("  └────────────────────────────────────────────┘")

    # ── 3. 活跃市值 ──
    amv = get_active_mv_analysis()
    print(f"\n  ┌─ 活跃市值 (0AMV) ───────────────────────────┐")
    if amv.get("error"):
        print(f"  │ {amv['error']:<44s} │")
    else:
        mv = amv.get("latest_mv")
        prev = amv.get("prev_close")
        if mv: print(f"  │ 今收: {mv:>12,.1f}                          │")
        if prev: print(f"  │ 昨收: {prev:>12,.1f}                          │")
        if amv.get("daily_pct"): print(f"  │ 日涨跌: {amv['daily_pct']:>+9.2f}%                         │")
        if amv.get("weekly_pct"): print(f"  │ 周涨跌: {amv['weekly_pct']:>+9.2f}%                         │")
        if amv.get("monthly_pct"): print(f"  │ 月涨跌: {amv['monthly_pct']:>+9.2f}%                         │")
        if amv.get("range"): print(f"  │ 区间: {amv['range']:<40s} │")

        sig = amv.get("signal", "")
        sig_labels = {"STRONG_BULLISH": "+++ 强烈看多", "STRONG_BEARISH": "--- 强烈看空",
                      "WARNING": "!! 预警", "NEUTRAL_POSITIVE": "+ 中性偏暖", "NEUTRAL": "= 中性"}
        print(f"  │ 信号: {sig_labels.get(sig, sig):<40s} │")
        print(f"  │ 水位: {amv.get('water', ''):<40s} │")
        if amv.get("consecutive", 0) > 1:
            d = "涨" if amv.get("consecutive_dir") == "up" else "跌"
            print(f"  │ 趋势: 连{d} {amv['consecutive']} 天{'':>36s} │")
        print(f"  │ 操作: {amv.get('action', '')[:42]:<42s} │")
    print("  └────────────────────────────────────────────┘")

    # ── 4. 行业板块 ──
    sectors = get_sector_performance(trade_date)
    if sectors is not None and len(sectors) > 0:
        print(f"\n  ┌─ 行业板块 TOP8/BOTTOM8 ─────────────────────┐")
        top8 = sectors.head(8)
        bot8 = sectors.tail(8)
        for _, r in top8.iterrows():
            bar = '+' if r['avg_pct'] > 0 else ''
            print(f"  │ [↑] {r['industry']:10s} {r['avg_pct']:>+7.2f}%  ↑{r['up_ratio']:>5.1f}%  {r['total']:>4d}只{'':>5s} │")
        print(f"  │ {'':<40s} │")
        for _, r in bot8.iterrows():
            print(f"  │ [↓] {r['industry']:10s} {r['avg_pct']:>+7.2f}%  ↑{r['up_ratio']:>5.1f}%  {r['total']:>4d}只{'':>5s} │")
        print("  └────────────────────────────────────────────┘")

    # ── 5. Z 哥框架总判 ──
    print(f"""
  ┌─ Z 哥框架总判 ─────────────────────────────┐
  │ 三阶段模型: 垃圾时间66% / 舒适区24% / 高波动10%    │
  │ 2026年 = 投机交易年: 做波段、屁胡哲学              │
  │ 一致性铁律: 卖用-2.3%，买必须用+4%                 │
  │ 板块轮动: 纯血→混血→业绩, 让大哥先吃              │
  │ 负反馈监控: 沪深300连续大跌→机构负反馈              │
  │                 北证50+微盘指数→游资负反馈          │
  └────────────────────────────────────────────┘
""")
    print("=" * 66)
    print("  以上分析基于公开数据，不构成投资建议。")
    print("  利润是市场给的，都是概率的事儿。")
    print("=" * 66)


if __name__ == "__main__":
    print_report()
