# wxrelay

> 面向 Windows 微信 4.x 的**只读监听、图片自动解密、聚合中继推送**工具，采用**前后端彻底解耦**架构，兼顾现代美观的控制台体验与极低的后台资源占用。

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](engine/LICENSE-APACHE-2.0)
[![Python](https://img.shields.io/badge/python-3.10%2B-green.svg)](#快速开始)
[![Platform](https://img.shields.io/badge/platform-Windows%2064--bit-lightgrey.svg)](#快速开始)

## 核心特性

- **纯只读、零入侵**：不注入 DLL、不 Hook 微信进程、不修改微信原生文件、不走任何第三方协议，仅通过 `ReadProcessMemory` 只读提取密钥并解密本地副本。
- **极低资源占用**：
  - **增量 WAL 帧合并**：保留干净的主库解密底本（`*.base`），新消息到达时仅解密新增的 `-wal` 帧（通常 < 40KB），不再每次全量重解整个主库。
  - **空闲零 I/O 门控**：轮询前仅对消息库及 `-wal` 执行轻量 `stat` 指纹比对，无变化时直接跳过，空闲 CPU ≈ 0%、磁盘 0 I/O。
  - **关窗即 0 UI 占用**：后台 Python 守护进程常驻内存仅约 **30–40 MB**，关闭控制台窗口后前端内存彻底归零。
- **前后端解耦 + 零依赖系统托盘**：
  - 后端内置基于标准库的轻量本地 HTTP + SSE 服务（仅监听 `127.0.0.1`），无需 FastAPI / Flask / Electron。
  - 纯 Win32 `ctypes` 系统托盘图标（无需 `pystray` / `Pillow`），左键以 Edge `--app` 独立窗口打开现代 Web 控制台，支持深浅双主题。
- **生产级推送可靠性**：
  - **聚合防抖窗口**：同一群连续发言（文字 + 图片）按静默时间/最长窗口自动聚合封包，降低远端解析与 LLM 调用成本。
  - **图片自动解密**：收到图片消息自动解密本地 `.dat` 为 `jpg/png`，随 `multipart/form-data` 一并推送，并支持按天数自动清理过期缓存。
  - **断网持久化重试**：推送失败自动落盘至 `exports/bridge_queue.json` 指数退避重试，配合 `batch_key` 幂等去重。
  - **配置热更新**：在控制台增删监听群、修改接口地址/Token/聚合窗口，保存即刻生效，无需重启。

---

## 架构概览

```text
Weixin.exe (4.x 内存只读取钥)
       │
       ▼
engine/wxdb.py + engine/media.py   ──▶ 增量 WAL 解密 + stat 零 I/O 门控 + .dat 图片解密
       │
       ▼
bridge_daemon.py (~35 MB 常驻)      ──▶ 聚合窗口 ─▶ 持久化重试队列 ─▶ POST 目标服务器 (/ingest)
       │
       ├── 127.0.0.1:18765 (HTTP + SSE) ──▶ ui/ 现代 Web 控制台 (Edge --app 独立窗，关窗 0 占用)
       └── tray_app.py (纯 Win32 托盘)   ──▶ 一键唤起控制台 / 暂停恢复 / 立即推送 / 退出
```

---

## 快速开始

### 1. 环境准备

- Windows 10 / 11（64 位）
- Python 3.10+（64 位，推荐 3.12 / 3.13）
- PC 微信 4.x 已登录并在运行（已在微信 **4.2.0.53** 实测通过）

```powershell
git clone https://github.com/ZJDqtjs/wxrelay.git
cd wxrelay

python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### 2. 创建配置文件

复制模板生成 `erp_bridge.json`（该文件已加入 `.gitignore`，不会被提交）：

```powershell
copy erp_bridge.example.json erp_bridge.json
```

编辑 `erp_bridge.json`（也可启动后直接在 Web 控制台可视化修改并热生效）：

```json
{
    "groups": ["示例群聊名称或xxx@chatroom"],
    "erp_url": "https://your-server.example.com/api/wechat/ingest",
    "token": "replace-with-your-secret-token",
    "interval": 3,
    "debounce_seconds": 45,
    "max_window_seconds": 120,
    "image_wait_seconds": 4,
    "img_cache_days": 7,
    "api_port": 18765
}
```

### 3. 启动方式

- **推荐（系统托盘 + 无黑窗 + 自动弹出独立控制台）**：双击运行 `start_bridge_ui.bat`
- **静默驻留托盘（适合加入 Windows 开机自启）**：
  ```powershell
  .\.venv\Scripts\pythonw.exe tray_app.py --no-open
  ```
- **仅命令行运行守护进程（无托盘）**：
  ```powershell
  .\.venv\Scripts\python.exe bridge_daemon.py
  ```
  随后浏览器访问 `http://127.0.0.1:18765`。

---

## 推送协议格式（Webhook / Ingest）

`wxrelay` 以 `POST multipart/form-data` 推送到配置的 `erp_url`，请求头携带：

- `X-Wechat-Token: <token>`

表单字段：

- `payload`：UTF-8 JSON 字符串
- `files`：零个或多个解密后的图片文件（可选，与 `messages[].image_file` 对应）

`payload` 示例：

```json
{
  "batch_key": "12345678901@chatroom:1700000000001:1700000000002:2",
  "group_id": "12345678901@chatroom",
  "group_name": "示例业务对接群",
  "messages": [
    {
      "seq": 1700000000001,
      "local_id": 126,
      "time": "2026-12-12 10:15:20",
      "sender": "张三",
      "type": "文本",
      "content": "麻烦确认下今天发货清单"
    },
    {
      "seq": 1700000000002,
      "local_id": 127,
      "time": "2026-12-12 10:15:25",
      "sender": "张三",
      "type": "图片",
      "content": "[图片]",
      "image_file": "12345678901@chatroom_127.jpg"
    }
  ]
}
```

---

## CLI 辅助工具

除常驻守护进程与控制台外，项目还内置纯命令行共读/导出工具 `wxreader.py` 与旧版 CLI 桥接 `erp_bridge.py`：

```powershell
.\.venv\Scripts\python.exe wxreader.py groups                          # 列出本地所有微信群
.\.venv\Scripts\python.exe wxreader.py tail 群名 --limit 20            # 查看最新 20 条消息
.\.venv\Scripts\python.exe wxreader.py export 群名 --since 2026-12-01 --format md
.\.venv\Scripts\python.exe erp_bridge.py --test-recent 10              # 端到端联调测试
.\.venv\Scripts\python.exe erp_bridge.py --sync-since 2026-12-01       # 按日期补推历史
```

---

## 目录结构

```text
wxrelay/
├── bridge_daemon.py        # 解耦守护进程（监听 + 聚合 + 队列 + 本地 HTTP/SSE API）
├── tray_app.py             # 零依赖 Win32 系统托盘 + Edge --app 独立窗口启动器
├── erp_bridge.py           # 推送协议封装、图片解密重试与 CLI 入口
├── wxreader.py             # 微信群聊只读查询/导出 CLI
├── smoke_test.py           # 密钥与数据库连通性冒烟测试
├── start_bridge_ui.bat     # 一键启动（无黑窗托盘 + 控制台）
├── start_erp_bridge.bat    # 纯命令行后台启动脚本
├── erp_bridge.example.json # 配置文件模板
├── requirements.txt        # 极简依赖（仅 cryptography + zstandard）
├── ui/                     # 离线现代 Web 控制台（原生 HTML/CSS/JS）
│   ├── index.html
│   ├── style.css
│   └── app.js
└── engine/                 # 本地数据库与媒体解密引擎层
    ├── wxdb.py             # 内存取钥 + SQLCipher4 增量 WAL 解密 + stat 门控轮询
    ├── media.py            # 微信 .dat 图片本地解密
    ├── logger.py           # 轻量日志垫片
    └── LICENSE-APACHE-2.0
```

---

## 开源致谢与许可声明

本项目基于 **Apache-2.0** 协议开源（见根目录 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)）。

- 本项目的底层微信 4.x 数据库密钥提取、SQLCipher4 解密及 `.dat` 图片解密引擎层复用并修改自开源项目 **[wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)**（v1.3.0.3，Apache-2.0 协议，原协议全文保留于 [engine/LICENSE-APACHE-2.0](engine/LICENSE-APACHE-2.0)）：
  - `engine/wxdb.py`（源自 `wechatauto/db.py`）：移除重型日志依赖，新增 `.base` 主库快照 + 增量 WAL 帧合并、空闲 `stat` 零 I/O 轮询门控与性能统计。
  - `engine/media.py`（源自 `wechatauto/media.py`）：移除重型日志依赖，供后台静默解密微信本地 `.dat` 图片。
- `bridge_daemon.py`、`tray_app.py`、`erp_bridge.py`、`wxreader.py` 与 `ui/` 控制台为本项目自研的前后端解耦守护进程、聚合中继、重试队列、轻量 Web 控制台与 Win32 托盘启动器。
- 本项目仅供个人学习、合规的数据备份与自有业务消息中继使用。请妥善保管本地密钥缓存与群聊隐私数据，切勿用于任何违法违规用途。
