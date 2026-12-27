"""仅在命令行入口配置输出，不改变导入核心模块的进程。"""

import sys


def prepare_console():
    # Windows 重定向日志可能使用 GBK。保留原编码，只转义无法显示的字符。
    if getattr(sys.stdout, "errors", None) == "strict" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
