#!/usr/bin/env bash
# 与交互菜单共用依赖检查和本机启动方式。
exec bash "$(dirname "$0")/run.sh" --web
