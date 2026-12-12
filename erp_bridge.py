# -*- coding: utf-8 -*-
"""erp_bridge.py —— wxrelay 微信 4.x 群聊监听 + 图片自动解密 + 聚合窗口推送模块。

功能：
1. 复用 engine.WeChatDB / Listener 每 3 秒轮询目标微信群（只读，不注入微信），
   水位持久化，重启不重复推，同时继续追加写入 exports/<群名>_live.jsonl。
2. 收到图片消息时，自动用 engine.media.MediaDownloader 解密本地微信 .dat 图片为 jpg/png。
3. 聚合窗口（默认静默 45 秒或最长 120 秒）：把同一轮连续发送的文字 + 图片打包，
   通过 HTTP POST (multipart/form-data + X-Wechat-Token) 推给阿里云 ERP `/api/wechat/ingest`。
4. 断网自动排队重试（持久化到 exports/bridge_queue.json），配合服务端 batch_key 幂等去重，
   确保不漏单、不重复建待办。

用法：
    # 常驻监听并推送（读取同目录 erp_bridge.json）
    python erp_bridge.py

    # 抽样推送最近 N 条历史消息做端到端联调测试
    python erp_bridge.py --test-recent 12
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass

from engine import Listener, WeChatDB
from engine.media import MediaDownloader
from wxreader import ChatReader, safe_name

EXPORT_DIR = HERE / "exports"
IMG_CACHE_DIR = EXPORT_DIR / "img_cache"
QUEUE_FILE = EXPORT_DIR / "bridge_queue.json"
DEFAULT_CONFIG = HERE / "erp_bridge.json"


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_config(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"找不到配置文件：{path}")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _encode_multipart(fields: dict[str, str], files: list[tuple[str, str, bytes]]) -> tuple[bytes, str]:
    """纯标准库构造 multipart/form-data 请求体，零第三方依赖。"""
    boundary = f"----WXRelay{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(v).encode("utf-8"))
        chunks.append(b"\r\n")
    for field_name, filename, data in files:
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {ctype}\r\n\r\n".encode("utf-8"))
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def post_batch(erp_url: str, token: str, batch: dict, timeout: int = 30) -> dict:
    """推送一个聚合批次到阿里云 ERP /api/wechat/ingest。"""
    files: list[tuple[str, str, bytes]] = []
    clean_msgs: list[dict] = []
    for m in batch.get("messages") or []:
        mc = {
            "seq": m.get("seq"),
            "local_id": m.get("local_id"),
            "time": m.get("time") or "",
            "sender": m.get("sender") or "",
            "type": m.get("type") or "文本",
            "content": m.get("content") or "",
        }
        img_path = m.get("local_image_path") or ""
        if img_path and os.path.isfile(img_path):
            fname = os.path.basename(img_path)
            try:
                raw = Path(img_path).read_bytes()
                if raw:
                    files.append(("files", fname, raw))
                    mc["image_file"] = fname
            except OSError as e:
                log(f"  [WARN] 读取图片失败 {img_path}: {e}")
        clean_msgs.append(mc)

    payload_obj = {
        "batch_key": batch["batch_key"],
        "group_id": batch["group_id"],
        "group_name": batch["group_name"],
        "messages": clean_msgs,
    }
    body, ctype = _encode_multipart(
        {"payload": json.dumps(payload_obj, ensure_ascii=False)},
        files,
    )
    req = urllib.request.Request(
        erp_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": ctype,
            "X-Wechat-Token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            txt = resp.read().decode("utf-8", "replace")
            return json.loads(txt) if txt.strip() else {"ok": True}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e


def try_decrypt_image(
    md: MediaDownloader,
    gid: str,
    local_id: int | None,
    shard: str | None,
    wait_seconds: float = 4.0,
) -> str:
    """尝试解密群图片消息；新消息落地可能慢 1~3 秒，做一次短重试。"""
    if not local_id:
        return ""
    IMG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    last_path = ""
    while True:
        try:
            p = md.download_image(gid, int(local_id), save_dir=str(IMG_CACHE_DIR), shard=shard or None)
            if p and os.path.isfile(p):
                last_path = p
                # 非缩略图直接返回；若是缩略图且还没超时，等 1.5s 再试一次看原图/中图是否落盘
                if not p.endswith("_thumb.jpg") or time.monotonic() >= deadline:
                    return p
        except Exception as e:
            log(f"  [图片解密异常] local_id={local_id}: {e}")
        if time.monotonic() >= deadline:
            return last_path
        time.sleep(1.5)


class BatchQueue:
    """持久化待发送队列 + 后台重试线程。"""

    def __init__(self, erp_url: str, token: str):
        self.erp_url = erp_url
        self.token = token
        self._lock = threading.Lock()
        self._items: list[dict] = self._load()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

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
        with self._lock:
            self._items.append(batch)
            self._save()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        backoff = 5
        while not self._stop.is_set():
            item = None
            with self._lock:
                if self._items:
                    item = self._items[0]
            if not item:
                self._stop.wait(2.0)
                continue
            try:
                resp = post_batch(self.erp_url, self.token, item)
                log(
                    f"[推送成功] 群={item['group_name']} 条数={len(item['messages'])} "
                    f"batch_id={resp.get('batch_id')} dup={resp.get('duplicate')}"
                )
                with self._lock:
                    if self._items and self._items[0].get("batch_key") == item.get("batch_key"):
                        self._items.pop(0)
                        self._save()
                backoff = 5
            except Exception as e:
                log(f"[推送失败，{backoff}s 后重试] {e}")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 120)


def run_test_recent(cfg: dict, count: int) -> None:
    db = WeChatDB()
    reader = ChatReader(db)
    md = MediaDownloader(db, save_dir=str(IMG_CACHE_DIR), image_key_scan_timeout=8.0)

    groups_cfg = cfg.get("groups") or []
    if not groups_cfg:
        raise SystemExit("配置文件中未指定监听群（groups 为空）")
    gname_cfg = groups_cfg[0]
    gid = reader.resolve_group(gname_cfg)
    gname = db.group_id_to_name(gid) or gid
    msgs = db.get_messages(gid, limit=count)
    msgs.reverse()

    recs = []
    for m in msgs:
        rec = reader.normalize(m, gid, gname)
        if rec.get("type") == "图片":
            p = try_decrypt_image(md, gid, rec.get("local_id"), rec.get("shard"), wait_seconds=0.5)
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
    log(f"[测试推送] 群={gname} 消息={len(recs)} 解密图片={img_n} -> {cfg['erp_url']}")
    resp = post_batch(cfg["erp_url"], cfg["token"], batch)
    log(f"[测试响应] {json.dumps(resp, ensure_ascii=False)}")


def run_watch(cfg: dict) -> None:
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    IMG_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    db = WeChatDB()
    reader = ChatReader(db)
    md = MediaDownloader(db, save_dir=str(IMG_CACHE_DIR), image_key_scan_timeout=8.0)

    groups_cfg = cfg.get("groups") or []
    if not groups_cfg:
        raise SystemExit("配置文件中未指定监听群（groups 为空）")
    targets: list[tuple[str, str]] = []
    for name in groups_cfg:
        gid = reader.resolve_group(name)
        gname = db.group_id_to_name(gid) or gid
        targets.append((gid, gname))

    live_fhs: dict[str, object] = {}
    for gid, gname in targets:
        live_path = EXPORT_DIR / f"{safe_name(gname)}_live.jsonl"
        live_fhs[gid] = open(live_path, "a", encoding="utf-8")

    debounce_s = float(cfg.get("debounce_seconds", 45.0))
    max_window_s = float(cfg.get("max_window_seconds", 120.0))
    img_wait_s = float(cfg.get("image_wait_seconds", 4.0))
    interval_s = float(cfg.get("interval", 3.0))

    queue = BatchQueue(cfg["erp_url"], cfg["token"])
    queue.start()

    buf_lock = threading.Lock()
    # gid -> {"group_name": str, "first_ts": float, "last_ts": float, "messages": list[dict]}
    buffers: dict[str, dict] = {}

    def flush_group(gid: str) -> None:
        with buf_lock:
            b = buffers.pop(gid, None)
        if not b or not b["messages"]:
            return
        msgs = b["messages"]
        # 推之前把图片解密落盘（在 flush 阶段解密，给足微信缓存落地时间！）
        img_ok = 0
        for rec in msgs:
            if rec.get("type") == "图片" and not rec.get("local_image_path"):
                p = try_decrypt_image(md, gid, rec.get("local_id"), rec.get("shard"), wait_seconds=img_wait_s)
                if p:
                    rec["local_image_path"] = p
                    img_ok += 1
        seqs = [str(r.get("seq") or "") for r in msgs if r.get("seq") is not None]
        batch_key = f"{gid}:{seqs[0] if seqs else ''}:{seqs[-1] if seqs else ''}:{len(msgs)}"
        batch = {
            "batch_key": batch_key,
            "group_id": gid,
            "group_name": b["group_name"],
            "messages": msgs,
        }
        log(f"[聚合封包] 群={b['group_name']} 消息={len(msgs)} 解密图片={img_ok}，加入推送队列")
        queue.enqueue(batch)

    def on_msg(m: dict, _listener) -> None:
        gid = m.get("username") or ""
        gname = db.group_id_to_name(gid) or gid
        rec = reader.normalize(m, gid, gname)
        line = json.dumps(rec, ensure_ascii=False)
        now = time.monotonic()
        with buf_lock:
            fh = live_fhs.get(gid)
            if fh:
                fh.write(line + "\n")
                fh.flush()
            slot = buffers.get(gid)
            if not slot:
                slot = {"group_name": gname, "first_ts": now, "last_ts": now, "messages": []}
                buffers[gid] = slot
            slot["last_ts"] = now
            slot["messages"].append(rec)
        preview = str(rec["content"])[:80].replace("\n", " ")
        log(f"[新消息] {gname} | {rec['sender']} ({rec['type']}): {preview}")

    listener = Listener(db, interval=interval_s)
    for gid, gname in targets:
        listener.add_listener(gid, on_msg)
        log(f"开始监听群：[{gname}] ({gid}) -> {EXPORT_DIR / (safe_name(gname) + '_live.jsonl')}")
    log(f"远端接收地址：{cfg['erp_url']}（聚合静默 {debounce_s:.0f}s / 最长 {max_window_s:.0f}s）")

    listener.start()
    try:
        while True:
            time.sleep(1.0)
            now = time.monotonic()
            due_gids: list[str] = []
            with buf_lock:
                for gid, slot in list(buffers.items()):
                    if (now - slot["last_ts"] >= debounce_s) or (now - slot["first_ts"] >= max_window_s):
                        due_gids.append(gid)
            for gid in due_gids:
                flush_group(gid)
    except KeyboardInterrupt:
        log("收到退出信号，冲刷剩余缓冲…")
        for gid in list(buffers.keys()):
            flush_group(gid)
    finally:
        listener.stop()
        listener.save_watermark(force=True)
        queue.stop()
        for fh in live_fhs.values():
            try:
                fh.close()
            except Exception:
                pass
        log("已停止。")


def run_sync_since(cfg: dict, since_str: str, gap_minutes: float = 30.0) -> None:
    """按日期补推各群从 since_str (YYYY-MM-DD) 至今的历史消息（按会话静默间隔/图片上限自动切批）。"""
    since_ts = int(time.mktime(time.strptime(since_str, "%Y-%m-%d")))
    db = WeChatDB()
    reader = ChatReader(db)
    md = MediaDownloader(db, save_dir=str(IMG_CACHE_DIR), image_key_scan_timeout=8.0)

    groups_cfg = cfg.get("groups") or []
    if not groups_cfg:
        raise SystemExit("配置文件中未指定监听群（groups 为空）")
    total_batches = 0
    total_msgs = 0
    total_imgs = 0

    for gname_cfg in groups_cfg:
        gid = reader.resolve_group(gname_cfg)
        gname = db.group_id_to_name(gid) or gid

        # 分页拉取自 since_ts 起的全部消息
        raw_msgs: list[dict] = []
        offset = 0
        while True:
            page = db.get_messages(gid, limit=300, offset=offset)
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
        raw_msgs.reverse()  # 升序（旧→新）

        if not raw_msgs:
            log(f"[补推] 群=[{gname}] 自 {since_str} 起无消息，跳过")
            continue

        recs = []
        for m in raw_msgs:
            rec = reader.normalize(m, gid, gname)
            if rec.get("type") == "图片":
                p = try_decrypt_image(md, gid, rec.get("local_id"), rec.get("shard"), wait_seconds=0.5)
                if p:
                    rec["local_image_path"] = p
            recs.append(rec)

        # 按会话时间间隔（默认 30 分钟）或单批最多 5 张图 / 35 条消息切分
        chunks: list[list[dict]] = []
        cur: list[dict] = []
        cur_imgs = 0
        prev_ts = 0
        for r in recs:
            ts = int(r.get("ts") or 0)
            is_img = bool(r.get("local_image_path"))
            need_split = False
            if cur:
                if prev_ts and ts and (ts - prev_ts) > gap_minutes * 60:
                    need_split = True
                elif len(cur) >= 35:
                    need_split = True
                elif is_img and cur_imgs >= 5:
                    need_split = True
            if need_split:
                chunks.append(cur)
                cur = []
                cur_imgs = 0
            cur.append(r)
            if is_img:
                cur_imgs += 1
            prev_ts = ts
        if cur:
            chunks.append(cur)

        log(f"[补推] 群=[{gname}] 共 {len(recs)} 条消息（解密图片 {sum(1 for r in recs if r.get('local_image_path'))} 张），切分为 {len(chunks)} 批")
        for idx, ch in enumerate(chunks, 1):
            seqs = [str(r.get("seq") or "") for r in ch if r.get("seq") is not None]
            img_n = sum(1 for r in ch if r.get("local_image_path"))
            batch = {
                "batch_key": f"sync:{since_str}:{gid}:{seqs[0] if seqs else idx}:{seqs[-1] if seqs else idx}:{len(ch)}",
                "group_id": gid,
                "group_name": gname,
                "messages": ch,
            }
            resp = post_batch(cfg["erp_url"], cfg["token"], batch)
            total_batches += 1
            total_msgs += len(ch)
            total_imgs += img_n
            log(
                f"  -> 第 {idx}/{len(chunks)} 批 ({ch[0]['time']} ~ {ch[-1]['time']}) "
                f"消息={len(ch)} 图片={img_n} batch_id={resp.get('batch_id')} dup={resp.get('duplicate')}"
            )

    log(f"[补推完成] 合计推送 {total_batches} 批 / {total_msgs} 条消息 / {total_imgs} 张图片")


def main() -> None:
    ap = argparse.ArgumentParser(description="微信群聊监听 + 图片解密 + 阿里云 ERP 推送桥接")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="配置文件路径（默认 erp_bridge.json）")
    ap.add_argument("--test-recent", type=int, default=0, help="抽样推送最近 N 条历史消息做联调测试")
    ap.add_argument("--sync-since", default="", help="补推所有配置群自指定日期起的历史消息（YYYY-MM-DD）")
    args = ap.parse_args()

    cfg = load_config(Path(args.config))
    if args.sync_since:
        run_sync_since(cfg, args.sync_since)
    elif args.test_recent > 0:
        run_test_recent(cfg, args.test_recent)
    else:
        run_watch(cfg)


if __name__ == "__main__":
    main()
