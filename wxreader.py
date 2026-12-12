# -*- coding: utf-8 -*-
"""wxreader —— 微信 4.x 群聊本地共读器（只读，不注入、不改微信任何文件）。

用法：
    python wxreader.py groups                          列出所有群
    python wxreader.py tail <群名> [--limit 20]        控制台看最新消息
    python wxreader.py export <群名> [--limit 500 | --all]
        [--since 2026-12-01] [--format jsonl|md|txt] [--out 路径]
    python wxreader.py watch <群名> [<群名2> ...] [--interval 3]
        [--out 路径.jsonl]                             增量监听，新消息追加 JSONL
    python wxreader.py watch --all [--interval 3]      监听所有会话

导出的 JSONL/Markdown 可直接交给 AI 处理；watch 的水位持久化在
%TEMP%\\wechatauto_db\\<账号>\\listener_watermark.json，重启不重复推送。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass

from engine import WeChatDB, Listener

HERE = os.path.dirname(os.path.abspath(__file__))
EXPORT_DIR = os.path.join(HERE, "exports")

# 群文本消息前缀 "wxid_xxx:\n内容"（4.x 发送者藏在前缀里，含自定义微信号）
_PREFIX_RE = re.compile(r"^([0-9a-zA-Z_\-]{4,64}):\s*\n?")


def _summarize_xml(text: str, mtype: str) -> str:
    """把卡片/系统消息 XML 压成一行可读文本（供 AI 处理）。"""
    t = text.lstrip("\ufeff \t\r\n")
    if not (t.startswith("<?xml") or t.startswith("<msg") or t.startswith("<sysmsg")):
        return text

    def tag(name):
        m = re.search(r"<%s>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</%s>" % (name, name), t, re.S)
        return " ".join(m.group(1).split()) if m else ""

    if "<sysmsg" in t:
        kind = re.search(r'<sysmsg[^>]*type="([^"]+)"', t)
        body = tag("content") or tag("title")
        label = {"revokemsg": "撤回", "pat": "拍一拍"}.get(
            kind.group(1) if kind else "", kind.group(1) if kind else "系统")
        return "[%s] %s" % (label, body) if body else "[%s]" % label
    if "<appmsg" in t:
        title, des, url = tag("title"), tag("des"), tag("url")
        parts = [p for p in (title, des) if p]
        out = " / ".join(parts) if parts else "[%s]" % mtype
        if url and url.startswith("http"):
            out += " " + url
        return out
    if "<emoji" in t:
        return "[动画表情]"
    if "<voip" in t or "<voipmt" in t:
        return "[音视频通话]"
    body = tag("title") or tag("content")
    return body or text


def fmt_time(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
    except (TypeError, ValueError):
        return str(ts)


def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", name)[:40] or "group"


class ChatReader:
    """在引擎之上做：群定位、发送者昵称解析、前缀剥离、记录规范化。"""

    def __init__(self, db: WeChatDB):
        self.db = db
        self._nick_cache: dict = {}
        self._member_maps: dict = {}

    def resolve_group(self, name_or_id: str) -> str:
        if name_or_id.endswith("@chatroom"):
            return name_or_id
        gid = self.db.group_name_to_id(name_or_id)
        if not gid:
            raise SystemExit("未找到群：%r（用 groups 命令查看群名）" % name_or_id)
        return gid

    def member_map(self, gid: str) -> dict:
        if gid not in self._member_maps:
            try:
                ms = self.db.get_group_members(gid)
            except Exception:
                ms = []
            self._member_maps[gid] = {
                m["username"]: (m.get("remark") or m.get("nick_name") or m["username"])
                for m in ms
            }
        return self._member_maps[gid]

    def nickname(self, wxid: str, gid: str = "") -> str:
        if not wxid:
            return ""
        if gid:
            nm = self.member_map(gid).get(wxid)
            if nm:
                return nm
        if wxid not in self._nick_cache:
            try:
                self._nick_cache[wxid] = self.db.get_nickname(wxid) or wxid
            except Exception:
                self._nick_cache[wxid] = wxid
        return self._nick_cache[wxid]

    def normalize(self, m: dict, gid: str, gname: str) -> dict:
        content = m.get("content") or ""
        mtype = m.get("type") or ""
        sender_wxid = m.get("sender_username") or ""
        if isinstance(content, str):
            mm = _PREFIX_RE.match(content)
            if mm:
                prefix_wxid = mm.group(1)
                # 前缀须是已知成员/已解析发送者/wxid_ 形态才剥离，避免误伤普通文本
                if (prefix_wxid == sender_wxid
                        or prefix_wxid in self.member_map(gid)
                        or prefix_wxid.startswith("wxid_")):
                    content = content[mm.end():]
                    if not sender_wxid:
                        sender_wxid = prefix_wxid
            content = _summarize_xml(content, mtype)
        if mtype == "系统消息":
            sender = "系统"
        else:
            sender = self.nickname(sender_wxid, gid) or (
                "成员#%s" % m.get("sender_id") if m.get("sender_id") else "未知")
        return {
            "group": gname,
            "group_id": gid,
            "seq": m.get("sort_seq"),
            "local_id": m.get("local_id"),
            "shard": m.get("shard", ""),
            "ts": m.get("create_time"),
            "time": fmt_time(m.get("create_time")),
            "type": m.get("type"),
            "sender_id": sender_wxid,
            "sender": sender,
            "content": content,
        }


def cmd_groups(db: WeChatDB, args):
    groups = db.get_groups()
    groups.sort(key=lambda g: -g["member_count"])
    print("共 %d 个群（按成员数倒序）：" % len(groups))
    for g in groups:
        print("  %-36s %-34s 成员%d" % (g["name"][:34], g["username"], g["member_count"]))
    if args.json:
        os.makedirs(EXPORT_DIR, exist_ok=True)
        p = os.path.join(EXPORT_DIR, "groups.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump([{k: g[k] for k in ("name", "username", "owner", "member_count")}
                       for g in groups], f, ensure_ascii=False, indent=1)
        print("已写入:", p)


def cmd_tail(db: WeChatDB, args):
    r = ChatReader(db)
    gid = r.resolve_group(args.group)
    gname = db.group_id_to_name(gid) or gid
    msgs = db.get_messages(gid, limit=args.limit)
    print("群 [%s] 最新 %d 条：" % (gname, len(msgs)))
    for m in reversed(msgs):
        rec = r.normalize(m, gid, gname)
        print("[%s] %s (%s): %s" % (
            rec["time"], rec["sender"], rec["type"],
            str(rec["content"])[:120].replace("\n", " ")))


def _write_records(records: list, fmt: str, out: str, gname: str):
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        if fmt == "jsonl":
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        elif fmt == "md":
            f.write("# %s 聊天记录\n\n" % gname)
            day = ""
            for rec in records:
                d = rec["time"][:10]
                if d != day:
                    f.write("\n## %s\n\n" % d)
                    day = d
                text = str(rec["content"]).replace("\n", " ")
                f.write("- `%s` **%s**（%s）：%s\n" % (
                    rec["time"][11:], rec["sender"], rec["type"], text))
        else:  # txt
            for rec in records:
                f.write("[%s] %s (%s): %s\n" % (
                    rec["time"], rec["sender"], rec["type"], rec["content"]))


def cmd_export(db: WeChatDB, args):
    r = ChatReader(db)
    gid = r.resolve_group(args.group)
    gname = db.group_id_to_name(gid) or gid
    since_ts = 0
    if args.since:
        since_ts = int(time.mktime(time.strptime(args.since, "%Y-%m-%d")))

    records, offset, batch = [], 0, 500
    total = args.limit if (args.limit and not args.all) else 0
    while True:
        want = batch if (args.all or not total) else min(batch, total - len(records))
        if want <= 0:
            break
        msgs = db.get_messages(gid, limit=want, offset=offset)
        if not msgs:
            break
        stop = False
        for m in msgs:  # 降序（新→旧）
            if since_ts and (m.get("create_time") or 0) < since_ts:
                stop = True
                break
            records.append(r.normalize(m, gid, gname))
        offset += len(msgs)
        if stop or len(msgs) < want or (total and len(records) >= total):
            break
    records.reverse()  # 升序（旧→新），适合喂给 AI

    if not records:
        print("该群在本地库中没有可导出的消息（可能未漫游/未在本机收过）。")
        return
    ext = {"jsonl": "jsonl", "md": "md", "txt": "txt"}[args.format]
    out = args.out or os.path.join(
        EXPORT_DIR, "%s_%s.%s" % (safe_name(gname), time.strftime("%Y%m%d_%H%M%S"), ext))
    _write_records(records, args.format, out, gname)
    print("群 [%s] 导出 %d 条（%s ~ %s）" % (
        gname, len(records), records[0]["time"], records[-1]["time"]))
    print("已写入:", out)


def cmd_watch(db: WeChatDB, args):
    r = ChatReader(db)
    os.makedirs(EXPORT_DIR, exist_ok=True)
    lock = threading.Lock()

    if args.all:
        targets = []  # add_all 模式
        out = args.out or os.path.join(EXPORT_DIR, "all_live.jsonl")
    else:
        targets = []
        for name in args.groups:
            gid = r.resolve_group(name)
            targets.append((gid, db.group_id_to_name(gid) or gid))
        out = args.out or os.path.join(
            EXPORT_DIR, "%s_live.jsonl" % safe_name(targets[0][1]))

    fh = open(out, "a", encoding="utf-8")

    def on_msg(m: dict, listener):
        gid = m.get("username") or ""
        if gid.endswith("@chatroom"):
            gname = db.group_id_to_name(gid) or gid
        else:
            gname = r.nickname(gid) or gid
        rec = r.normalize(m, gid, gname)
        line = json.dumps(rec, ensure_ascii=False)
        with lock:
            fh.write(line + "\n")
            fh.flush()
            print("[%s] %s | %s (%s): %s" % (
                rec["time"], gname[:16], rec["sender"], rec["type"],
                str(rec["content"])[:100].replace("\n", " ")))

    listener = Listener(db, interval=args.interval)
    if args.all:
        listener.add_all(on_msg)
        print("监听所有会话（含新会话），间隔 %.1fs" % args.interval)
    else:
        for gid, gname in targets:
            listener.add_listener(gid, on_msg)
            print("监听群 [%s]" % gname)
    print("新消息追加到:", out)
    print("Ctrl+C 停止；水位已持久化，重启不重复推送。")
    listener.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        listener.stop()
        listener.save_watermark(force=True)
        fh.close()
        print("已停止。")


def main():
    ap = argparse.ArgumentParser(description="微信 4.x 群聊本地共读器（只读）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("groups", help="列出所有群")
    p.add_argument("--json", action="store_true", help="同时写 exports/groups.json")

    p = sub.add_parser("tail", help="控制台看某群最新消息")
    p.add_argument("group")
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("export", help="导出群聊天记录（供 AI 处理）")
    p.add_argument("group")
    p.add_argument("--limit", type=int, default=500, help="最新 N 条（默认 500）")
    p.add_argument("--all", action="store_true", help="全量导出（忽略 --limit）")
    p.add_argument("--since", help="只导出该日期起（YYYY-MM-DD）")
    p.add_argument("--format", choices=["jsonl", "md", "txt"], default="jsonl")
    p.add_argument("--out", help="输出文件路径")

    p = sub.add_parser("watch", help="增量监听新消息，追加 JSONL")
    p.add_argument("groups", nargs="*")
    p.add_argument("--all", action="store_true", help="监听所有会话")
    p.add_argument("--interval", type=float, default=3.0)
    p.add_argument("--out", help="输出 JSONL 路径")

    args = ap.parse_args()
    if args.cmd == "watch" and not args.all and not args.groups:
        ap.error("watch 需要至少一个群名，或用 --all")

    db = WeChatDB()
    {"groups": cmd_groups, "tail": cmd_tail,
     "export": cmd_export, "watch": cmd_watch}[args.cmd](db, args)


if __name__ == "__main__":
    main()