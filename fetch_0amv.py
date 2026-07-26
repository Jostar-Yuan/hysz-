#!/usr/bin/env python
"""Automated 0AMV fetcher using MuMu emulator + relay proxy.

Workflow:
1. Read current server IP from the running app on MuMu
2. Start TCP relay targeting that IP
3. Redirect app traffic through relay (iptables + adb reverse)
4. Restart app to capture fresh auth + 0AMV data
5. Parse stockdetail2.p response for 0AMV value
6. Save to database
7. Clean up iptables and relay

Usage: python fetch_0amv.py [--loop N] [--once]
"""
import asyncio
import os
import sys
import re
import struct
import subprocess
import time
import sqlite3
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

TZ = timezone(timedelta(hours=8))
SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent.parent  # zettaranc-skill root
DATA_DIR = SKILL_DIR / "data"
CAPTURE_DIR = SCRIPT_DIR / "captures" / "raw_capture"
ADB = r"C:\Users\YCH1224\AppData\Local\Android\Sdk\platform-tools\adb.exe"
DEVICE = "127.0.0.1:16384"
DB_PATH = DATA_DIR / "stock_data.db"

os.makedirs(CAPTURE_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

FRAME_MARKER = b'\xfe'
POLL_SECONDS = 5
MAX_WAIT = 120  # max seconds to wait for 0AMV data


def ts():
    return datetime.now(TZ).strftime("%H:%M:%S")


def adb(cmd: str) -> str:
    """Run ADB command and return output."""
    result = subprocess.run(
        [ADB, "-s", DEVICE] + cmd.split(),
        capture_output=True, text=True, timeout=15
    )
    return result.stdout.strip()


def get_server_ip() -> str:
    """Get the current 8081 server IP from the running app."""
    out = adb("shell ss -tnp 2>/dev/null | grep ':8081' | grep -oE '[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+' | head -1")
    if out and re.match(r'\d+\.\d+\.\d+\.\d+', out):
        return out
    return ""


def ensure_adb_connected():
    """Ensure ADB is connected to MuMu."""
    for _ in range(3):
        result = subprocess.run([ADB, "connect", DEVICE], capture_output=True, text=True, timeout=5)
        if "connected" in result.stdout.lower() or "already connected" in result.stdout.lower():
            time.sleep(1)
            out = adb("shell echo OK")
            if "OK" in out:
                return True
        time.sleep(2)
    return False


def setup_iptables():
    """Set up iptables redirect on device."""
    adb("shell iptables -t nat -F OUTPUT")
    adb("shell iptables -t nat -A OUTPUT -p tcp --dport 8081 -j REDIRECT --to-ports 18081")
    # Verify
    out = adb("shell iptables -t nat -L OUTPUT -n -v 2>/dev/null")
    return "REDIRECT" in out


def setup_adb_reverse():
    """Set up adb reverse port forwarding."""
    out = subprocess.run([ADB, "-s", DEVICE, "reverse", "tcp:18081", "tcp:18081"],
                         capture_output=True, text=True, timeout=5)
    return "18081" in out.stdout


def clear_iptables():
    """Remove iptables redirect."""
    adb("shell iptables -t nat -F OUTPUT")


def clear_adb_reverse():
    """Remove adb reverse."""
    subprocess.run([ADB, "-s", DEVICE, "reverse", "--remove", "tcp:18081"],
                   capture_output=True, timeout=5)


def kill_app():
    """Kill the compass app."""
    adb("shell am force-stop com.ez08.compass")


def start_app():
    """Start the compass app."""
    # Try known package names
    for pkg in ["com.ez08.compass", "com.compass.stock"]:
        out = adb(f"shell monkey -p {pkg} -c android.intent.category.LAUNCHER 1 2>/dev/null")
        if "Error" not in out:
            return True
    return False


class RelayServer:
    """Async TCP relay that captures traffic."""

    def __init__(self, listen_port: int, target_host: str, target_port: int):
        self.listen_port = listen_port
        self.target_host = target_host
        self.target_port = target_port
        self.server = None
        self.captured_bytes = bytearray()
        self.session_id = datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
        self.oamv_data = None

    async def handle(self, client_reader, client_writer):
        addr = client_writer.get_extra_info('peername')
        print(f"[{ts()}] Relay: connection from {addr}")

        try:
            remote_reader, remote_writer = await asyncio.wait_for(
                asyncio.open_connection(self.target_host, self.target_port),
                timeout=10.0
            )
            print(f"[{ts()}] Relay: connected to {self.target_host}:{self.target_port}")

            async def pipe(reader, writer, direction):
                total = 0
                try:
                    while True:
                        data = await reader.read(65536)
                        if not data:
                            break
                        total += len(data)
                        self.captured_bytes.extend(data)
                        writer.write(data)
                        await writer.drain()
                except:
                    pass
                return total

            task1 = asyncio.create_task(pipe(client_reader, remote_writer, "C->S"))
            task2 = asyncio.create_task(pipe(remote_reader, client_writer, "S->C"))

            done, pending = await asyncio.wait([task1, task2], return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()

            print(f"[{ts()}] Relay: connection closed, captured {len(self.captured_bytes)} bytes")

        except Exception as e:
            print(f"[{ts()}] Relay error: {e}")

    async def start(self):
        self.server = await asyncio.start_server(self.handle, '0.0.0.0', self.listen_port)
        print(f"[{ts()}] Relay listening on :{self.listen_port} -> {self.target_host}:{self.target_port}")

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    def _decode_varint(self, data: bytes, offset: int):
        """Decode one protobuf varint, return (value, bytes_consumed)."""
        val = 0
        shift = 0
        consumed = 0
        for i in range(min(8, len(data) - offset)):
            b = data[offset + i]
            val |= (b & 0x7F) << shift
            shift += 7
            consumed += 1
            if not (b & 0x80):
                return val, consumed
        return 0, 0

    def extract_oamv_value(self) -> dict:
        """Parse captured bytes for Z_SK0AMV stockdetail response.

        Protobuf field mapping (values are ×10 encoded in varint):
        - Field 5 (0x28): latest (今收/最新价)
        - Field 13 (0x68): prev_close (昨收)
        """
        data = bytes(self.captured_bytes)
        result = {
            "prev_close": None,   # 昨收
            "latest": None,       # 今收/最新价
            "open": None,         # 今开
            "high": None,         # 最高
            "low": None,          # 最低
            "change": None,
            "change_pct": None,
            "range": "",
            "timestamp": datetime.now(TZ).isoformat()
        }

        idx = 0
        while idx < len(data):
            if data[idx] == FRAME_MARKER[0] and idx + 5 <= len(data):
                frame_len = struct.unpack('>I', data[idx+1:idx+5])[0]
                if 100 < frame_len < 100000 and idx + 5 + frame_len <= len(data):
                    payload = data[idx+5:idx+5+frame_len]

                    if b'Z_SK0AMV' in payload and (b'stockdetail.p' in payload[:100] or b'stockdetail2.p' in payload[:100]):
                        # Find the range string
                        range_m = re.search(rb'(\d+~\d+,\d+~\d+)', payload)
                        if range_m:
                            result["range"] = range_m.group(1).decode()

                        # Find the "detail" section which contains the OHLCV data
                        detail_pos = payload.find(b'detail')
                        if detail_pos > 0:
                            # Skip past the "detail" string and its length prefix
                            # The data we want is in a protobuf group after "detail"
                            detail_data = payload[detail_pos:]

                            # Find the second occurrence of field patterns (first is metadata, second is OHLCV)
                            # Fields: 0x10=field2, 0x18=field3, 0x20=field4, 0x28=field5, 0x30=field6
                            # Look for the sequence: 10 XX XX XX (field 2 varint > 1,000,000 = OHLCV ×10)
                            off = 0
                            field_values = {}
                            while off < len(detail_data) - 1:
                                tag = detail_data[off]
                                field_num = tag >> 3
                                wire_type = tag & 7

                                if wire_type == 0 and field_num in (5, 13):
                                    val, consumed = self._decode_varint(detail_data, off + 1)
                                    if consumed > 0 and 1_000_000 < val < 500_000_000:
                                        field_values[field_num] = val
                                    off += 1 + consumed
                                else:
                                    off += 1

                            # Convert ×10 encoded values to display values
                            if 13 in field_values:
                                result["prev_close"] = round(field_values[13] / 10, 1)
                            if 5 in field_values:
                                result["latest"] = round(field_values[5] / 10, 1)

                            # Calculate change
                            if result["latest"] and result["prev_close"]:
                                result["change"] = round(result["latest"] - result["prev_close"], 1)
                                result["change_pct"] = round(result["change"] / result["prev_close"] * 100, 2)

                        # Save raw response
                        bin_path = CAPTURE_DIR / f"oamv_{self.session_id}.bin"
                        with open(bin_path, 'wb') as f:
                            f.write(bytes([FRAME_MARKER[0]]))
                            f.write(struct.pack('>I', frame_len))
                            f.write(payload)

                    idx += 5 + frame_len
                    continue
            idx += 1

        return result


async def fetch_once():
    """Run one complete fetch cycle."""
    print(f"[{ts()}] === 0AMV Fetch Start ===")

    # 1. Ensure ADB connected
    if not ensure_adb_connected():
        print(f"[{ts()}] ERROR: Cannot connect to MuMu via ADB")
        return None

    # 2. Get current server IP
    server_ip = get_server_ip()
    if not server_ip:
        # Try common IPs
        for ip in ["114.111.24.96", "106.13.245.100", "118.89.214.113"]:
            try:
                r, w = await asyncio.wait_for(asyncio.open_connection(ip, 8081), timeout=3.0)
                w.close()
                server_ip = ip
                break
            except:
                continue

    if not server_ip:
        print(f"[{ts()}] ERROR: Cannot determine server IP")
        return None

    print(f"[{ts()}] Server IP: {server_ip}:8081")

    # 3. Start relay
    relay = RelayServer(18081, server_ip, 8081)
    await relay.start()

    # 4. Set up adb reverse
    if not setup_adb_reverse():
        print(f"[{ts()}] ERROR: adb reverse failed")
        await relay.stop()
        return None

    # 5. Set up iptables
    if not setup_iptables():
        print(f"[{ts()}] ERROR: iptables setup failed")
        await relay.stop()
        clear_adb_reverse()
        return None

    # 6. Restart app
    print(f"[{ts()}] Restarting app...")
    kill_app()
    time.sleep(2)
    start_app()

    # 7. Wait for 0AMV data
    print(f"[{ts()}] Waiting for 0AMV data (max {MAX_WAIT}s)...")
    start_time = time.time()
    result = None
    while time.time() - start_time < MAX_WAIT:
        await asyncio.sleep(POLL_SECONDS)
        result = relay.extract_oamv_value()
        if result["latest"]:
            elapsed = time.time() - start_time
            print(f"[{ts()}] 0AMV found after {elapsed:.0f}s: prev_close={result['prev_close']}, latest={result['latest']}, change_pct={result['change_pct']}")
            if result["range"]:
                print(f"[{ts()}] Range: {result['range']}")
            break

    # 8. Clean up
    print(f"[{ts()}] Cleaning up...")
    clear_iptables()
    clear_adb_reverse()
    await relay.stop()

    # 9. Save to DB
    if result and result["latest"]:
        save_to_db(result)
        print(f"[{ts()}] Saved to database: {DB_PATH}")
    else:
        print(f"[{ts()}] No 0AMV data found")

    print(f"[{ts()}] === Fetch Complete ===")
    return result


def save_to_db(result: dict):
    """Save 0AMV data to SQLite database."""
    conn = sqlite3.connect(str(DB_PATH))
    cursor = conn.cursor()

    # Ensure table exists with new columns
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS active_mv_compass (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL UNIQUE,
            prev_close REAL,
            latest REAL,
            open_val REAL,
            high REAL,
            low REAL,
            change_val REAL,
            change_pct REAL,
            range_text TEXT,
            raw_values TEXT,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime'))
        )
    """)

    # Add new columns if upgrading from old schema
    for col, col_type in [("prev_close", "REAL"), ("latest", "REAL"), ("open_val", "REAL"),
                           ("high", "REAL"), ("low", "REAL"), ("change_val", "REAL"),
                           ("change_pct", "REAL")]:
        try:
            cursor.execute(f"ALTER TABLE active_mv_compass ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError:
            pass  # Column already exists

    today = datetime.now(TZ).strftime("%Y%m%d")
    cursor.execute("""
        INSERT INTO active_mv_compass
            (trade_date, prev_close, latest, open_val, high, low, change_val, change_pct, range_text, raw_values, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
        ON CONFLICT(trade_date) DO UPDATE SET
            prev_close = excluded.prev_close,
            latest = excluded.latest,
            open_val = excluded.open_val,
            high = excluded.high,
            low = excluded.low,
            change_val = excluded.change_val,
            change_pct = excluded.change_pct,
            range_text = excluded.range_text,
            raw_values = excluded.raw_values,
            updated_at = datetime('now', 'localtime')
    """, (today,
          result.get("prev_close"),
          result.get("latest"),
          result.get("open"),
          result.get("high"),
          result.get("low"),
          result.get("change"),
          result.get("change_pct"),
          result.get("range", ""),
          json.dumps(result, ensure_ascii=False)))

    conn.commit()
    conn.close()


async def main():
    if "--loop" in sys.argv:
        # Poll every N seconds
        interval = int(sys.argv[sys.argv.index("--loop") + 1]) if "--loop" in sys.argv and sys.argv.index("--loop") + 1 < len(sys.argv) else 300
        print(f"[{ts()}] Starting fetch loop (every {interval}s)")
        while True:
            await fetch_once()
            print(f"[{ts()}] Sleeping {interval}s...")
            await asyncio.sleep(interval)
    else:
        await fetch_once()


if __name__ == "__main__":
    asyncio.run(main())
