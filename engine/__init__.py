# -*- coding: utf-8 -*-
"""wxreader 引擎层。

wxdb.py  vendored 自 wechatauto-replica 1.3.0.3 的 db.py（Apache-2.0，
         见 LICENSE-APACHE-2.0），仅修改 logger 导入为本地垫片。
         功能：微信 4.x 进程内存只读密钥提取 + SQLCipher4 解密 + WAL 合并。
"""
from .wxdb import WeChatDB, Listener

__all__ = ["WeChatDB", "Listener"]