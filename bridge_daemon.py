# -*- coding: utf-8 -*-
"""bridge_daemon.py —— 前后端彻底解耦的微信群聊监听守护进程 + 轻量本地 HTTP/SSE 控制台 API。

设计目标：
1. 零重型 Web 框架依赖（纯标准库 ThreadingHTTPServer + SSE），仅监听 127.0.0.1。
2. 后台常驻内存约 25~40 MB，配合 engine/wxdb.py 的增量 WAL 合并与 stat 门控，空闲 CPU ≈ 0%。
3. 关闭浏览器/UI 窗口后，前端 0 内存占用，后台继续稳定监听、解密图片、聚合推送与断网重试。
4. 支持配置热更新（增删监听群、改聚合参数、改 ERP 地址/Token 无需重启）、实时日志/消息流、
   图片缓存自动清理、一键补推历史、进程资源占用自监控。
"""
from __future__ import annotations

import argparse
import collections
import ctypes
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import mimetypes
import os
import queue
import socket
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass

from engine import Listener, WeChatDB
from engine.media import MediaDownloader
from erp_bridge import (
    DEFAULT_CONFIG,
    EXPORT_DIR,
    IMG_CACHE_DIR,
    QUEUE_FILE,
    post_batch,
    try_decrypt_image,
)
from wxreader import ChatReader, safe_name

UI_DIR = HERE / "ui"
LOG_FILE = EXPORT_DIR / "erp_bridge.log"
DEFAULT_PORT = 18765


# ---------------------------------------------------------------------------
# 纯 Win32 轻量进程资源监控（无需 psutil）
# ---------------------------------------------------------------------------
class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class ProcessMonitor:
    """读取当前 Python 守护进程内存（MB）与近段 CPU 占用率（%）。"""

    def __init__(self) -> None:
        self._start_ts = time.time()
        self._last_wall = time.monotonic()
        self._last_cpu = self._read_cpu_seconds()
        self._last_pct = 0.0
        self._lock = threading.Lock()

    @staticmethod
    def _read_rss_mb() -> float:
        if os.name != "nt":
            return 0.0
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            hproc = k32.GetCurrentProcess()
            pmc = _PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            if psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
                return round(pmc.WorkingSetSize / (1024 * 1024), 1)
        except Exception:
            pass
        return 0.0

    @staticmethod
    def _read_cpu_seconds() -> float:
        if os.name != "nt":
            return time.process_time()
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
            ]
            k32.GetProcessTimes.restype = wintypes.BOOL
            hproc = k32.GetCurrentProcess()
            c, e, k, u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if k32.GetProcessTimes(hproc, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                kt = (k.dwHighDateTime << 32) | k.dwLowDateTime
                ut = (u.dwHighDateTime << 32) | u.dwLowDateTime
                return (kt + ut) / 1e7
        except Exception:
            pass
        return time.process_time()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now_wall = time.monotonic()
            now_cpu = self._read_cpu_seconds()
            dt = now_wall - self._last_wall
            if dt >= 0.8:
                dc = max(0.0, now_cpu - self._last_cpu)
                self._last_pct = round(min(100.0, (dc / dt) * 100.0), 2)
                self._last_wall = now_wall
                self._last_cpu = now_cpu
            return {
                "pid": os.getpid(),
                "rss_mb": self._read_rss_mb(),
                "cpu_percent": self._last_pct,
                "uptime_seconds": int(time.time() - self._start_ts),
                "threads": threading.active_count(),
            }


# ---------------------------------------------------------------------------
# SSE 事件广播器（无前端连接时零开销）
# ---------------------------------------------------------------------------
class EventHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: set[queue.Queue] = set()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._clients.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._clients.discard(q)

    def publish(self, event: str, data: Any) -> None:
        with self._lock:
            if not self._clients:
                return
            clients = list(self._clients)
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
        for q in clients:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    pass

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)


# ---------------------------------------------------------------------------
# 可热更新 + 支持立即重试/删除的持久化推送队列
# ---------------------------------------------------------------------------
class ManagedBatchQueue:
    def __init__(self, erp_url: str, token: str, on_log, on_change) -> None:
        self.erp_url = erp_url
        self.token = token
        self._on_log = on_log
        self._on_change = on_change
        self._lock = threading.Lock()
        self._items: list[dict] = self._load()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="bridge-queue", daemon=True)
        self.sent_batches = 0
        self.sent_messages = 0
        self.sent_images = 0
        self.last_push_time = ""
        self.last_error = ""

    def update_target(self, erp_url: str, token: str) -> None:
        with self._lock:
            self.erp_url = erp_url
            self.token = token
        self._wake.set()

    def _load(self) -> list[dict]:
        if not QUEUE_FILE.is_file():
            return []
        try:
            data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save(self) -> None:
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        tmp = QUEUE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._items, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, QUEUE_FILE)

    def enqueue(self, batch: dict) -> None:
        batch = dict(batch)
        batch.setdefault("enqueued_at", time.strftime("%Y-%m-%d %H:%M:%S"))
        batch.setdefault("attempts", 0)
        batch.setdefault("last_error", "")
        with self._lock:
            self._items.append(batch)
            self._save()
        self._wake.set()
        self._on_change()

    def snapshot(self) -> list[dict]:
        with self._lock:
            out = []
            for it in self._items:
                msgs = it.get("messages") or []
                out.append({
                    "batch_key": it.get("batch_key", ""),
                    "group_id": it.get("group_id", ""),
                    "group_name": it.get("group_name", ""),
                    "message_count": len(msgs),
                    "image_count": sum(1 for m in msgs if m.get("local_image_path")),
                    "enqueued_at": it.get("enqueued_at", ""),
                    "attempts": it.get("attempts", 0),
                    "last_error": it.get("last_error", ""),
                    "preview": (msgs[-1].get("content", "")[:60] if msgs else ""),
                })
            return out

    def referenced_images(self) -> set[str]:
        with self._lock:
            refs: set[str] = set()
            for it in self._items:
                for m in it.get("messages") or []:
                    p = m.get("local_image_path")
                    if p:
                        refs.add(os.path.basename(p))
            return refs

    def remove(self, batch_key: str) -> bool:
        with self._lock:
            before = len(self._items)
            self._items = [x for x in self._items if x.get("batch_key") != batch_key]
            changed = len(self._items) != before
            if changed:
                self._save()
        if changed:
            self._on_log(f"[队列] 已手动移除批次 {batch_key}")
            self._on_change()
        return changed

    def trigger_retry(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _loop(self) -> None:
        backoff = 5
        while not self._stop.is_set():
            item = None
            with self._lock:
                if self._items:
                    item = self._items[0]
                    url = self.erp_url
                    tok = self.token
            if not item:
                self._wake.wait(2.0)
                self._wake.clear()
                continue
            try:
                resp = post_batch(url, tok, item)
                msgs = item.get("messages") or []
                img_n = sum(1 for m in msgs if m.get("local_image_path"))
                self._on_log(
                    f"[推送成功] 群={item['group_name']} 条数={len(msgs)} 图片={img_n} "
                    f"batch_id={resp.get('batch_id')} dup={resp.get('duplicate')}"
                )
                with self._lock:
                    if self._items and self._items[0].get("batch_key") == item.get("batch_key"):
                        self._items.pop(0)
                        self._save()
                    self.sent_batches += 1
                    self.sent_messages += len(msgs)
                    self.sent_images += img_n
                    self.last_push_time = time.strftime("%Y-%m-%d %H:%M:%S")
                    self.last_error = ""
                backoff = 5
                self._on_change()
            except Exception as e:
                err_str = str(e)
                self._on_log(f"[推送失败，{backoff}s 后重试] 群={item.get('group_name')} | {err_str}")
                with self._lock:
                    if self._items and self._items[0].get("batch_key") == item.get("batch_key"):
                        self._items[0]["attempts"] = int(self._items[0].get("attempts", 0)) + 1
                        self._items[0]["last_error"] = err_str
                        self._save()
                    self.last_error = err_str
                self._on_change()
                self._wake.wait(backoff)
                self._wake.clear()
                backoff = min(backoff * 2, 120)


# ---------------------------------------------------------------------------
# 核心守护服务（前后端解耦层）
# ---------------------------------------------------------------------------
class BridgeService:
    def __init__(self, config_path: Path = DEFAULT_CONFIG) -> None:
        self.config_path = config_path
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        IMG_CACHE_DIR.mkdir(parents=True, exist_ok=True)

        self.hub = EventHub()
        self.proc_mon = ProcessMonitor()

        self._logger = self._setup_logger()
        self._log_ring: collections.deque[dict] = collections.deque(maxlen=250)
        self._msg_ring: collections.deque[dict] = collections.deque(maxlen=150)
        self._ring_lock = threading.Lock()

        self.cfg = self._load_config()
        self._cfg_lock = threading.Lock()

        self.db: WeChatDB | None = None
        self.reader: ChatReader | None = None
        self.md: MediaDownloader | None = None
        self.listener: Listener | None = None

        self._db_state = "initializing"  # initializing | connected | error
        self._db_error = ""
        self._paused = False
        self._sync_running = False
        self._targets: list[tuple[str, str]] = []
        self._live_fhs: dict[str, Any] = {}
        self._buf_lock = threading.Lock()
        self._buffers: dict[str, dict] = {}
        self._ctrl_lock = threading.Lock()

        self.queue = ManagedBatchQueue(
            self.cfg.get("erp_url", ""),
            self.cfg.get("token", ""),
            on_log=self.log,
            on_change=self._emit_status,
        )

        self._stop = threading.Event()
        self._bg_thread = threading.Thread(target=self._housekeeping_loop, name="bridge-housekeep", daemon=True)
        self._last_prune_ts = 0.0

    def _setup_logger(self) -> logging.Logger:
        logger = logging.getLogger("wxrelay.bridge")
        logger.setLevel(logging.INFO)
        if not logger.handlers:
            fh = RotatingFileHandler(
                str(LOG_FILE), maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
            )
            fh.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
            logger.addHandler(fh)
            if sys.stdout and not getattr(sys, "frozen", False):
                sh = logging.StreamHandler(sys.stdout)
                sh.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
                logger.addHandler(sh)
        return logger

    def log(self, msg: str, level: str = "info") -> None:
        self._logger.info(msg)
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "ts": time.time(),
            "level": level,
            "message": msg,
        }
        with self._ring_lock:
            self._log_ring.append(entry)
        self.hub.publish("log", entry)

    def _load_config(self) -> dict:
        defaults = {
            "groups": [],
            "erp_url": "",
            "token": "",
            "interval": 3,
            "debounce_seconds": 45,
            "max_window_seconds": 120,
            "image_wait_seconds": 4,
            "img_cache_days": 7,
            "api_port": DEFAULT_PORT,
        }
        if self.config_path.is_file():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    defaults.update(raw)
            except Exception as e:
                self._logger.error(f"读取配置失败，使用默认值: {e}")
        return defaults

    def _save_config(self, cfg: dict) -> None:
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=4), encoding="utf-8")
        os.replace(tmp, self.config_path)

    def start(self) -> None:
        self.queue.start()
        self._bg_thread.start()
        # 后台异步连接微信，不阻塞本地 HTTP 控制台启动
        threading.Thread(target=self.connect_wechat, name="bridge-init-wx", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self.log("正在停止守护进程，冲刷剩余聚合缓冲…")
        try:
            self.flush_all()
        except Exception:
            pass
        with self._ctrl_lock:
            self._stop_listener_locked()
        self.queue.stop()
        self.log("守护进程已停止。")

    def _stop_listener_locked(self) -> None:
        if self.listener:
            try:
                self.listener.stop()
                self.listener.save_watermark(force=True)
            except Exception:
                pass
            self.listener = None
        for fh in self._live_fhs.values():
            try:
                fh.close()
            except Exception:
                pass
        self._live_fhs.clear()

    def connect_wechat(self) -> bool:
        with self._ctrl_lock:
            self._db_state = "initializing"
            self._db_error = ""
        self._emit_status()
        try:
            self.log("正在连接本地微信数据库并校验密钥…")
            db = WeChatDB()
            reader = ChatReader(db)
            md = MediaDownloader(db, save_dir=str(IMG_CACHE_DIR), image_key_scan_timeout=8.0)
            with self._ctrl_lock:
                self.db = db
                self.reader = reader
                self.md = md
                self._db_state = "connected"
                self._db_error = ""
            self.log(f"微信数据库连接成功（账号：{db.account}）")
            self._rebuild_listener()
            self._emit_status()
            return True
        except Exception as e:
            with self._ctrl_lock:
                self._db_state = "error"
                self._db_error = str(e)
            self.log(f"连接微信失败：{e}", level="error")
            self._emit_status()
            return False

    def _rebuild_listener(self) -> None:
        with self._ctrl_lock:
            self._stop_listener_locked()
            if self._stop.is_set() or not self.db or not self.reader:
                return
            with self._cfg_lock:
                groups_cfg = list(self.cfg.get("groups") or [])
                interval_s = max(1.0, float(self.cfg.get("interval", 3.0)))

            targets: list[tuple[str, str]] = []
            for name in groups_cfg:
                try:
                    gid = self.reader.resolve_group(name)
                    gname = self.db.group_id_to_name(gid) or gid
                    if not any(x[0] == gid for x in targets):
                        targets.append((gid, gname))
                except SystemExit as exc:
                    self.log(f"[跳过未找到群] {exc}", level="warn")
                except Exception as exc:
                    self.log(f"[解析群失败] {name}: {exc}", level="warn")

            self._targets = targets
            for gid, gname in targets:
                live_path = EXPORT_DIR / f"{safe_name(gname)}_live.jsonl"
                self._live_fhs[gid] = open(live_path, "a", encoding="utf-8")

            listener = Listener(self.db, interval=interval_s)
            for gid, gname in targets:
                listener.add_listener(gid, self._on_msg)
            self.listener = listener
            if not self._paused and targets:
                listener.start()
                self.log(f"监听已启动：{len(targets)} 个群，轮询间隔 {interval_s:.1f}s")
            elif not targets:
                self.log("当前未配置监听群，请在控制台勾选需要监听的群。", level="warn")
            else:
                self.log("监听处于暂停状态。")
        self._emit_status()

    def _on_msg(self, m: dict, _listener) -> None:
        if not self.db or not self.reader:
            return
        gid = m.get("username") or ""
        if gid.endswith("@chatroom"):
            gname = self.db.group_id_to_name(gid) or gid
        else:
            gname = self.reader.nickname(gid) or gid
        rec = self.reader.normalize(m, gid, gname)
        rec["is_self"] = bool(rec.get("sender_id") and rec.get("sender_id") == self.db.wxid)
        line = json.dumps(rec, ensure_ascii=False)
        now = time.monotonic()
        with self._buf_lock:
            fh = self._live_fhs.get(gid)
            if fh:
                try:
                    fh.write(line + "\n")
                    fh.flush()
                except Exception:
                    pass
            slot = self._buffers.get(gid)
            if not slot:
                slot = {"group_name": gname, "first_ts": now, "last_ts": now, "messages": []}
                self._buffers[gid] = slot
            slot["last_ts"] = now
            slot["messages"].append(rec)

        with self._ring_lock:
            self._msg_ring.append(rec)
        self.hub.publish("message", rec)
        preview = str(rec["content"])[:80].replace("\n", " ")
        self.log(f"[新消息] {gname} | {rec['sender']} ({rec['type']}): {preview}")
        self._emit_status()

    def flush_group(self, gid: str) -> bool:
        with self._buf_lock:
            b = self._buffers.pop(gid, None)
        if not b or not b["messages"]:
            return False
        msgs = b["messages"]
        with self._cfg_lock:
            img_wait_s = float(self.cfg.get("image_wait_seconds", 4.0))
        img_ok = 0
        if self.md:
            for rec in msgs:
                if rec.get("type") == "图片" and not rec.get("local_image_path"):
                    p = try_decrypt_image(
                        self.md, gid, rec.get("local_id"), rec.get("shard"), wait_seconds=img_wait_s
                    )
                    if p:
                        rec["local_image_path"] = p
                        rec["image_name"] = os.path.basename(p)
                        img_ok += 1
        seqs = [str(r.get("seq") or "") for r in msgs if r.get("seq") is not None]
        batch_key = f"{gid}:{seqs[0] if seqs else ''}:{seqs[-1] if seqs else ''}:{len(msgs)}"
        batch = {
            "batch_key": batch_key,
            "group_id": gid,
            "group_name": b["group_name"],
            "messages": msgs,
        }
        self.log(f"[聚合封包] 群={b['group_name']} 消息={len(msgs)} 解密图片={img_ok}，加入推送队列")
        self.queue.enqueue(batch)
        return True

    def flush_all(self) -> int:
        with self._buf_lock:
            gids = list(self._buffers.keys())
        n = 0
        for gid in gids:
            if self.flush_group(gid):
                n += 1
        self._emit_status()
        return n

    def _housekeeping_loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(1.0)
            if self._stop.is_set():
                break
            # 1) 检查聚合窗口到期
            with self._cfg_lock:
                debounce_s = float(self.cfg.get("debounce_seconds", 45.0))
                max_window_s = float(self.cfg.get("max_window_seconds", 120.0))
                cache_days = float(self.cfg.get("img_cache_days", 7.0))
            now = time.monotonic()
            due_gids: list[str] = []
            with self._buf_lock:
                for gid, slot in list(self._buffers.items()):
                    if (now - slot["last_ts"] >= debounce_s) or (now - slot["first_ts"] >= max_window_s):
                        due_gids.append(gid)
            for gid in due_gids:
                try:
                    self.flush_group(gid)
                except Exception as e:
                    self.log(f"[冲刷异常] {gid}: {e}", level="error")

            # 2) 每小时自动清理过期图片缓存
            wall_now = time.time()
            if cache_days > 0 and (wall_now - self._last_prune_ts) >= 3600:
                self._last_prune_ts = wall_now
                self.prune_image_cache(days=cache_days, silent=True)

    def prune_image_cache(self, days: float | None = None, silent: bool = False) -> dict:
        if days is None:
            with self._cfg_lock:
                days = float(self.cfg.get("img_cache_days", 7.0))
        cutoff = time.time() - max(0.0, days) * 86400
        protected = self.queue.referenced_images()
        with self._buf_lock:
            for slot in self._buffers.values():
                for m in slot.get("messages") or []:
                    p = m.get("local_image_path")
                    if p:
                        protected.add(os.path.basename(p))
        removed = 0
        freed = 0
        if IMG_CACHE_DIR.is_dir():
            for p in IMG_CACHE_DIR.iterdir():
                if not p.is_file() or p.name in protected:
                    continue
                try:
                    st = p.stat()
                    if days == 0 or st.st_mtime < cutoff:
                        sz = st.st_size
                        p.unlink()
                        removed += 1
                        freed += sz
                except OSError:
                    pass
        res = {"removed": removed, "freed_mb": round(freed / (1024 * 1024), 2)}
        if not silent or removed > 0:
            self.log(f"[缓存清理] 已清理 {removed} 张图片缓存，释放 {res['freed_mb']} MB")
        return res

    # --- 控制 API ---
    def pause(self) -> None:
        with self._ctrl_lock:
            self._paused = True
            if self.listener:
                self.listener.stop()
        self.log("监听已暂停。")
        self._emit_status()

    def resume(self) -> None:
        with self._ctrl_lock:
            self._paused = False
        self._rebuild_listener()

    def update_config(self, patch: dict) -> dict:
        with self._cfg_lock:
            new_cfg = dict(self.cfg)
            if "groups" in patch and isinstance(patch["groups"], list):
                new_cfg["groups"] = [str(x).strip() for x in patch["groups"] if str(x).strip()]
            for key in ("erp_url", "token"):
                if key in patch:
                    new_cfg[key] = str(patch[key]).strip()
            for key, lo in (
                ("interval", 1.0),
                ("debounce_seconds", 3.0),
                ("max_window_seconds", 10.0),
                ("image_wait_seconds", 0.5),
                ("img_cache_days", 0.0),
            ):
                if key in patch:
                    new_cfg[key] = max(lo, float(patch[key]))
            if "api_port" in patch:
                new_cfg["api_port"] = max(1024, min(65535, int(patch["api_port"])))

            groups_or_interval_changed = (
                new_cfg.get("groups") != self.cfg.get("groups")
                or new_cfg.get("interval") != self.cfg.get("interval")
            )
            self.cfg = new_cfg
            self._save_config(new_cfg)

        self.queue.update_target(new_cfg["erp_url"], new_cfg["token"])
        self.log("配置已保存并热更新生效。")
        if groups_or_interval_changed and self._db_state == "connected":
            self._rebuild_listener()
        self._emit_status()
        return new_cfg

    def get_groups(self) -> list[dict]:
        if not self.db:
            return []
        try:
            groups = self.db.get_groups()
        except Exception as e:
            self.log(f"读取微信群列表失败：{e}", level="error")
            return []
        groups.sort(key=lambda g: -g.get("member_count", 0))
        watched_ids = {gid for gid, _ in self._targets}
        with self._cfg_lock:
            watched_names = set(self.cfg.get("groups") or [])
        with self._buf_lock:
            buf_counts = {gid: len(s["messages"]) for gid, s in self._buffers.items()}
        out = []
        for g in groups:
            gid = g["username"]
            name = g.get("name") or gid
            out.append({
                "username": gid,
                "name": name,
                "member_count": g.get("member_count", 0),
                "watched": (gid in watched_ids) or (name in watched_names),
                "buffered": buf_counts.get(gid, 0),
            })
        return out

    def get_sessions(self, limit: int = 160) -> list[dict]:
        """返回微信最近会话列表（群聊+私聊，按最近活跃排序），供仿微信左侧会话栏使用。"""
        if not self.db or not self.reader:
            return []
        try:
            raw_sessions = self.db.get_sessions(limit=limit)
        except Exception as e:
            self.log(f"读取会话列表失败：{e}", level="error")
            raw_sessions = []

        # 一次性建立群名/成员数索引，避免循环查库
        group_info: dict[str, dict] = {}
        try:
            for g in self.db.get_groups():
                group_info[g["username"]] = g
        except Exception:
            pass

        watched_ids = {gid for gid, _ in self._targets}
        with self._cfg_lock:
            watched_names = set(self.cfg.get("groups") or [])
        with self._buf_lock:
            buf_counts = {gid: len(s["messages"]) for gid, s in self._buffers.items()}

        seen: set[str] = set()
        out: list[dict] = []
        skip_system = {"brandsessionholder", "brandservicesessionholder", "fmessage", "qmessage", "floatbottle"}
        for s in raw_sessions:
            uname = s.get("username") or ""
            if not uname or uname in seen or uname in skip_system or uname.endswith("holder"):
                continue
            seen.add(uname)
            is_group = uname.endswith("@chatroom")
            if is_group:
                gi = group_info.get(uname)
                name = (gi.get("name") if gi else None) or self.db.group_id_to_name(uname) or uname
                member_count = gi.get("member_count", 0) if gi else 0
            else:
                name = self.reader.nickname(uname) or uname
                member_count = 0

            summary = s.get("summary") or ""
            if isinstance(summary, bytes):
                summary = summary.decode("utf-8", "ignore")
            summary = str(summary).replace("\n", " ").strip()
            if summary.startswith("<") or summary.startswith("<?xml"):
                summary = "[卡片/消息]"

            out.append({
                "username": uname,
                "name": name,
                "is_group": is_group,
                "member_count": member_count,
                "watched": (uname in watched_ids) or (name in watched_names),
                "buffered": buf_counts.get(uname, 0),
                "unread": int(s.get("unread") or 0),
                "summary": summary[:80],
                "last_ts": int(s.get("last_time") or 0),
                "last_sender": str(s.get("last_sender") or ""),
            })

        # 确保已监听的群即便不在最近会话前 N 条也显示在列表中
        for gid, gname in self._targets:
            if gid not in seen:
                gi = group_info.get(gid)
                out.append({
                    "username": gid,
                    "name": gname,
                    "is_group": gid.endswith("@chatroom"),
                    "member_count": gi.get("member_count", 0) if gi else 0,
                    "watched": True,
                    "buffered": buf_counts.get(gid, 0),
                    "unread": 0,
                    "summary": "",
                    "last_ts": 0,
                    "last_sender": "",
                })
        return out

    def _find_cached_image(self, user: str, local_id: Any) -> str:
        if not local_id or not IMG_CACHE_DIR.is_dir():
            return ""
        prefix = f"{user}_{local_id}"
        for ext in (".jpg", ".png", ".jpeg", ".gif", ".webp", "_thumb.jpg"):
            cand = IMG_CACHE_DIR / f"{prefix}{ext}"
            if cand.is_file():
                return cand.name
        return ""

    def get_chat_messages(self, user: str, limit: int = 45, offset: int = 0) -> dict:
        if not self.db or not self.reader:
            raise RuntimeError("微信数据库尚未连接")
        is_group = user.endswith("@chatroom")
        chat_name = (self.db.group_id_to_name(user) if is_group else self.reader.nickname(user)) or user
        msgs = self.db.get_messages(user, limit=max(1, min(200, int(limit))), offset=max(0, int(offset)))
        has_more = len(msgs) >= limit
        msgs.reverse()  # 升序（旧 → 新），符合微信聊天视口
        self_wxid = self.db.wxid or ""
        recs = []
        for m in msgs:
            rec = self.reader.normalize(m, user, chat_name)
            sender_id = rec.get("sender_id") or ""
            rec["is_self"] = bool(sender_id and self_wxid and sender_id == self_wxid)
            if rec.get("type") == "图片":
                cached = self._find_cached_image(user, rec.get("local_id"))
                if cached:
                    rec["image_name"] = cached
                    rec["local_image_path"] = str(IMG_CACHE_DIR / cached)
            recs.append(rec)
        return {
            "username": user,
            "name": chat_name,
            "is_group": is_group,
            "has_more": has_more,
            "messages": recs,
        }

    def decrypt_chat_image(self, user: str, local_id: int, shard: str = "") -> str:
        if not self.md:
            raise RuntimeError("微信媒体解密器尚未就绪")
        p = try_decrypt_image(self.md, user, int(local_id), shard or None, wait_seconds=2.5)
        if not p or not os.path.isfile(p):
            raise RuntimeError("本地未找到该图片的缓存文件（可能未在微信中查看加载过）")
        return os.path.basename(p)

    def toggle_watch(self, username: str, name: str, watch: bool) -> dict:
        with self._cfg_lock:
            cur = list(self.cfg.get("groups") or [])
        target_label = name or username
        if watch:
            if username not in cur and target_label not in cur:
                cur.append(target_label)
        else:
            cur = [x for x in cur if x != username and x != target_label]
        return self.update_config({"groups": cur})

    def push_selected_messages(self, group_id: str, group_name: str, messages: list[dict]) -> dict:
        if not messages:
            raise RuntimeError("请先勾选至少一条消息")
        with self._cfg_lock:
            erp_url = self.cfg.get("erp_url", "")
            token = self.cfg.get("token", "")
        if not erp_url:
            raise RuntimeError("尚未配置目标服务器地址（erp_url）")

        # 补充解密选中的图片消息
        prepared = []
        img_n = 0
        for rec in messages:
            item = dict(rec)
            if item.get("type") == "图片" and not item.get("local_image_path") and self.md:
                cached = self._find_cached_image(group_id, item.get("local_id"))
                if cached:
                    item["local_image_path"] = str(IMG_CACHE_DIR / cached)
                elif item.get("local_id"):
                    p = try_decrypt_image(self.md, group_id, item.get("local_id"), item.get("shard"), wait_seconds=1.5)
                    if p:
                        item["local_image_path"] = p
            if item.get("local_image_path") and os.path.isfile(item["local_image_path"]):
                img_n += 1
            prepared.append(item)

        seqs = [str(r.get("seq") or "") for r in prepared if r.get("seq") is not None]
        batch = {
            "batch_key": f"manual:{group_id}:{seqs[0] if seqs else ''}:{seqs[-1] if seqs else ''}:{int(time.time())}",
            "group_id": group_id,
            "group_name": group_name or group_id,
            "messages": prepared,
        }
        self.log(f"[手动推送] 会话={batch['group_name']} 所选={len(prepared)} 条 / 图片={img_n} 张 -> {erp_url}")
        resp = post_batch(erp_url, token, batch)
        with self.queue._lock:
            self.queue.sent_batches += 1
            self.queue.sent_messages += len(prepared)
            self.queue.sent_images += img_n
            self.queue.last_push_time = time.strftime("%Y-%m-%d %H:%M:%S")
            self.queue.last_error = ""
        self.log(f"[手动推送成功] batch_id={resp.get('batch_id')} dup={resp.get('duplicate')}")
        self._emit_status()
        return {"messages": len(prepared), "images": img_n, "response": resp}

    def export_selected_messages(self, group_id: str, group_name: str, fmt: str, messages: list[dict]) -> dict:
        if not messages:
            raise RuntimeError("没有可导出的消息")
        fmt = fmt if fmt in ("md", "jsonl", "txt") else "md"
        title = group_name or group_id
        lines: list[str] = []
        if fmt == "jsonl":
            for r in messages:
                lines.append(json.dumps(r, ensure_ascii=False))
            content = "\n".join(lines) + "\n"
        elif fmt == "md":
            lines.append(f"# {title} 聊天记录\n")
            day = ""
            for r in messages:
                t = str(r.get("time") or "")
                d = t[:10]
                if d and d != day:
                    lines.append(f"\n## {d}\n")
                    day = d
                body = str(r.get("content") or "").replace("\n", " ")
                lines.append(f"- `{t[11:]}` **{r.get('sender', '')}**（{r.get('type', '文本')}）：{body}")
            content = "\n".join(lines) + "\n"
        else:
            for r in messages:
                lines.append(f"[{r.get('time', '')}] {r.get('sender', '')} ({r.get('type', '文本')}): {r.get('content', '')}")
            content = "\n".join(lines) + "\n"

        fname = f"{safe_name(title)}_{time.strftime('%Y%m%d_%H%M%S')}.{fmt}"
        out_path = EXPORT_DIR / fname
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        out_path.write_text(content, encoding="utf-8")
        self.log(f"[导出记录] {title} 共 {len(messages)} 条 -> {fname}")
        return {"filename": fname, "content": content, "saved_path": str(out_path)}

    def get_status(self) -> dict:
        with self._cfg_lock:
            debounce_s = float(self.cfg.get("debounce_seconds", 45.0))
            max_window_s = float(self.cfg.get("max_window_seconds", 120.0))
        now = time.monotonic()
        with self._buf_lock:
            bufs = []
            for gid, slot in self._buffers.items():
                rem_debounce = max(0, int(debounce_s - (now - slot["last_ts"])))
                rem_max = max(0, int(max_window_s - (now - slot["first_ts"])))
                bufs.append({
                    "group_id": gid,
                    "group_name": slot["group_name"],
                    "count": len(slot["messages"]),
                    "flush_in_seconds": min(rem_debounce, rem_max),
                    "last_preview": (slot["messages"][-1].get("content", "")[:60] if slot["messages"] else ""),
                })
        cache_files = 0
        cache_bytes = 0
        if IMG_CACHE_DIR.is_dir():
            for p in IMG_CACHE_DIR.iterdir():
                if p.is_file():
                    cache_files += 1
                    try:
                        cache_bytes += p.stat().st_size
                    except OSError:
                        pass
        perf = dict(self.db.perf_stats) if self.db else {}
        return {
            "db_state": self._db_state,
            "db_error": self._db_error,
            "account": self.db.account if self.db else "",
            "paused": self._paused,
            "listening": (self._db_state == "connected" and not self._paused and bool(self._targets)),
            "watched_count": len(self._targets),
            "watched_groups": [{"group_id": gid, "group_name": gname} for gid, gname in self._targets],
            "buffers": bufs,
            "queue_count": len(self.queue.snapshot()),
            "sent_batches": self.queue.sent_batches,
            "sent_messages": self.queue.sent_messages,
            "sent_images": self.queue.sent_images,
            "last_push_time": self.queue.last_push_time,
            "last_error": self.queue.last_error,
            "sync_running": self._sync_running,
            "cache_files": cache_files,
            "cache_mb": round(cache_bytes / (1024 * 1024), 2),
            "sse_clients": self.hub.client_count,
            "process": self.proc_mon.snapshot(),
            "perf": perf,
        }

    def _emit_status(self) -> None:
        self.hub.publish("status", self.get_status())

    def get_recent_messages(self) -> list[dict]:
        with self._ring_lock:
            return list(self._msg_ring)

    def get_recent_logs(self) -> list[dict]:
        with self._ring_lock:
            return list(self._log_ring)

    def test_recent(self, group: str, count: int = 10) -> dict:
        if not self.db or not self.reader or not self.md:
            raise RuntimeError("微信数据库尚未连接")
        with self._cfg_lock:
            erp_url = self.cfg.get("erp_url", "")
            token = self.cfg.get("token", "")
            target_name = group or ((self.cfg.get("groups") or [""])[0])
        if not target_name:
            raise RuntimeError("请先指定测试群名")
        gid = self.reader.resolve_group(target_name)
        gname = self.db.group_id_to_name(gid) or gid
        msgs = self.db.get_messages(gid, limit=max(1, min(50, int(count))))
        msgs.reverse()
        recs = []
        for m in msgs:
            rec = self.reader.normalize(m, gid, gname)
            if rec.get("type") == "图片":
                p = try_decrypt_image(self.md, gid, rec.get("local_id"), rec.get("shard"), wait_seconds=0.5)
                if p:
                    rec["local_image_path"] = p
            recs.append(rec)
        seqs = [str(r.get("seq") or "") for r in recs]
        batch = {
            "batch_key": f"test:{gid}:{seqs[0] if seqs else ''}:{seqs[-1] if seqs else ''}:{int(time.time())}",
            "group_id": gid,
            "group_name": gname,
            "messages": recs,
        }
        img_n = sum(1 for r in recs if r.get("local_image_path"))
        self.log(f"[测试推送] 群={gname} 消息={len(recs)} 图片={img_n} -> {erp_url}")
        resp = post_batch(erp_url, token, batch)
        self.log(f"[测试响应] {json.dumps(resp, ensure_ascii=False)}")
        return {"group_name": gname, "messages": len(recs), "images": img_n, "response": resp}

    def start_sync_since(self, since_str: str) -> None:
        if self._sync_running:
            raise RuntimeError("已有历史补推任务正在运行")
        if not self.db or not self.reader or not self.md:
            raise RuntimeError("微信数据库尚未连接")
        # 校验日期格式
        since_ts = int(time.mktime(time.strptime(since_str, "%Y-%m-%d")))

        def _worker() -> None:
            self._sync_running = True
            self._emit_status()
            try:
                with self._cfg_lock:
                    groups_cfg = list(self.cfg.get("groups") or [])
                    erp_url = self.cfg.get("erp_url", "")
                    token = self.cfg.get("token", "")
                total_batches = total_msgs = total_imgs = 0
                for gname_cfg in groups_cfg:
                    gid = self.reader.resolve_group(gname_cfg)
                    gname = self.db.group_id_to_name(gid) or gid
                    raw_msgs: list[dict] = []
                    offset = 0
                    while True:
                        page = self.db.get_messages(gid, limit=300, offset=offset)
                        if not page:
                            break
                        stop = False
                        for m in page:
                            if (m.get("create_time") or 0) < since_ts:
                                stop = True
                                break
                            raw_msgs.append(m)
                        offset += len(page)
                        if stop or len(page) < 300:
                            break
                    raw_msgs.reverse()
                    if not raw_msgs:
                        self.log(f"[补推] 群=[{gname}] 自 {since_str} 起无消息，跳过")
                        continue
                    recs = []
                    for m in raw_msgs:
                        rec = self.reader.normalize(m, gid, gname)
                        if rec.get("type") == "图片":
                            p = try_decrypt_image(self.md, gid, rec.get("local_id"), rec.get("shard"), wait_seconds=0.5)
                            if p:
                                rec["local_image_path"] = p
                        recs.append(rec)
                    chunks: list[list[dict]] = []
                    cur: list[dict] = []
                    cur_imgs = 0
                    prev_ts = 0
                    for r in recs:
                        ts = int(r.get("ts") or 0)
                        is_img = bool(r.get("local_image_path"))
                        if cur and (
                            (prev_ts and ts and (ts - prev_ts) > 1800)
                            or len(cur) >= 35
                            or (is_img and cur_imgs >= 5)
                        ):
                            chunks.append(cur)
                            cur = []
                            cur_imgs = 0
                        cur.append(r)
                        if is_img:
                            cur_imgs += 1
                        prev_ts = ts
                    if cur:
                        chunks.append(cur)
                    self.log(f"[补推] 群=[{gname}] 共 {len(recs)} 条消息，切分为 {len(chunks)} 批")
                    for idx, ch in enumerate(chunks, 1):
                        seqs = [str(r.get("seq") or "") for r in ch if r.get("seq") is not None]
                        img_n = sum(1 for r in ch if r.get("local_image_path"))
                        batch = {
                            "batch_key": f"sync:{since_str}:{gid}:{seqs[0] if seqs else idx}:{seqs[-1] if seqs else idx}:{len(ch)}",
                            "group_id": gid,
                            "group_name": gname,
                            "messages": ch,
                        }
                        resp = post_batch(erp_url, token, batch)
                        total_batches += 1
                        total_msgs += len(ch)
                        total_imgs += img_n
                        self.log(
                            f"  -> [{gname}] {idx}/{len(chunks)} 批 消息={len(ch)} 图片={img_n} "
                            f"batch_id={resp.get('batch_id')} dup={resp.get('duplicate')}"
                        )
                self.log(f"[补推完成] 合计 {total_batches} 批 / {total_msgs} 条消息 / {total_imgs} 张图片")
            except Exception as e:
                self.log(f"[补推失败] {e}", level="error")
            finally:
                self._sync_running = False
                self._emit_status()

        threading.Thread(target=_worker, name="bridge-sync", daemon=True).start()


# ---------------------------------------------------------------------------
# 轻量本地 HTTP + SSE 服务器（纯标准库，仅绑定 127.0.0.1）
# ---------------------------------------------------------------------------
def make_handler(service: BridgeService):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            # 静音 HTTP 访问日志，避免刷屏与 I/O 浪费
            pass

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_file(self, path: Path, content_type: str | None = None) -> None:
            if not path.is_file():
                self._send_json({"error": "Not found"}, status=404)
                return
            data = path.read_bytes()
            ctype = content_type or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2 * 1024 * 1024))
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                self._send_file(UI_DIR / "index.html", "text/html")
            elif path == "/style.css":
                self._send_file(UI_DIR / "style.css", "text/css")
            elif path == "/app.js":
                self._send_file(UI_DIR / "app.js", "application/javascript")
            elif path == "/api/status":
                self._send_json(service.get_status())
            elif path == "/api/config":
                with service._cfg_lock:
                    self._send_json(dict(service.cfg))
            elif path == "/api/groups":
                self._send_json({"groups": service.get_groups()})
            elif path == "/api/sessions":
                qs = urllib.parse.parse_qs(parsed.query)
                limit = int((qs.get("limit") or ["160"])[0])
                self._send_json({"sessions": service.get_sessions(limit=limit)})
            elif path == "/api/chat/messages":
                qs = urllib.parse.parse_qs(parsed.query)
                user = (qs.get("user") or [""])[0]
                if not user:
                    self._send_json({"ok": False, "error": "缺少 user 参数"}, status=400)
                    return
                limit = int((qs.get("limit") or ["45"])[0])
                offset = int((qs.get("offset") or ["0"])[0])
                try:
                    self._send_json(service.get_chat_messages(user, limit=limit, offset=offset))
                except Exception as e:
                    self._send_json({"ok": False, "error": str(e)}, status=400)
            elif path == "/api/messages":
                self._send_json({"messages": service.get_recent_messages()})
            elif path == "/api/logs":
                self._send_json({"logs": service.get_recent_logs()})
            elif path == "/api/queue":
                self._send_json({"items": service.queue.snapshot()})
            elif path.startswith("/api/image/"):
                fname = urllib.parse.unquote(path[len("/api/image/"):])
                if "/" in fname or "\\" in fname or ".." in fname or not fname:
                    self._send_json({"error": "Invalid filename"}, status=400)
                    return
                self._send_file(IMG_CACHE_DIR / fname)
            elif path == "/api/events":
                self._handle_sse()
            else:
                self._send_json({"error": "Not found"}, status=404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
                if path == "/api/config":
                    updated = service.update_config(body)
                    self._send_json({"ok": True, "config": updated})
                elif path == "/api/control/pause":
                    service.pause()
                    self._send_json({"ok": True})
                elif path == "/api/control/resume":
                    service.resume()
                    self._send_json({"ok": True})
                elif path == "/api/control/reconnect":
                    threading.Thread(target=service.connect_wechat, daemon=True).start()
                    self._send_json({"ok": True})
                elif path == "/api/control/flush":
                    n = service.flush_all()
                    self._send_json({"ok": True, "flushed": n})
                elif path == "/api/queue/retry":
                    service.queue.trigger_retry()
                    self._send_json({"ok": True})
                elif path == "/api/actions/test-recent":
                    res = service.test_recent(body.get("group", ""), int(body.get("count", 10)))
                    self._send_json({"ok": True, **res})
                elif path == "/api/actions/sync-since":
                    since = str(body.get("since") or "").strip()
                    if not since:
                        self._send_json({"ok": False, "error": "缺少 since 日期 (YYYY-MM-DD)"}, status=400)
                        return
                    service.start_sync_since(since)
                    self._send_json({"ok": True})
                elif path == "/api/actions/prune-cache":
                    days = body.get("days")
                    res = service.prune_image_cache(days=float(days) if days is not None else None)
                    self._send_json({"ok": True, **res})
                elif path == "/api/groups/toggle":
                    updated = service.toggle_watch(
                        str(body.get("username") or ""),
                        str(body.get("name") or ""),
                        bool(body.get("watch")),
                    )
                    self._send_json({"ok": True, "config": updated})
                elif path == "/api/chat/decrypt-image":
                    img_name = service.decrypt_chat_image(
                        str(body.get("user") or ""),
                        int(body.get("local_id") or 0),
                        str(body.get("shard") or ""),
                    )
                    self._send_json({"ok": True, "image_name": img_name})
                elif path == "/api/chat/push-selected":
                    res = service.push_selected_messages(
                        str(body.get("group_id") or ""),
                        str(body.get("group_name") or ""),
                        list(body.get("messages") or []),
                    )
                    self._send_json({"ok": True, **res})
                elif path == "/api/chat/export":
                    res = service.export_selected_messages(
                        str(body.get("group_id") or ""),
                        str(body.get("group_name") or ""),
                        str(body.get("format") or "md"),
                        list(body.get("messages") or []),
                    )
                    self._send_json({"ok": True, **res})
                else:
                    self._send_json({"error": "Not found"}, status=404)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path.startswith("/api/queue/"):
                key = urllib.parse.unquote(path[len("/api/queue/"):])
                ok = service.queue.remove(key)
                self._send_json({"ok": ok})
            else:
                self._send_json({"error": "Not found"}, status=404)

        def _handle_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = service.hub.subscribe()
            try:
                # 首次连接推送当前状态快照
                init = f"event: status\ndata: {json.dumps(service.get_status(), ensure_ascii=False)}\n\n".encode("utf-8")
                self.wfile.write(init)
                self.wfile.flush()
                while not service._stop.is_set():
                    try:
                        chunk = q.get(timeout=5.0)
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except queue.Empty:
                        # 心跳同时附带轻量状态更新（资源占用/倒计时）
                        hb = f"event: status\ndata: {json.dumps(service.get_status(), ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(hb)
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                service.hub.unsubscribe(q)

    return Handler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_daemon(config_path: Path = DEFAULT_CONFIG, port: int | None = None) -> tuple[BridgeService, ReusableThreadingHTTPServer, int]:
    service = BridgeService(config_path=config_path)
    bind_port = int(port or service.cfg.get("api_port") or DEFAULT_PORT)
    server = ReusableThreadingHTTPServer(("127.0.0.1", bind_port), make_handler(service))
    service.start()
    threading.Thread(target=server.serve_forever, name="bridge-http", daemon=True).start()
    service.log(f"本地控制台服务已就绪：http://127.0.0.1:{bind_port}")
    return service, server, bind_port


def is_port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> None:
    ap = argparse.ArgumentParser(description="微信群聊监听守护进程 + 本地 Web 控制台")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="配置文件路径（默认 erp_bridge.json）")
    ap.add_argument("--port", type=int, default=0, help="本地控制台端口（默认读取配置或 18765）")
    args = ap.parse_args()

    service, server, port = start_daemon(Path(args.config), args.port or None)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        service.stop()


if __name__ == "__main__":
    main()
