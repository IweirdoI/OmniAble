"""TASK-026：统一数据根目录（U 盘只读介质回退）.

启动器在只读/不可写介质上把 ``OS_AGENT_DATA_ROOT`` 指向可写目录
（如 ``%LOCALAPPDATA%\\OmniAble\\data``）。所有模块的默认 ``data/...``
路径都应经本模块重挂，避免调度库、插件库/目录、脱敏索引等散落写路径
仍尝试写包内只读目录。

显式传入的路径与既有的单项环境变量（如 ``OS_AGENT_SESSIONS_DB``）
优先于数据根，保持原有语义不变。
"""

from __future__ import annotations

import os
from pathlib import Path


def data_root() -> Path | None:
    """返回 ``OS_AGENT_DATA_ROOT`` 指向的目录；未设置时返回 None。"""
    raw = os.getenv("OS_AGENT_DATA_ROOT", "").strip()
    return Path(raw).expanduser() if raw else None


def resolve_data_path(default: str | os.PathLike[str]) -> Path:
    """把默认相对路径 ``data/xxx`` 重挂到 ``OS_AGENT_DATA_ROOT``。

    - 未设置数据根：原样返回（默认行为不变）；
    - 绝对路径或非 ``data/`` 前缀：原样返回（尊重显式配置）；
    - ``data/xxx``：返回 ``<数据根>/xxx``。
    """
    path = Path(default)
    root = data_root()
    if root is None or path.is_absolute():
        return path
    parts = path.parts
    if parts and parts[0].lower() == "data":
        return root.joinpath(*parts[1:])
    return path


def default_data_path(relative: str) -> Path:
    """返回默认数据文件路径：设数据根时用数据根，否则用 ``data/``。"""
    root = data_root()
    return (root / relative) if root is not None else Path("data") / relative