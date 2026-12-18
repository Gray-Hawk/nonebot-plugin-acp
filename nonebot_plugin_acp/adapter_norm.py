"""adapter 名归一化单一来源(本部署补丁)。

core/platform_compat.py、core/session.py 等 core 模块与 utils.get_adapter_name 共用同一个归一化实现——此前多处
各写一份孪生实现，单侧漂移会让路由键永远匹配不上。单独成模块是因为
utils 依赖 alconna，core 层 import 它会把 alconna 拉进 core。
"""


def normalize_adapter_name(raw: str) -> str:
    """归一化 adapter 名：小写、去空格/点号，空串归一为 "unknown"。"""
    return (raw or "").lower().replace(" ", "").replace(".", "") or "unknown"


def valid_bare_id(value: object) -> str | None:
    """裸 ID 校验：非空且只含数字/字母/下划线/横线（拒绝冒号与布尔值；兼容 YAML 未加引号的整数）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        s = str(value)
    elif isinstance(value, str):
        s = value.strip()
    else:
        return None
    if not s or not all(c.isalnum() or c in "_-" for c in s):
        return None
    return s


def valid_scope(value: object) -> str | None:
    """业务作用域校验：非空字符串，仅含字母/数字/下划线/横线，返回小写。"""
    if not isinstance(value, str):
        return None
    s = value.strip().lower()
    if not s or not all(c.isalnum() or c in "_-" for c in s):
        return None
    return s


def valid_composite(value: object) -> str | None:
    """复合 ID 校验：domain:id 两段、各段非空且只含数字/字母/下划线/横线。"""
    if isinstance(value, bool) or not isinstance(value, str):
        return None
    s = value.strip()
    if not s or s.count(":") != 1:
        return None
    adapter, uid = s.split(":")
    if not adapter or not uid:
        return None
    if not all(c.isalnum() or c in "_-" for c in adapter):
        return None
    if not all(c.isalnum() or c in "_-" for c in uid):
        return None
    return s
