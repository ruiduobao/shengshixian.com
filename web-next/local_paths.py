"""本机数据路径配置解析（不写入版本库的机器路径统一由此读取）。

查找顺序：
1. 环境变量 ``env_name``（非空即用，优先级最高）；
2. 项目根目录 ``runtime/paths.json`` 中的同名键（可用环境变量
   ``CTAMAP_PATHS_FILE`` 指定其他配置文件）。

相对路径（无论来自环境变量还是 JSON）一律相对项目根目录解析；
返回值始终是绝对路径的 ``pathlib.Path``。缺少配置或配置非法时抛出
带明确中文说明的 ``RuntimeError``。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
RUNTIME_DIR = PROJECT_ROOT / "runtime"
PATHS_FILE = RUNTIME_DIR / "paths.json"
EXAMPLE_FILE = RUNTIME_DIR / "paths.example.json"
CONFIG_ENV = "CTAMAP_PATHS_FILE"


def _config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override and override.strip():
        path = Path(override.strip()).expanduser()
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path.resolve()
    return PATHS_FILE


def _resolve(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


def _missing_message(env_name: str, config_path: Path) -> str:
    return (
        f"缺少路径配置 {env_name}：请设置环境变量 {env_name}，"
        f"或在 {config_path} 中配置同名键（可参考 {EXAMPLE_FILE}）"
    )


def _load_config(config_path: Path, env_name: str) -> dict:
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RuntimeError(_missing_message(env_name, config_path)) from None
    except OSError as exc:
        raise RuntimeError(f"无法读取路径配置文件 {config_path}：{exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"路径配置文件 {config_path} 不是有效 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"路径配置文件 {config_path} 顶层必须是 JSON 对象")
    return data


def get_path(env_name: str) -> Path:
    """按环境变量 -> runtime/paths.json 的顺序解析路径配置，返回绝对 Path。"""
    if not isinstance(env_name, str) or not env_name.strip():
        raise ValueError("env_name 必须是非空字符串")
    env_name = env_name.strip()

    env_value = os.environ.get(env_name)
    if env_value is not None and env_value.strip():
        return _resolve(env_value.strip())

    config_path = _config_path()
    data = _load_config(config_path, env_name)
    raw = data.get(env_name)
    if not isinstance(raw, str) or not raw.strip():
        raise RuntimeError(_missing_message(env_name, config_path))
    return _resolve(raw.strip())
