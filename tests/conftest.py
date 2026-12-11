"""本单的 pytest 共享配置。

把 ``solution/`` 放到 ``sys.path`` 上，让 ``import fsm`` / ``from app import ...`` /
``from crm import ...`` 在任意工作目录下都能解析（交付树里从 ``deliverable/`` 根目录
执行 ``python -m pytest -q tests`` 也成立）。

两种布局都支持：

* 项目仓库根目录（``Projects/2808/``）：代码在 ``solution/`` 下、测试在 ``tests/`` 下；
* 交付树根目录（``deliverable/``）：同上（``assemble`` 会把两者都复制进去）。
* 上一级根目录（``../tests``）：因此这里同时向上两级找 ``solution/``。
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CANDIDATES = (
    _HERE.parent / "solution",  # 项目根 / 交付树根
    _HERE.parent / "evidence" / "source_snapshot",  # assemble 留在证据里的源码快照
    _HERE.parent.parent / "solution",  # 从 deliverable/ 里跑 ../tests 时
)

for candidate in _CANDIDATES:
    if candidate.is_dir() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

# 让 ``import tests.helpers`` 在两种布局下都成立。
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))

import pytest  # noqa: E402  - 必须在 sys.path 调整之后

from tests.helpers import build_api, build_other_tenant  # noqa: E402


@pytest.fixture()
def api(tmp_path):
    """一个独立的临时 SQLite 库 + 带身份头的 TestClient。"""
    return build_api(tmp_path)


@pytest.fixture()
def api_other_tenant(api):
    """同一个库里的另一个租户（验证租户隔离 -> 404 而不是 403）。"""
    return build_other_tenant(api)
