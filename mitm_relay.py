"""MITM Relay - modify stockdetail2 data_level to request more kline history."""
import subprocess, time, socket, threading, struct, re, sqlite3, os, sys

ADB = r"C:\Users\YCH1224\AppData\Local\Android\Sdk\platform-tools\adb.exe"
DB = r"C:\Users\YCH1224\.claude\skills\zettaranc-skill\data\stock_data.db"
SERVER_IP = "106.13.244.154"
CAPTURE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures", "raw_capture")

def read_varint(data, pos):
    val = 0; shift = 0
    while pos < len(data):
        b = data[pos]; pos += 1
        val |= (b & 0x7f) << shift; shift += 7
        if b < 0x80: return val, pos
    return None, pos

def to_varint(n):
    r = []
    while n > 127: r.append((n & 0x7F) | 0x80); n >>= 7
    r.append(n & 0x7F); return bytes(r)

def modify_stockdetail2(data, target_level):
    """Increase data_level in stockdetail2 request and add count param."""
    idx = data.find(b'stockdetail2.q2')
    if idx < 0: return data, False

    # Find field 10 (data_level) varint: tag 0x50 = (10<<3)|0
    # Search for tag 0x50 in the inner message portion
    # The inner message is after the method string and params
    search_start = data.find(b'Z_SK0AMV', idx)
    if search_start < 0: search_start = idx + 24

    tag_pos = data.find(b'\x50', search_start)
    if tag_pos < 0: return data, False

    tag = data[tag_pos]
    if (tag & 7) != 0: return data, False  # not varint

    old_val, new_pos = read_varint(data, tag_pos + 1)
    if old_val is None: return data, False

    print(f'  [MITM] data_level: {old_val} -> {target_level}')

    # Replace old varint with new one
    new_varint = to_varint(target_level)
    old_varint = to_varint(old_val)
    result = bytearray(data)
    old_start = tag_pos + 1
    old_len = len(old_varint)
    result[old_start:old_start + old_len] = new_varint

    # If new varint is different size, pad or trim
    if len(new_varint) != old_len:
        diff = len(new_varint) - old_len
        if diff > 0:
            result[old_start:old_start] = b'\x00' * diff
        else:
            del result[old_start:old_start - diff]

    return bytes(result), True


def parse_kline_entries(payload):
    """Parse OHLCV entries from kline response."""
    ppos = payload.find(bytes.fromhex('31a526'))
    if ppos < 0:
        return []
    p = ppos
    entries = []
    while p < len(payload) - 3 and len(entries) < 2000:
        if payload[p] == 0x08:
            dt, new_p = read_varint(payload, p + 1)
            if dt is None or dt < 20000000 or dt > 21000000:
                p += 1; continue
            p = new_p
            vals = {'trade_date': str(dt)}
            for tb, fn in [(0x10, 'open'), (0x18, 'close'), (0x20, 'high'), (0x28, 'low')]:
                if p < len(payload) and payload[p] == tb:
                    v, p = read_varint(payload, p + 1)
                    if v is not None: vals[fn] = v / 10.0
            while p < len(payload) and payload[p] in (0x30, 0x38, 0x40, 0x48, 0x50, 0x58):
                _, p = read_varint(payload, p)
            if 'close' in vals: entries.append(vals)
        else:
            p += 1
    return entries


def main():
    target_level = int(sys.argv[1]) if len(sys.argv) > 1 else 9

    print(f'[MITM] Target data_level: {target_level}')

    # Kill app
    subprocess.run([ADB, "shell", "am force-stop com.ez08.compass"], capture_output=True)
    time.sleep(2)
    subprocess.run([ADB, "root"], capture_output=True)
    time.sleep(1)

    captured = []
    modify_count = 0

    def run_relay():
        nonlocal modify_count
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(('0.0.0.0', 18081))
        srv.listen(1)
        srv.settimeout(180)
        try:
            client, addr = srv.accept()
            print(f'[Relay] Client connected')
            remote = socket.socket()
            remote.settimeout(15)
            remote.connect((SERVER_IP, 8081))

            def pipe_c2s():
                nonlocal modify_count
                try:
                    while True:
                        data = client.recv(65536)
                        if not data: break
                        captured.append(('CLIENT_ORIG', data))
                        modified, changed = modify_stockdetail2(data, target_level)
                        if changed:
                            modify_count += 1
                            captured.append(('CLIENT_MOD', modified))
                        remote.sendall(modified)
                except: pass

            def pipe_s2c():
                try:
                    while True:
                        data = remote.recv(65536)
                        if not data: break
                        captured.append(('SERVER', data))
                        client.sendall(data)
                except: pass

            t1 = threading.Thread(target=pipe_c2s, daemon=True)
            t2 = threading.Thread(target=pipe_s2c, daemon=True)
            t1.start(); t2.start()
            t1.join(timeout=120); t2.join(timeout=120)
            client.close(); remote.close()
        except Exception as e:
            print(f'[Relay] Error: {e}')
        finally:
            srv.close()

    relay_t = threading.Thread(target=run_relay, daemon=True)
    relay_t.start()
    time.sleep(1)

    subprocess.run([ADB, "reverse", "tcp:18081", "tcp:18081"], capture_output=True)
    subprocess.run([ADB, "shell", "iptables -t nat -F OUTPUT"], capture_output=True)
    subprocess.run([ADB, "shell", "iptables -t nat -A OUTPUT -p tcp --dport 8081 -j REDIRECT --to-ports 18081"], capture_output=True)
    subprocess.run([ADB, "shell", "monkey -p com.ez08.compass 1"], capture_output=True)

    print(f'Waiting 120s...')
    time.sleep(120)

    subprocess.run([ADB, "shell", "iptables -t nat -F OUTPUT"], capture_output=True)
    subprocess.run([ADB, "reverse", "--remove", "tcp:18081"], capture_output=True)

    total = sum(len(d) for _, d in captured)
    print(f'Captured {len(captured)} chunks, {total} bytes, {modify_count} modified')

    # Analyze server responses
    all_server_data = b''
    for tag, d in captured:
        if tag == 'SERVER':
            all_server_data += d

    # Find kline frames
    pos = 0
    all_entries = []
    while pos < len(all_server_data) - 5:
        if all_server_data[pos:pos + 1] == b'\xfe':
            flen = struct.unpack('>I', all_server_data[pos + 1:pos + 5])[0]
            if flen > 1000 and pos + 5 + flen <= len(all_server_data):
                payload = all_server_data[pos + 5:pos + 5 + flen]
                if b'kline' in payload and b'SK0AMV' in payload:
                    print(f'\n*** KLINE frame: {flen} bytes ***')
                    entries = parse_kline_entries(payload)
                    if entries:
                        print(f'  {len(entries)} entries: {entries[0]["trade_date"]} -> {entries[-1]["trade_date"]}')
                        all_entries = entries
                pos += 5 + flen
                continue
        pos += 1

    if all_entries:
        # Save to DB
        conn = sqlite3.connect(DB)
        cur = conn.cursor()
        cur.execute('''CREATE TABLE IF NOT EXISTS active_mv_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date TEXT NOT NULL UNIQUE,
            open_val REAL, close_val REAL, high REAL, low REAL,
            vol_val INTEGER, amount_val INTEGER, created_at TEXT DEFAULT (datetime('now','localtime')))''')
        saved = 0
        for e in all_entries:
            try:
                cur.execute('''INSERT OR IGNORE INTO active_mv_history
                    (trade_date, open_val, close_val, high, low)
                    VALUES (?,?,?,?,?)''',
                    (e['trade_date'], e.get('open'), e.get('close'), e.get('high'), e.get('low')))
                if cur.rowcount > 0: saved += 1
            except: pass
        conn.commit()
        cur.execute('SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM active_mv_history')
        cnt, dmin, dmax = cur.fetchone()
        conn.close()
        print(f'\n[DB] Total: {cnt} records, {dmin} -> {dmax}')
        print(f'[DB] Added {saved} new records')
    else:
        print('\n[FAIL] No kline data found')

    # Save capture for debugging
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    with open(os.path.join(CAPTURE_DIR, f'mitm_level{target_level}.bin'), 'wb') as f:
        f.write(all_server_data)


if __name__ == "__main__":
    main()
