"""SQL 覆盖：让运维在不改 Python 代码的前提下替换个别语句。

设计要点：
- 代码里的 SQL 仍是默认值，覆盖文件只写需要改的那几条，没写的保持默认。
- 覆盖的语句执行后若缺少必需列，会自动退回默认语句重试，并打印提示，
  避免「改错了列名却静默出错」。
- `dump()` 导出的文件可以直接改，也可以手写 `{"3.16.1": "select ..."}` 这种简写。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Tuple

from . import checks, files

OVERRIDE_NAME = "sql_override.json"
DUMP_NAME = "sql_all.json"

_DESCRIPTION = (
    "只填需要改的语句，没写的用工具内置默认值；"
    "值是 SQL 字符串，或导出文件里的 {\"SQL\": ...} 对象。改完放在 run.sh 同级目录。"
)


def part_key(section: str, index: int) -> str:
    """子查询的唯一标识，与报告里的编号一致，如 3.1.3 / 3.13.1。"""
    return f"{section}.{index + 1}"


def _iter_parts() -> List[Tuple[str, str, str, checks.Part]]:
    """遍历所有子查询：返回 (key, 章节标题, 子项标题, Part)。"""
    items: List[Tuple[str, str, str, checks.Part]] = []
    for check in checks.CHECKS:
        for index, part in enumerate(check.parts):
            items.append((part_key(check.section, index), check.title,
                          part.label or check.title, part))
    for index, (label, sql, alternatives) in enumerate(files.LOG_STEPS):
        part = checks.Part(label=label, sql=sql, alternatives=tuple(alternatives))
        items.append((part_key(files.LOG_SECTION, index), files.LOG_TITLE,
                      label or files.LOG_TITLE, part))
    return items


def load(path: Path) -> Dict[str, str]:
    """读取覆盖文件；支持字符串值与导出格式的 {"SQL": ...}。

    解析失败时抛 ValueError，而不是返回空字典——现场把文件写成了
    `3.4.4: 'select ...'` 这种非 JSON 格式，程序静默跳过，用户完全不知道
    覆盖没生效，还以为是提示丢了。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取 {path.name}：{exc}") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        line = getattr(exc, "lineno", "?")
        reason = getattr(exc, "msg", str(exc))
        raise ValueError(
            f"{path.name} 不是合法的 JSON（第 {line} 行：{reason}）。\n"
            '       正确格式：{"3.13.1": "select ...", "3.16.1": "select ..."}\n'
            "       可先执行 --dump-sql 导出模板，在模板上改。") from exc
    if not isinstance(raw, dict):
        raise ValueError(
            f"{path.name} 的顶层必须是 JSON 对象，"
            '形如 {"3.13.1": "select ..."}')
    result: Dict[str, str] = {}
    for key, value in raw.items():
        if key.startswith("_"):
            continue
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
        elif isinstance(value, dict):
            sql = value.get("SQL") or value.get("sql")
            if isinstance(sql, str) and sql.strip():
                result[key] = sql.strip()
    stray = [key for key in raw if not key.startswith("_")]
    invalid = [key for key in stray if key not in result]
    if invalid:
        raise ValueError(
            f"{path.name} 里的条目格式不对：值应为 SQL 字符串"
            f'（如 "3.13.1": "select ..."），当前有：{"、".join(invalid[:5])}')
    return result


def apply(overrides: Dict[str, str]) -> List[str]:
    """把覆盖应用到 Part 上；返回实际生效的 key。

    被覆盖的语句会排到 alternatives 最前面，一旦缺列就自动用默认语句重试。
    """
    if not overrides:
        return []

    applied: List[str] = []
    for key, _title, _label, part in _iter_parts():
        custom = overrides.get(key)
        if not custom or custom == part.sql:
            continue
        default = part.sql
        part.alternatives = (default,) + tuple(a for a in part.alternatives if a != default)
        part.sql = custom
        applied.append(key)

    # LOG_STEPS 是元组，需要重建后写回模块
    steps = list(files.LOG_STEPS)
    changed = False
    for index, (label, sql, alternatives) in enumerate(steps):
        custom = overrides.get(part_key(files.LOG_SECTION, index))
        if not custom or custom == sql:
            continue
        alts = (sql,) + tuple(a for a in alternatives if a != sql)
        steps[index] = (label, custom, alts)
        changed = True
    if changed:
        files.LOG_STEPS = tuple(steps)

    return applied


def dump() -> Dict[str, object]:
    """导出全部 SQL，供运维在本地修改。"""
    payload: Dict[str, object] = {"_说明": _DESCRIPTION}
    for key, title, label, part in _iter_parts():
        payload[key] = {
            "章节": title,
            "子项": label,
            "必需列": list(part.requires),
            "SQL": part.sql.strip(),
        }
    return payload


def write_dump(path: Path) -> int:
    payload = dump()
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(payload) - 1
