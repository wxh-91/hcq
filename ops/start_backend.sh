#!/bin/sh
# 后端启动器（何春秋 dz.py：18082 FastAPI + 调度器；不注册任何第三方聊天适配器）
# 用法：start_backend.sh（无参数）
cd /home/wxh/robot || exit 1
exec /home/wxh/robot/venv310/bin/python dz.py >> /home/wxh/robot/dz.log 2>&1
