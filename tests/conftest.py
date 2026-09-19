"""pytest 公共配置。

沙箱可能拒绝写入系统临时目录，因此把 ``tmp_path`` 指向工作区内的
``.pytest_tmp``，并保证插件包可以从父目录导入。
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
if str(PROJECT_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT.parent))

from tests import astrbot_stubs  # noqa: E402

astrbot_stubs.install()


@pytest.fixture
def tmp_path() -> Path:
    base = PROJECT_ROOT / ".pytest_tmp"
    target = base / f"test-{uuid.uuid4().hex[:12]}"
    os.makedirs(target, exist_ok=True)
    yield target
    # 清理：忽略 Windows 上偶发的占用错误。
    for path in sorted(target.rglob("*"), reverse=True):
        try:
            path.unlink() if path.is_file() else path.rmdir()
        except OSError:
            pass
    try:
        target.rmdir()
    except OSError:
        pass
