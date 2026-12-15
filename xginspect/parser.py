"""xgconsole 输出解析。

不同版本/平台的 xgconsole 输出格式并不统一，这里按以下顺序尝试：
1. `+====+` 边框 + `| 单元格 |` 的表格（xgconsole 默认的 ALIGNED 样式）；
2. 带虚线分隔的定宽表格；
3. 制表符分隔；
4. 两个及以上空格分隔；
5. 无法判定时保留原始文本，交给报告以“原始输出”形式呈现。

宁可退化也不要猜错列：解析失败时 parsed=False，报告会原样展示控制台文本。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SEP_CHARS = re.compile(r"^[\s\-=+|+]+$")
_PROMPT = re.compile(r"^\s*(SQL|XG)\s*>", re.IGNORECASE)
_ROW_COUNT = re.compile(
    r"^\s*(\(\s*\d+\s*(row|rows|行)\s*\)|影响行数[^\d]*\d*|已选择[^\d]*\d*\s*行?|"
    r"共\s*\d+\s*行|selection\s+\d+|\d+\s+rows?\s+selected|total\s+\d+\s+records?\.?)\s*$",
    re.IGNORECASE,
)
# 表格边框：+====+ / +----+ / +----+----+
_BOX_BORDER = re.compile(r"^\+[=\-+]+\+$")
# 控制台附加的噪声行，不参与解析
_NOISE = re.compile(r"^\s*(Use time\s*:|Elapsed\s+time|\(\s*\d+\s*(?:row|rows|行)\s*\)\s*$)", re.IGNORECASE)
# 每次连上控制台都会打印的横幅，属于客户端信息，不属于查询结果
_BANNER = re.compile(
    r"^\s*(?:"
    r"XuguDB\s+(?:Windows|Linux)\s+Console.*|"
    r"Copyright\s+\(c\)\s+\d{4}\s*-\s*\d{4}.*|"
    r"Connect\s+to\s+.*Connect\s+ok\.?|"
    r"Please\s+input\s+password.*"
    r")\s*$",
    re.IGNORECASE,
)
_ERROR_HINTS = (
    # 中文
    "错误代码", "执行失败", "语法错误", "无法连接", "连接失败", "连接中断",
    "用户名或密码", "认证失败", "权限不足", "对象不存在",
    # 客户端本身跑不起来（外壳脚本指向的二进制缺失、架构不匹配等）
    "没有那个文件或目录", "无法执行", "命令未找到", "权限不够",
    # 英文（xgconsole 连不上/认证失败时的原样输出）
    "ERROR CODE", "ERR-", "ERROR:", "CONNECTION FAILED", "CONNECTION INFORMATION ERROR",
    "CANNOT CONNECT", "CONNECT REFUSED", "LOGIN FAILED", "INVALID USER",
    "INVALID PASSWORD", "AUTHENTICATION FAILED", "ACCESS DENIED",
    "NO SUCH FILE", "COMMAND NOT FOUND", "EXEC FORMAT ERROR", "CANNOT EXECUTE",
)


@dataclass
class TableData:
    columns: List[str] = field(default_factory=list)
    rows: List[List[str]] = field(default_factory=list)
    raw: str = ""
    parsed: bool = False
    truncated: bool = False
    # 解析可信度：exact=按表格解析成功；fallback=勉强解析；raw=解析失败只剩原文
    confidence: str = "exact"
    # 客户端只打了横幅/回显、没有任何结果（SQL 其实没执行）。
    # 与「查询成功但 0 行」必须区分开，否则会给出 0 值假结论。
    no_result: bool = False

    @property
    def confirmed_empty(self) -> bool:
        if not self.parsed or self.rows:
            return False
        # 结构化空表（含明确零行的归一化结果）可信；有原文的截断表头不算成功。
        if not self.raw.strip():
            return True
        return any(_ROW_COUNT.fullmatch(line) and re.search(r"\d+", line)
                   and re.search(r"\d+", line).group().strip("0") == ""
                   for line in self.raw.splitlines())

    @property
    def row_count(self) -> int:
        return len(self.rows)


def clean(text: str) -> str:
    text = _ANSI.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    kept = [line for line in text.split("\n") if not _BANNER.match(line)]
    return "\n".join(kept)


def strip_echo(text: str, sql: str) -> str:
    """去掉客户端回显的 SQL（可能跨多行）与空行，只保留结果部分。"""
    sql_norm = " ".join(sql.replace(";", " ").split()).lower()
    kept: List[str] = []
    in_echo = False
    for line in text.split("\n"):
        stripped = line.strip()
        if _PROMPT.match(line):
            in_echo = True
            continue
        if in_echo:
            if not stripped:
                in_echo = False
                continue
            normalized = " ".join(stripped.split()).lower()
            if normalized.rstrip(";") and normalized.rstrip(";") in sql_norm:
                continue
            in_echo = False
        if stripped and " ".join(stripped.split()).lower() == sql_norm:
            continue
        kept.append(line)
    return "\n".join(kept).strip("\n")


def split_row(line: str) -> List[str]:
    if "\t" in line:
        parts = [p.strip() for p in line.split("\t")]
    else:
        parts = [p.strip() for p in re.split(r"\s{2,}", line.strip())]
    return [p for p in parts]


def _find_separator(lines: List[str]) -> Optional[int]:
    best = None
    for idx, line in enumerate(lines):
        s = line.strip()
        if len(s) >= 3 and _SEP_CHARS.match(line) and re.search(r"-{3,}", s):
            best = idx
            break
    return best


def _parse_delimited(lines: List[str]) -> TableData:
    rows = [split_row(line) for line in lines if line.strip()]
    rows = [r for r in rows if r]
    if not rows:
        return TableData(parsed=False, confidence="raw")
    width = max(len(r) for r in rows)
    columns = rows[0] if len(rows) > 1 or width > 1 else [""]
    data = rows[1:]
    # 去掉常见的“行数统计”尾巴
    data = [r for r in data if not _ROW_COUNT.match(" ".join(r))]
    ok = bool(columns and width > 1)
    return TableData(columns=columns, rows=data, parsed=ok,
                     confidence="exact" if ok else "fallback")


def _is_box_line(line: str) -> bool:
    text = line.strip()
    return len(text) > 2 and text.startswith("|") and text.endswith("|")


def _is_border_cell(cell: str) -> bool:
    return bool(cell) and set(cell) <= set("+-=| ")


def _parse_box(lines: List[str]) -> Optional[TableData]:
    """解析 `+====+` / `| 单元格 |` 形式的表格（xgconsole 默认样式）。"""
    data_lines = [line for line in lines if _is_box_line(line)]
    if not data_lines:
        return None
    if not any(_BOX_BORDER.match(line.strip()) for line in lines):
        return None

    rows: List[List[str]] = []
    for line in data_lines:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        # 长文本换行：除最后一列外都为空的行，合并回上一行
        if rows and len(cells) > 1 and not any(cells[:-1]) and cells[-1]:
            rows[-1][-1] = f"{rows[-1][-1]} {cells[-1]}".strip()
            continue
        rows.append(cells)

    if not rows:
        return None
    header, data = rows[0], rows[1:]
    if not header or _is_border_cell(header[0]):
        return None
    return TableData(columns=header, rows=data, parsed=True)


def parse(text: str, sql: str = "", fmt: str = "auto") -> TableData:
    body = strip_echo(clean(text), sql) if sql else clean(text)
    # 行数提示只有明确为零才能单独作为成功证据；非零提示却没有数据是截断响应。
    lines = []
    zero = False
    for line in body.splitlines():
        if _ROW_COUNT.fullmatch(line):
            count = re.search(r"\d+", line)
            zero = bool(count and int(count.group()) == 0)
            break
        if line.strip() and not _NOISE.match(line.strip()):
            lines.append(line)
    if not lines:
        return (TableData(parsed=True) if zero else
                TableData(parsed=False, raw=body, confidence="raw", no_result=True))


    boxed = _parse_box(lines)
    if boxed is not None:
        boxed.raw = body
        return boxed

    if fmt == "tsv":
        result = _parse_delimited([line for line in lines if "\t" in line])
        result.raw = body
        return result

    sep = _find_separator(lines)
    if sep is not None and sep >= 1:
        header = split_row(lines[sep - 1])
        data = []
        for line in lines[sep + 1:]:
            if not line.strip():
                break
            cells = split_row(line)
            if len(cells) < len(header) and data:
                # 上一行换行折断，合并到上一行末尾
                data[-1][-1] = (data[-1][-1] + " " + line.strip()).strip()
                continue
            data.append(cells)
        if header and data:
            return TableData(columns=header, rows=data, raw=body, parsed=True)

    result = _parse_delimited(lines)
    result.raw = body
    # 兜底：列名里只有表格线字符说明没解析对，退回原始文本
    if not result.parsed or _is_border_cell(result.columns[0] if result.columns else ""):
        result.columns = []
        result.rows = []
        result.parsed = False
    return result


def preflight_ok(text: str) -> bool:
    """select 1 必须返回单个值 1，回显、错误正文与表头不是查询结果。"""
    sql = "select 1"
    body = strip_echo(clean(text), sql)
    if any(hint in body.upper() for hint in _ERROR_HINTS):
        return False
    table = parse(text, sql)
    if table.parsed:
        return table.rows == [["1"]] and len(table.columns) == 1
    values = [line.strip() for line in body.splitlines()
              if line.strip() and not _ROW_COUNT.fullmatch(line) and not _NOISE.match(line)]
    return values == ["1"]


def error_summary(text: str, sql: str = "", limit: int = 200) -> str:
    """从控制台输出里提炼错误原因。

    原始输出里有客户端横幅、`SQL>` 提示符和回显的整条语句，直接截断会把
    SQL 片段带进报告结论——现场看到的就是「未执行：XuguDB Linux Console…」。
    """
    body = strip_echo(clean(text), sql) if sql else clean(text)
    lines: List[str] = []
    for raw in body.split("\n"):
        stripped = raw.strip()
        if not stripped or _PROMPT.match(raw):
            continue
        lines.append(stripped)
    if not lines:
        return ""
    for line in lines:
        if any(hint in line.upper() for hint in _ERROR_HINTS):
            return line[:limit]
    return " ".join(lines)[:limit]


def looks_like_error(text: str, table: TableData) -> bool:
    """仅在没解析出表格时启用，避免把结果里的“错误”字样误判成失败。"""
    if table.parsed:
        return False
    # 客户端只返回横幅/回显，连结果都没有：这条语句没执行
    if table.no_result:
        return True
    upper = text.upper()
    return any(hint in upper for hint in _ERROR_HINTS)
