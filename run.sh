#!/usr/bin/env bash
# 使用仓库内的虚拟环境，支持从其他目录启动。
set -e
cd "$(dirname "$0")"

case "$OSTYPE" in
    msys*|cygwin*) bootstrap=python; interpreter=venv/Scripts/python.exe ;;
    *) bootstrap=python3; interpreter=venv/bin/python ;;
esac

if [[ ! -x "$interpreter" ]]; then
    echo "正在创建本项目的 Python 虚拟环境…"
    "$bootstrap" -m venv venv
fi
if ! "$interpreter" -c 'import flask, genanki, werkzeug; from pdfplumber.utils.exceptions import PdfminerException' 2>/dev/null; then
    echo "正在为本项目安装依赖…"
    if ! "$interpreter" -c 'import sys; sys.exit(sys.prefix == sys.base_prefix)'; then
        echo "无法确认项目虚拟环境，已停止安装。" >&2
        exit 1
    fi
    "$interpreter" -m pip install -r requirements.txt
fi

if [[ "$1" == "--web" ]]; then
    choice=1
else
    echo "Anki 学习卡片生成器"
    echo "  1) 本机网页"
    echo "  2) 单份材料制卡"
    echo "  3) 运行回归测试"
    IFS=$' \t\r' read -r -p "请输入选项 (1-3) " choice
fi

case "$choice" in
    1) exec "$interpreter" -B web/app.py ;;
    2)
        IFS=$'\r' read -r -p "请输入 PDF、TXT、CSV 或 TSV 文件路径 " material
        exec "$interpreter" -B anki_gen.py "$material" --format all
        ;;
    3) exec "$interpreter" -B -m unittest discover -s tests ;;
    *) echo "无效选项" >&2; exit 1 ;;
esac
