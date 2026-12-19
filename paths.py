# -*- coding: utf-8 -*-
"""
统一路径管理：区分「只读资源目录」与「可写数据目录」。

开发模式（源码运行）：
    资源和数据都在脚本所在目录，与现有行为完全一致。
打包模式（PyInstaller onefile）：
    资源（index.html）在 sys._MEIPASS 临时目录；
    数据（账号配置、备份、历史、日志）写到 exe 旁边的 CodeVaultData 文件夹，
    保证关闭程序后配置与备份不会丢失。
"""
import os
import sys

FROZEN = getattr(sys, "frozen", False)

if FROZEN:
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
    DATA_DIR = os.path.join(APP_DIR, "CodeVaultData")
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    RES_DIR = APP_DIR
    DATA_DIR = APP_DIR

os.makedirs(DATA_DIR, exist_ok=True)

CONFIG_FILE = os.path.join(DATA_DIR, "accounts.json")
INDEX_FILE = os.path.join(RES_DIR, "index.html")

BACKUP_ROOT = os.path.join(DATA_DIR, "backups")
BACKUP_HISTORY = os.path.join(DATA_DIR, "backup_history.json")
META_ROOT = os.path.join(DATA_DIR, "backups", "_metadata")

SYNC_ROOT = os.path.join(DATA_DIR, "backups", "_sync")
SYNC_HISTORY = os.path.join(DATA_DIR, "sync_history.json")

LOG_FILE = os.path.join(DATA_DIR, "desktop_error.log")
