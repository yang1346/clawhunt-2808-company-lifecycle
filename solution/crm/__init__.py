"""CRM 企业对象包（工单 S2-CRM-017）。

- ``crm.validation.normalize`` 企业名称规范化（纯函数）
- ``crm.validation.uscc``      统一社会信用代码校验（GB 32100-2015）
- ``crm.validation.industry``  行业代码校验（GB/T 4754-2017）
- ``crm.lifecycle``            声明式生命周期流转表
- ``crm.models`` / ``crm.service`` / ``crm.routers.companies`` / ``crm.app``
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "1.0.0"
