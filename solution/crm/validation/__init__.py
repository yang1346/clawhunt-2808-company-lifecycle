"""企业字段规范化与校验（纯函数，无 I/O）。

三个模块各自独立可测：

- :mod:`crm.validation.normalize` 名称规范化 + ``match_key``
- :mod:`crm.validation.uscc`      GB 32100-2015 校验
- :mod:`crm.validation.industry`  GB/T 4754-2017 行业代码
"""

from __future__ import annotations
