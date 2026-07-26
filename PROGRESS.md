# 指南针 0AMV 爬虫 — 进度存档
**更新时间**: 2026-07-26

## 重大突破 (2026-07-26)
- **Relay方案跑通**: adb reverse + iptables + TCP relay，成功捕获155KB包含0AMV的流量
- 关键流程: kill app → iptables REDIRECT → adb reverse → start relay → start app → capture
- 所有7个已知服务器IP TCP连接正常，auth重放被拒(errcode=1, 会话绑定)
- 新发现服务器IP: 82.157.134.204, 43.144.128.222
**目标**: 脱离模拟器，直接请求服务器获取活跃市值(0AMV)

---

## 已完成

### 1. 协议完整逆向
- 传输: TCP port 8081, 帧格式 `0xFE + 4B大端长度 + protobuf载荷`
- 底层库: SMACK XMPP (`com.trade.socket` / thinkive框架)
- 已知服务器IP (DNS轮询): 106.13.245.100, 106.13.244.154, 106.13.249.163, 114.111.24.96, 118.89.214.113, 43.144.170.163

### 2. 0AMV API & 字段映射
- 请求: `ez08.zntr.hq.stockdetail.q2` (secucode=Z_SK0AMV, data_level=1)
- 响应: `ez08.zntr.hq.stockdetail.p`
- **今收 = Field 5 (tag 0x28) varint ÷ 10**
- **昨收 = Field 13 (tag 0x68) varint ÷ 10**
- 分时线: `ez08.zntr.hq.mline.q2`
- 示例: 昨收212,881.3 / 今收203,868.5 / 涨跌幅-4.23%

### 3. 认证机制 (2026-07-26 深入分析)
- 静态设备token: `5CI/GDt//FwzNzWWBANSwg==` (auth connect8 response)
- 登录后token: `znzappb62686a3353ea2dbfb0a77557841e9d1`
- **Auth流程**:
  1. Client → Server: `ez08.auth.connect8` (含 pkeya = 1024-bit RSA公钥)
  2. Server → Client: `ez08.auth.connect` (含 token + rc4key + channelid)
  3. rc4key = 服务器用客户端公钥加密的RC4会话密钥 (128 bytes)
  4. 后续通信可能用RC4加密 (需验证)
- **CORRECT_AUTH_REQ.bin** 显示可能需要 **双层封帧**:
  - 外层: `0xFE + 4B len + [内层完整帧]`
  - 内层: `0xFE + 4B len + [protobuf payload]`
  - 可能这是 auth connect8 的独立握手格式 (与后续数据帧不同)
- **Auth绑定TCP会话 —— 重放被拒 (errcode=33)**

### 4. 可用工具脚本
| 文件 | 状态 |
|------|------|
| `fetch_0amv.py` | ✅ 中继+ADB劫持+解析+存库, 可用 |
| `compass_client.py` | ❌ 独立客户端, auth重放失败 |
| `captures/tcp_relay.py` | ✅ TCP中继代理 |
| `captures/raw_capture/` | ✅ 多个会话的抓包数据 (含 auth/0AMV/登录流) |

### 5. APK反编译 ✅ 已突破
- jadx 1.5.1 安装在 `C:/Users/YCH1224/Downloads/jadx/`
- ~~全量反编译~~ → ~~Frida dump 失败~~ 
- **2026-07-26: 从 VDEX 成功提取真实 DEX**
  - VDEX 路径: `/data/app/.../oat/x86_64/base.vdex` (83.5 MB)
  - Python 直接解析 VDEX 头 → 提取 embedded DEX (83.5 MB)
  - 修复 checksum → **jadx 正在反编译 (`jadx_final/`)**
- 已确认域名: aweb.compass.cn, imapp.compass.cn, hq.compass.cn (都不是8081服务器)

### 6. DEX包结构分析
- 总包数: 3091 (来自壳dex)
- 关键包: com.trade.socket (36), com.ez08.market (562), com.ez08.trade (301), com.ez08.eznet (14), com.compass.protocal (4), com.compass.net (7), com.thinkive.framework (29)

### 7. 抓包Auth分析 (2026-07-26)
- CORRECT_AUTH_REQ.bin 揭示可能双层封帧 (外层包裹内层帧)
- Auth流程: Client发RSA公钥 → Server回传rc4key(RSA加密的RC4会话密钥)
- channelid绑定TCP会话, 重放被拒errcode=33由此而来

---

## 待完成

### jadx反编译完成后 grep 源码找:
- `setHost` / `getServerDomain` / `getServerUrl` → 服务器域名
- `KeyPairGenerator` / `genKeyPair` → RSA密钥生成逻辑
- `ClientConfigManagerImpl` → 服务器配置
- RC4 / `Cipher` / `javax.crypto` → 会话加密逻辑
- `ez08.auth` 相关类 → 完整auth协议实现

### 独立客户端修复路线:
1. ✅ 协议帧格式已知
2. ✅ 0AMV API 已知
3. 🔍 **需反编译源码**: 双层封帧逻辑、RSA密钥生成、RC4解密
4. 🔨 修改 compass_client.py: 动态RSA → 解密rc4key → 加密后续请求
5. 🎯 DNS解析动态IP → TCP连接 → auth.connect8 → 请求0AMV

### 兜底: fetch_0amv.py 自动化
- MuMu命令行启动 + monkey打开APP → 中继劫持 → 定时抓取

---

## 关键路径
```
scripts/compass_crawler/
├── fetch_0amv.py          # 自动抓取 (✅可用)
├── compass_client.py       # 独立客户端 (❌auth失败)
├── captures/
│   ├── tcp_relay.py        # TCP中继
│   └── raw_capture/        # 多个会话抓包数据
├── apk_extracted/          # APK解压
├── jadx_full/              # jadx反编译输出 (后台运行中)
└── jadx_output/            # (空)
```
数据库: `data/stock_data.db` → `active_mv_compass` 表
ADB: `C:/Users/YCH1224/AppData/Local/Android/Sdk/platform-tools/adb.exe`
MuMu设备: `127.0.0.1:16384`
jadx: `C:/Users/YCH1224/Downloads/jadx/`
