# -*- coding: utf-8 -*-
"""冒烟测试：密钥提取 → 解密 → 列群 → 读最新群消息。"""
import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass

from engine import WeChatDB

t0 = time.time()
db = WeChatDB()
print("账号目录:", db.account)
print("wxid:", db.wxid)
print("密钥加载耗时: %.1fs" % (time.time() - t0))

groups = db.get_groups()
print("群聊数量:", len(groups))
for g in groups[:20]:
    print("  %-30s %-34s 成员%d" % (g["name"][:28], g["username"], g["member_count"]))

if groups:
    g = groups[0]
    msgs = db.get_messages(g["username"], limit=5)
    print("\n群 [%s] 最新 %d 条:" % (g["name"], len(msgs)))
    for m in msgs:
        print(" ", m["sort_seq"], m["type"], m["sender_username"],
              str(m["content"])[:60].replace("\n", " "))