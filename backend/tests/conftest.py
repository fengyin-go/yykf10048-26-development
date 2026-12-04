"""pytest 会话级隔离：业务测试统一使用独立临时 SQLite 库。

必须在任何 ``app.*`` 模块被导入之前设置 ``WORKBENCH_DB``，
因为 ``app.store.Store`` 在导入时按该环境变量确定数据库路径。
外部验收脚本若通过 HTTP 驱动独立启动的服务，不受此配置影响。
"""
from __future__ import annotations

import os
import pathlib
import tempfile

_DB_DIR = pathlib.Path(tempfile.gettempdir()) / "s11-pytest-workbench"
_DB_DIR.mkdir(parents=True, exist_ok=True)
_DB_PATH = _DB_DIR / "pytest-workbench.sqlite3"

# 每个 pytest 会话从干净的种子库开始，避免重复运行的场景数据干扰计数断言。
if _DB_PATH.exists():
    try:
        _DB_PATH.unlink()
    except OSError:
        pass

os.environ.setdefault("WORKBENCH_DB", str(_DB_PATH))
