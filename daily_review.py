#!/usr/bin/env python
"""每日收评 — 活跃市值采集 + 分析

流程:
  1. Relay 抓取最新活跃市值 → 入库
  2. 从 DB 读取历史数据
  3. 基于 Z 哥活跃市值框架输出分析和操作建议

框架依据 (knowledge/market-macro.md):
  - +4% 以上: 市场从空转多 → 开始逐步建仓
  - -2.3% 以下: 市场从多转空 → 开始减仓
  - 准确率约 70%
  - 一致性铁律: 卖用 -2.3%，买必须用 +4%

用法:
  python daily_review.py             # 只分析 (用已有数据)
  python daily_review.py --fetch     # 先抓取再分析
"""
import sqlite3
import os
import sys
import time
import re
import json
import socket
import struct
import threading
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path

TZ = timezone(timedelta(hours=8))
SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent.parent
DB_PATH = SKILL_DIR / "data" / "stock_data.db"
CAPTURE_DIR = SCRIPT_DIR / "captures" / "raw_capture"
ADB = r"C:\Users\YCH1224\AppData\Local\Android\Sdk\platform-tools\adb.exe"

# ── Z 哥框架阈值 ──────────────────────────────────────────
THRESHOLD_BULLISH = 4.0
THRESHOLD_BEARISH = -2.3
THRESHOLD_WARNING = -1.5

signal_icons = {
    "STRONG_BULLISH": "[+++] 强烈看多",
    "STRONG_BEARISH": "[---] 强烈看空",
    "WARNING": "[!!] 预警",
    "NEUTRAL_POSITIVE": "[+] 中性偏暖",
    "NEUTRAL": "[=] 中性",
}

def ts():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M")


# ══════════════════════════════════════════════════════════════
#  Step 1: 抓取最新活跃市值 (relay 方案)
# ══════════════════════════════════════════════════════════════

def fetch_latest_0amv():
    """通过 relay 抓取最新活跃市值并入库"""
    print(f"[{ts()}] Step 1/3: 抓取活跃市值...")

    # 杀 App
    subprocess.run([ADB, "shell", "am force-stop com.ez08.compass"],
                   capture_output=True)
    time.sleep(2)

    # 获取服务器 IP
    server_ip = "106.13.249.163"
    try:
        r = subprocess.run(
            [ADB, "shell", "ss -tnp 2>/dev/null | grep 8081 | grep compass | grep -oE '[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+' | tail -1"],
            capture_output=True, text=True, timeout=5, shell=True
        )
        if r.stdout.strip():
            server_ip = r.stdout.strip()
    except:
        pass
    print(f"  目标服务器: {server_ip}:8081")

    # 启动 relay
    captured = []

    def run_relay():
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(('0.0.0.0', 18081))
        srv.listen(1)
        srv.settimeout(90)
        try:
            client, _ = srv.accept()
            remote = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            remote.settimeout(15)
            remote.connect((server_ip, 8081))

            def pipe(src, dst, tag):
                try:
                    while True:
                        data = src.recv(65536)
                        if not data: break
                        captured.append((tag, data))
                        dst.sendall(data)
                except: pass

            t1 = threading.Thread(target=pipe, args=(client, remote, 'SEND'), daemon=True)
            t2 = threading.Thread(target=pipe, args=(remote, client, 'RECV'), daemon=True)
            t1.start(); t2.start()
            t1.join(timeout=90); t2.join(timeout=90)
            client.close(); remote.close()
        except socket.timeout: pass
        finally: srv.close()

    relay_t = threading.Thread(target=run_relay, daemon=True)
    relay_t.start()
    time.sleep(1)

    # adb reverse + iptables
    subprocess.run([ADB, "reverse", "tcp:18081", "tcp:18081"], capture_output=True)
    subprocess.run([ADB, "shell", "iptables -t nat -F OUTPUT"], capture_output=True)
    subprocess.run([ADB, "shell", "iptables -t nat -A OUTPUT -p tcp --dport 8081 -j REDIRECT --to-ports 18081"], capture_output=True)

    # 启动 App
    subprocess.run([ADB, "shell", "monkey -p com.ez08.compass 1"], capture_output=True)
    print(f"  等待数据 (60s)...")
    time.sleep(60)

    # 清理
    subprocess.run([ADB, "shell", "iptables -t nat -F OUTPUT"], capture_output=True)
    subprocess.run([ADB, "reverse", "--remove", "tcp:18081"], capture_output=True)

    total = sum(len(d) for _, d in captured)
    if total == 0:
        print(f"  [FAIL] 未捕获到数据")
        return False
    print(f"  捕获 {len(captured)} 块, {total/1024:.0f} KB")

    # 解析并入库
    all_data = b''.join(d for _, d in captured)
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    with open(CAPTURE_DIR / f"daily_{datetime.now(TZ).strftime('%Y%m%d_%H%M')}.bin", 'wb') as f:
        f.write(all_data)

    return _parse_and_save(all_data)


def _parse_and_save(all_data):
    """从 raw bytes 解析 0AMV 并存入数据库"""
    pos = 0
    result = {}
    while pos < len(all_data) - 5:
        if all_data[pos:pos+1] == b'\xfe':
            flen = struct.unpack('>I', all_data[pos+1:pos+5])[0]
            if 500 < flen < 50000 and pos + 5 + flen <= len(all_data):
                payload = all_data[pos+5:pos+5+flen]
                if b'stockdetail2.p' not in payload or b'Z_SK0AMV' not in payload:
                    pos += 5 + flen; continue

                off = 0
                while off < len(payload) - 1:
                    tag = payload[off]
                    wire = tag & 7
                    fn = tag >> 3
                    if wire == 0:
                        val = 0; shift = 0; consumed = 0
                        for j in range(off+1, min(off+8, len(payload))):
                            b = payload[j]; val |= (b & 0x7f) << shift; shift += 7; consumed += 1
                            if b < 0x80: break
                        if fn == 3 and 500000 < val < 500000000 and 'prev_close' not in result:
                            result['prev_close'] = val / 10.0
                        if fn == 4 and 500000 < val < 500000000 and 'latest' not in result:
                            result['latest'] = val / 10.0
                        if fn == 5 and 500000 < val < 500000000 and 'open' not in result:
                            result['open'] = val / 10.0
                        if fn == 6 and 500000 < val < 500000000 and 'high' not in result:
                            result['high'] = val / 10.0
                        off += consumed
                    off += 1

                range_m = re.search(rb'(\d+~\d+,\d+~\d+)', payload)
                if range_m: result['range'] = range_m.group(1).decode()

                if result.get('latest') and result.get('prev_close'):
                    result['change'] = round(result['latest'] - result['prev_close'], 1)
                    result['change_pct'] = round(result['change'] / result['prev_close'] * 100, 2)
                break
        pos += 1

    if not result.get('latest'):
        print("  [FAIL] 未解析到活跃市值")
        return False

    print(f"  活跃市值: 昨收={result['prev_close']:,}, 今收={result['latest']:,}, 涨跌={result['change_pct']:+.2f}%")

    # 入库
    conn = sqlite3.connect(str(DB_PATH))
    cur = conn.cursor()
    cur.execute('''CREATE TABLE IF NOT EXISTS active_mv_compass (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trade_date TEXT NOT NULL UNIQUE,
        prev_close REAL, latest REAL, open_val REAL, high REAL, low REAL,
        change_val REAL, change_pct REAL, range_text TEXT,
        raw_values TEXT, created_at TEXT, updated_at TEXT)''')
    today = datetime.now(TZ).strftime('%Y%m%d')
    cur.execute('''INSERT INTO active_mv_compass
        (trade_date, prev_close, latest, open_val, high, low,
         change_val, change_pct, range_text, raw_values, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'))
        ON CONFLICT(trade_date) DO UPDATE SET
        prev_close=excluded.prev_close, latest=excluded.latest,
        open_val=excluded.open_val, high=excluded.high, low=excluded.low,
        change_val=excluded.change_val, change_pct=excluded.change_pct,
        range_text=excluded.range_text, raw_values=excluded.raw_values,
        updated_at=datetime('now','localtime')''',
        (today, result.get('prev_close'), result.get('latest'),
         result.get('open'), result.get('high'), result.get('low'),
         result.get('change'), result.get('change_pct'),
         result.get('range', ''), json.dumps(result, ensure_ascii=False)))
    conn.commit()
    conn.close()
    print(f"  已入库: active_mv_compass ({today})")
    return True


# ══════════════════════════════════════════════════════════════
#  Step 2 & 3: 读取历史 + Z 哥框架分析
# ══════════════════════════════════════════════════════════════

def get_active_mv_data():
    if not DB_PATH.exists():
        return None
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='active_mv_compass'")
    if not cur.fetchone():
        conn.close()
        return None
    # Merge live data + historical kline
    cur.execute("SELECT trade_date, latest, prev_close, change_val, change_pct, range_text FROM active_mv_compass ORDER BY trade_date DESC LIMIT 5")
    all_rows = {}
    for r in cur.fetchall():
        d = dict(r)
        all_rows[d['trade_date']] = d

    cur.execute("SELECT trade_date, close_val FROM active_mv_history ORDER BY trade_date DESC LIMIT 200")
    for r in cur.fetchall():
        dt, cv = r
        if dt not in all_rows:
            all_rows[dt] = {'trade_date': dt, 'latest': cv, 'prev_close': None, 'change_pct': None, 'change_val': None, 'range_text': None}

    rows = sorted(all_rows.values(), key=lambda x: x['trade_date'], reverse=True)[:60]

    # Fill missing prev_close and change_pct from sequential data
    for i in range(len(rows)-1):
        prev = rows[i+1]
        if rows[i].get('change_pct') is None:
            rows[i]['change_pct'] = round((rows[i]['latest'] - prev['latest']) / prev['latest'] * 100, 2)
        if rows[i].get('prev_close') is None:
            rows[i]['prev_close'] = prev['latest']

    conn.close()
    return rows


def analyze(rows):
    if not rows or len(rows) < 1:
        return {"error": "数据不足"}

    latest = rows[0]
    prev_day = rows[1] if len(rows) > 1 else None

    # 找 7 天前数据
    week_ago = None
    target_wk = str(int(latest['trade_date']) - 7)
    for r in rows:
        if r['trade_date'] <= target_wk:
            week_ago = r
            break

    result = {
        "date": latest['trade_date'],
        "latest": latest['latest'],
        "prev_close": latest['prev_close'],
        "daily_change_pct": latest['change_pct'],
        "daily_change_val": latest.get('change_val'),
        "range": latest.get('range_text', ''),
    }

    # ── 日内信号 ──
    pct = latest['change_pct'] or 0
    if pct > THRESHOLD_BULLISH:
        result["daily_signal"] = "STRONG_BULLISH"
        result["daily_verdict"] = f"活跃市值日涨幅 {pct:.2f}%，突破 +4% 阈值 --> 市场从空转多信号"
        result["action"] = "开始逐步建仓，不要一天全进，一天筛一两只合格的票慢慢加"
    elif pct < THRESHOLD_BEARISH:
        result["daily_signal"] = "STRONG_BEARISH"
        result["daily_verdict"] = f"活跃市值日跌幅 {pct:.2f}%，跌破 -2.3% 阈值 --> 市场从多转空信号"
        result["action"] = "开始减仓，不要一天全砍，一只一只检查，走坏的先出，创新高的留着"
    elif pct < THRESHOLD_WARNING:
        result["daily_signal"] = "WARNING"
        result["daily_verdict"] = f"活跃市值日跌幅 {pct:.2f}%，超过 -1.5% 预警线 --> 需要密切关注"
        result["action"] = "检查持仓，走坏的票准备减仓"
    elif pct > 0:
        result["daily_signal"] = "NEUTRAL_POSITIVE"
        result["daily_verdict"] = f"活跃市值微涨 {pct:.2f}%，市场中性偏暖"
        result["action"] = "持有现有仓位，按战法信号操作"
    elif pct > THRESHOLD_WARNING:
        result["daily_signal"] = "NEUTRAL"
        result["daily_verdict"] = f"活跃市值微跌 {pct:.2f}%，市场中性偏弱"
        result["action"] = "少折腾，按战法信号操作"
    else:
        result["daily_signal"] = "NEUTRAL"
        result["daily_verdict"] = f"活跃市值变化 {pct:.2f}%"
        result["action"] = "观望为主"

    # ── 连续趋势 ──
    if prev_day and prev_day['latest']:
        direction = "up" if pct > 0 else "down"
        consecutive = 1
        for i in range(1, len(rows)):
            prev_pct = rows[i].get('change_pct') or 0
            if (direction == "up" and prev_pct > 0) or (direction == "down" and prev_pct < 0):
                consecutive += 1
            else:
                break
        result["consecutive_days"] = consecutive
        result["consecutive_direction"] = direction
        if direction == "down" and consecutive >= 3:
            result["trend_warning"] = f"连续 {consecutive} 天净流出，谨慎！"
        elif direction == "up" and consecutive >= 3:
            result["trend_warning"] = f"连续 {consecutive} 天净流入，情绪回暖"

    # ── 周度变化 ──
    if week_ago and week_ago['latest']:
        wc = (latest['latest'] - week_ago['latest']) / week_ago['latest'] * 100
        result["weekly_change_pct"] = round(wc, 2)
        if wc > 5:
            result["weekly_signal"] = "资金快速涌入"
        elif wc < -5:
            result["weekly_signal"] = "资金加速流出"
        else:
            result["weekly_signal"] = "资金平稳"

    # ── 水位 ──
    mv = latest['latest']
    if mv:
        if mv > 200000:
            result["water_level"] = "高位区 (>20万) -- 市场活跃，警惕过热"
        elif mv > 150000:
            result["water_level"] = "中高位 (15-20万) -- 正常波动区间"
        elif mv > 120000:
            result["water_level"] = "中位区 (12-15万) -- 中性偏弱"
        elif mv > 100000:
            result["water_level"] = "低位区 (10-12万) -- 市场冷清，浮筹清洗中"
        else:
            result["water_level"] = "极低区 (<10万) -- 深度清洗，关注反转信号"

    return result


# ══════════════════════════════════════════════════════════════
#  输出报告
# ══════════════════════════════════════════════════════════════

def print_report(result):
    print()
    print("=" * 60)
    print("  每日收评 -- 活跃市值分析")
    print(f"  {ts()}")
    print("=" * 60)
    print()

    if "error" in result:
        print(f"  [错误] {result['error']}")
        return

    print(f"  日期:       {result['date']}")
    mv_latest = result.get('latest')
    mv_prev = result.get('prev_close')
    if mv_prev:
        print(f"  昨收:       {mv_prev:,.1f}")
    if mv_latest:
        print(f"  今收:       {mv_latest:,.1f}")
    print(f"  日涨跌:     {result['daily_change_pct']:+.2f}%")
    if result.get('weekly_change_pct'):
        print(f"  周涨跌:     {result['weekly_change_pct']:+.2f}%  ({result.get('weekly_signal', '')})")
    if result.get('range'):
        print(f"  区间:       {result['range']}")
    print()

    signal = result.get("daily_signal", "")
    icon = signal_icons.get(signal, "[=] 中性")
    print(f"  {icon}")
    print(f"  {result.get('daily_verdict', '')}")
    print()

    print(f"  [操作建议]")
    action = result.get("action", "")
    for chunk in action.replace("，", "\n    ").split("\n"):
        print(f"    - {chunk.strip()}")
    print()

    print(f"  市值水位:   {result.get('water_level', '')}")
    print()

    if result.get("consecutive_days", 1) > 1:
        d = "涨" if result.get("consecutive_direction") == "up" else "跌"
        print(f"  连续趋势:   连{d} {result['consecutive_days']} 天")
        if result.get("trend_warning"):
            print(f"              {result['trend_warning']}")
        print()

    print(f"  [一致性铁律]")
    print(f"  卖的时候用了 -2.3%，买的时候必须用 +4%")
    print(f"  不能下跌按信号跑，上涨凭感觉不敢买")
    print()

    print(f"  [Z 哥框架]")
    print(f"  - 活跃市值不是选股工具，是大盘概率指标")
    print(f"  - 准确率约 70%，有输有赢，最后七赢三亏")
    print(f"  - 极端行情无法预判，唯一能做的是跟踪信号")
    print(f"  - 利润是市场给的，都是概率的事儿")
    print()
    print("=" * 60)
    print()


def main():
    if "--fetch" in sys.argv:
        print(f"[{ts()}] Step 1/3: 抓取最新活跃市值...")
        ok = fetch_latest_0amv()
        if not ok:
            print("抓取失败，尝试用已有数据分析...")

    print(f"[{ts()}] Step 2/3: 读取历史数据...")
    rows = get_active_mv_data()
    if not rows:
        print("[ERROR] 无数据。请先运行 relay 抓取或确认数据库连接")
        sys.exit(1)
    print(f"  获取 {len(rows)} 条历史记录")

    print(f"[{ts()}] Step 3/3: Z 哥框架分析...")
    result = analyze(rows)
    print_report(result)
    return result


if __name__ == "__main__":
    main()
