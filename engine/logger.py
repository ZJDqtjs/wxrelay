# -*- coding: utf-8 -*-
"""wxreader 引擎日志垫片：替代原 wechatauto.logger（去掉 colorama/param 依赖）。"""
import logging
import sys

_logger = logging.getLogger("wxreader.engine")
if not _logger.handlers:
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter("[engine] %(levelname)s %(message)s"))
    _logger.addHandler(_h)
    _logger.setLevel(logging.INFO)


class _WxLog:
    def debug(self, msg, *a):
        _logger.debug(msg, *a)

    def info(self, msg, *a):
        _logger.info(msg, *a)

    def warning(self, msg, *a):
        _logger.warning(msg, *a)

    def error(self, msg, *a):
        _logger.error(msg, *a)


wxlog = _WxLog()