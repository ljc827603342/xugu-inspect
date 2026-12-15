"""报告正文组装：把采集结果渲染为 WordprocessingML 正文。"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .checks import (STATUS_FAIL, STATUS_INFO, STATUS_LABEL, STATUS_OK,
                     STATUS_SKIP, STATUS_WARN, param_advice, scalar)
from .host import HostItem
from .layout import Layout
from .parser import TableData
from .xmlbuild import DocBuilder

HOST_ROWS = [
    ["用途", "（待补充）生产系统 / 测试系统 / 备份系统"],
    ["物理位置", "（待补充）机房、虚拟化平台或云环境"],
    ["操作系统", "（待补充）版本与内核"],
    ["CPU", "（待补充）型号与核数"],
    ["内存", "（待补充）"],
    ["磁盘", "（待补充）容量与类型"],
    ["网络", "（待补充）带宽与冗余"],
]

MANUAL_ROWS = [
    ["主机硬件", "内存/磁盘/网卡是否有硬件告警记录（BMC、dmesg、厂商巡检工具）"],
    ["操作系统性能", "CPU、内存、磁盘 IO 使用率是否长期处于高位（top/iostat/vmstat）"],
    ["磁盘空间", "数据库安装目录、数据目录、日志目录剩余空间是否充足"],
    ["时区时钟", "各节点时区与时钟是否一致（timedatectl / ntpstat）"],
    ["防火墙", "数据库监听端口是否按要求放行"],
    ["操作系统日志", "/var/log/messages 或 journalctl 中是否有与数据库相关的错误"],
    ["备份任务", "定时备份脚本是否按计划执行、备份文件保留策略是否生效"],
]


@dataclass
class PartResult:
    """一个子查询的采集结果。"""

    label: str = ""
    sql: str = ""
    render: str = "table"
    value_map: Dict[str, str] = field(default_factory=dict)
    unit: str = ""
    table: TableData = field(default_factory=TableData)
    error: str = ""
    fatal: bool = False          # True 表示客户端本身执行失败（不是 SQL 报错）
    failed: bool = False         # 原始失败标记：optional 子项会清空 error，但仍算没执行
    transpose: bool = False      # 强制转置
    detail_csv: str = ""         # 成功写出的本次明细文件名


@dataclass
class CheckResult:
    key: str
    section: str
    title: str
    description: str
    status: str
    analysis: str
    parts: List[PartResult] = field(default_factory=list)
    layout: str = "parts"
    note: str = ""

    @property
    def table(self) -> TableData:
        """第一个子查询的结果，便于单子项场景直接使用。"""
        return self.parts[0].table if self.parts else TableData()

    @property
    def sql(self) -> str:
        return self.parts[0].sql if self.parts else ""


@dataclass
class Report:
    host: str
    port: str
    user: str
    generated_at: datetime
    version_text: str
    results: List[CheckResult]
    layout: Optional[Layout] = None
    host_info: List[HostItem] = field(default_factory=list)
    # 运行期的降级说明（如某节点控制台不支持标准输入传口令），
    # 在巡检结束后统一输出，避免插入并发进度行中间打断排版。
    notices: List[str] = field(default_factory=list)

    @property
    def target(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def coverage(self) -> dict:
        from .runner import known_sections
        expected = known_sections()
        included = {r.section for r in self.results}
        missing = [s for s in expected if s not in included]
        return {"included": len(expected) - len(missing), "total": len(expected),
                "missing": missing, "skipped": self.count(STATUS_SKIP)}

    def count(self, status: str) -> int:
        return sum(1 for item in self.results if item.status == status)


def _host_alerts(report: Report) -> List[str]:
    """主机信息里需要在总体结论中点出的告警。

    4 主机与系统环境 不属于 21 个检查项，不计入合计，也不参与状态判定；
    但 oom 这类信号意味着数据库进程可能被杀，只写在 4.1 正文里容易被漏看。
    """
    return [item.alert for item in report.host_info
            if getattr(item, "alert", "")]


def _summary(report: Report) -> str:
    fail = report.count("fail")
    warn = report.count("warn")
    info = report.count("info")
    skip = report.count("skip")
    coverage = report.coverage
    partial = bool(coverage["missing"])
    if not report.results or skip == len(report.results):
        text = "没有可用于判定数据库状态的已执行检查项。"
    elif fail:
        text = f"本次巡检发现 {fail} 项异常、{warn} 项警告，建议优先处理异常项后再安排复检。"
    elif warn:
        text = f"本次巡检未发现异常项，有 {warn} 项警告，建议按分析建议跟进。"
    elif info:
        text = f"本次巡检未发现异常与警告，有 {info} 项优化建议，可按需调整配置。"
    elif skip:
        text = f"本次巡检可执行的检查项结果均正常，另有 {skip} 项未能执行，原因见分项说明。"
    else:
        # 有系统层面告警时不说「整体运行状态良好」，避免自相矛盾
        text = ("本次已检查项目均正常。" if partial or _host_alerts(report)
                else "本次巡检各项检查结果均正常，数据库整体运行状态良好。")
    if partial:
        text = (f"局部巡检：纳入 {coverage['included']}/{coverage['total']} 项，未纳入项不作判断。"
                + text)
    if skip and (fail or warn or info):
        text += f" 另有 {skip} 项未执行。"
    alerts = _host_alerts(report)
    if alerts:
        text += " 另需注意：" + "；".join(alerts) + "。"
    return text


def _text_width(text: str) -> int:
    """按中英文混排估算显示宽度：中文按 2 个字符计。"""
    return sum(2 if ord(char) > 127 else 1 for char in text)


def _auto_widths(columns: List[str], rows: List[List[str]], total: float = 6.9) -> List[float]:
    """按内容长度分配列宽，避免等分列宽把长文本挤成两行。"""
    weights: List[float] = []
    for idx, name in enumerate(columns):
        longest = _text_width(str(name))
        for row in rows[:20]:
            if idx < len(row):
                longest = max(longest, _text_width(str(row[idx])))
        weights.append(min(max(longest, 8), 22))
    scale = sum(weights) or 1
    return [total * weight / scale for weight in weights]


ROW_EXPORT_LIMIT = 100   # 报告里最多展示的行数，超出部分导出到 output


_PLAIN_NUM = re.compile(r"^-?\d+\.\d+$")


def _fmt_number(value):
    """纯小数保留两位。

    只处理「1234.5678」这种纯浮点：整数（计数、版本号）、IP、时间戳、
    百分比一律原样返回，避免把 203.0.113.150 改坏。
    取整放在渲染层而不是 SQL 里——现场反馈虚谷的 round() 会把存储算成 0。
    """
    text = str(value).strip()
    if not _PLAIN_NUM.match(text):
        return value
    try:
        return f"{float(text):.2f}"
    except ValueError:
        return value


def _transpose_if_wide(columns: List[str], rows: List[List[str]], force: bool = False):
    """列多行少的表转置：16 列 × 3 行 → 4 列 × 17 行。

    6.9 英寸按 16 列均分，每列只有 0.36 英寸，7.5pt 下放不下 7 个字符，
    IP、时间戳这类值全被折成三四行。转置后每列宽度足够，横向对比同一属性也更直观。

    只在「列远多于行」时启用：转置后列数 = 原行数 + 1，行数超过 4 时转完还是宽表，
    反而更差。长文本列不做截断，转置后正常换行即可。
    """
    if len(columns) < 3:
        return columns, rows, ""
    # force 用于「列多行也多、横排放不下」的表（3.4.1/3.4.2）：
    # 它们行数超过 4，自动规则不会转，但横排时列名会被挤成竖排单字。
    if not force and (len(columns) < 7 or len(rows) > 4
                      or len(columns) <= len(rows) + 3):
        return columns, rows, ""

    headers = [str(row[0]) if row else f"第 {i + 1} 行" for i, row in enumerate(rows)]
    new_columns = ["属性"] + headers
    new_rows: List[List[str]] = []
    for ci, name in enumerate(columns):
        line = [str(name)]
        for row in rows:
            line.append(str(row[ci]) if ci < len(row) else "")
        new_rows.append(line)
    note = (f"为便于阅读，上表已转置：首列为字段名，其余各列为原表格每行的"
            f"「{columns[0]}」值。")
    return new_columns, new_rows, note


def _export_csv(output_dir: Path, section: str, title: str,
                table: TableData) -> Optional[Path]:
    """把完整明细写成 CSV（utf-8-sig，Excel 直接打开不乱码）。"""
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r'[\\/:*?"<>|\s]+', "_", f"{section}-{title}").strip("_")
        # 即便同一微秒并发或文件名清洗后相同，也绝不覆盖已有附件。
        index = 1
        while True:
            suffix = "" if index == 1 else f"-{index}"
            path = output_dir / f"{safe[:90]}{suffix}-明细.csv"
            try:
                handle = path.open("x", newline="", encoding="utf-8-sig")
                break
            except FileExistsError:
                index += 1
        with handle:
            writer = csv.writer(handle)
            writer.writerow(table.columns)
            writer.writerows(table.rows)
        return path
    except OSError:
        return None


def _render_rows(builder: DocBuilder, table: TableData, section: str = "",
                 title: str = "", output_dir: Optional[Path] = None,
                 force_transpose: bool = False) -> Optional[str]:
    """按解析结果渲染：表格 / 空结果 / 原始文本三档降级。

    行数超过 ROW_EXPORT_LIMIT 时，完整明细导出为 CSV，报告里只列前 100 行并注明。
    """
    if table.parsed and table.rows:
        columns = list(table.columns)
        rows = [[_fmt_number(v) for v in row] for row in table.rows]
        total = len(rows)
        # 只有一列一行时不值得画表格，一行文字更紧凑
        if len(columns) == 1 and len(rows) == 1:
            value = rows[0][0] if rows[0] else ""
            builder.paragraph(f"{columns[0]}：{value or '未获取'}", indent=False)
            return
        if total > ROW_EXPORT_LIMIT and output_dir is not None:
            exported = _export_csv(output_dir, section, title, table)
            if exported is not None:
                rows = rows[:ROW_EXPORT_LIMIT]
                builder.table(columns, rows, widths=_auto_widths(columns, rows))
                builder.paragraph(
                    f"共 {total} 条，此处仅列前 {ROW_EXPORT_LIMIT} 条；"
                    f"完整明细见同目录下的「{exported.name}」。", indent=False)
                return exported.name
        columns, rows, note = _transpose_if_wide(columns, rows, force=force_transpose)
        if note:
            builder.paragraph(note, indent=False, space_after=40, keep_next=True)
        builder.table(columns, rows, widths=_auto_widths(columns, rows))
    elif table.parsed and not table.rows:
        builder.paragraph("查询返回空结果集（0 行）。", indent=False)
    elif (table.raw or "").strip():
        builder.code(table.raw, max_lines=400)
    else:
        builder.paragraph("未获取到执行结果。", indent=False)


def _render_part(builder: DocBuilder, part: PartResult, section: str = "",
                 title: str = "", output_dir: Optional[Path] = None) -> None:
    if part.label:
        builder.heading(3, part.label)
    builder.paragraph("执行语句：", indent=False, bold=True, space_after=40, keep_next=True)
    builder.code(part.sql, max_lines=400)
    # 行数放在标题里，读者不用数表格就知道查回来多少条
    if part.error:
        builder.paragraph("执行结果：", indent=False, bold=True, space_after=40, keep_next=True)
    else:
        builder.paragraph(f"执行结果（{len(part.table.rows)} 行）：",
                          indent=False, bold=True, space_after=40, keep_next=True)

    if part.error:
        builder.paragraph(f"执行未成功，请人工确认。客户端返回：{part.error}", indent=False)
        if (part.table.raw or "").strip():
            builder.code(part.table.raw, max_lines=400)
        return
    if part.render == "code":
        raw = (part.table.raw or "").strip()
        if raw:
            builder.code(raw, max_lines=400)
        else:
            builder.paragraph("未获取到执行结果。", indent=False)
        return
    if part.render == "kv":
        value = scalar(part.table)
        builder.table(["项目", "结果"], [[part.label or "参数值",
                                          (f"{value} {part.unit}".strip() if value else "未获取")]],
                      widths=[1.8, 5.2])
        return
    part.detail_csv = _render_rows(builder, part.table, section, title, output_dir,
                                   force_transpose=part.transpose) or ""


def _render_params(builder: DocBuilder, result: CheckResult) -> None:
    """重点参数：参数 / 当前值 / 建议值 / 说明。"""
    rows: List[List[str]] = []
    for part in result.parts:
        label, advice = param_advice(part.label)
        rows.append([part.label, scalar(part.table) or "未获取", advice, label])
    builder.paragraph("参数取值：", indent=False, bold=True, space_after=40, keep_next=True)
    builder.table(["参数", "当前值", "建议值", "说明"], rows, widths=[1.75, 1.0, 2.25, 1.9])


def _render_kv(builder: DocBuilder, result: CheckResult) -> None:
    """汇总型巡检项：多个单值查询合并成一张“项目/结果”表。"""
    plain = [part for part in result.parts if part.render != "code"]
    blocks = [part for part in result.parts if part.render == "code"]

    builder.paragraph("执行语句：", indent=False, bold=True, space_after=40, keep_next=True)
    builder.code("\n".join(part.sql for part in plain) or result.sql, max_lines=400)

    rows: List[List[str]] = []
    for part in plain:
        value = scalar(part.table)
        if part.value_map and value in part.value_map:
            value = f"{value}（{part.value_map[value]}）"
        rows.append([part.label, value or "未获取"])
    builder.paragraph(f"执行结果（{len(rows)} 行）：",
                      indent=False, bold=True, space_after=40, keep_next=True)
    if rows:
        builder.table(["项目", "结果"], rows, widths=[1.8, 5.2])

    for part in blocks:
        builder.paragraph(f"{part.label}：", indent=False, bold=True, space_after=40)
        raw = (part.table.raw or "").strip()
        if raw:
            builder.code(raw, max_lines=400)
        else:
            builder.paragraph("未获取到执行结果。", indent=False)


def _section_key(section: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in section.split(".") if part.isdigit())


def _render_check(builder: DocBuilder, result: Optional[CheckResult],
                  output_dir: Optional[Path] = None, batch: str = "") -> None:
    if result is None:
        return
    builder.heading(2, result.title)
    builder.paragraph(result.description, keep_next=True)
    if result.note:
        builder.paragraph(result.note, indent=False, size=9.5, color="595959")

    if result.layout == "kv":
        _render_kv(builder, result)
    elif result.layout == "param":
        _render_params(builder, result)
    else:
        for idx, part in enumerate(result.parts, 1):
            section = f"{batch}-{result.section}.{idx}" if batch else f"{result.section}.{idx}"
            _render_part(builder, part, section, part.label or result.title, output_dir)

    builder.paragraph("分析和建议：", indent=False, bold=True, space_after=40)
    builder.paragraph(result.analysis, indent=False)


_CHAPTER_TITLES = {"2": "数据库基本信息", "3": "数据库健康检查"}


def toc_entries(report: Report) -> List[Tuple[int, str, str]]:
    """目录条目：(层级, 编号, 标题)，用于预置目录内容（不依赖 Word 自动更新）。"""
    entries: List[Tuple[int, str, str]] = [
        (1, "1", "巡检结论"),
        (2, "1.1", "检查范围"),
        (2, "1.2", "总体结论"),
        (2, "1.3", "分项检查结论"),
    ]
    items = sorted(report.results, key=lambda row: _section_key(row.section))
    # 正文保留第 2、3 章以维持章节编号；只有纳入的子项才进目录。
    for chapter, title in _CHAPTER_TITLES.items():
        entries.append((1, chapter, title))
        entries.extend((2, item.section, item.title) for item in items
                       if item.section.startswith(chapter + "."))
    entries.append((1, "4", "主机与系统环境"))
    entries.append((1, "附录 A", "巡检语句清单"))
    return entries


def build_body(report: Report, builder: DocBuilder,
               output_dir: Optional[Path] = None) -> None:
    by_key = {item.key: item for item in report.results}
    batch = report.generated_at.strftime("%Y%m%d-%H%M%S-%f")
    coverage = report.coverage
    sections = "、".join(i.section for i in sorted(report.results, key=lambda r: _section_key(r.section)))

    # 1 巡检结论
    builder.heading(1, "巡检结论")
    builder.heading(2, "检查范围")
    builder.paragraph(
        f"本次巡检对象为虚谷数据库实例 {report.target}（登录库 SYSTEM，账号 {report.user}），"
        f"巡检时间 {report.generated_at:%Y年%m月%d日 %H:%M}。"
        f"本次纳入 {coverage['included']}/{coverage['total']} 项：{sections or '无'}；"
        f"其中 {coverage['skipped']} 项未执行。未纳入项不作判断；主机信息另列，不计入上述项数。"
    )
    builder.paragraph(
        "工具内置数据库查询为只读；自定义 SQL 须由使用方审核并通过只读账号执行。"
        "无法自动判定的项目在文中标注“需人工确认”，不做推测。"
    )

    # 结论等级说明：让读者先分清「警告」和「异常」，再看总体结论。
    # 放在 1.1 之后、1.2 之前，不新增 1.x 编号，避免目录顺延。
    builder.paragraph("结论等级说明：", indent=False, bold=True, space_after=40)
    builder.table(
        ["等级", "含义", "典型场景", "处理要求", "本次"],
        [
            ["异常", "已发生故障，或存在直接影响业务可用性的风险",
             "节点状态异常或集群降级为只读、存储副本状态异常、"
             "表空间介质错误、错误日志命中 19002 或存在核心转储",
             "立即处理", str(report.count(STATUS_FAIL))],
            ["警告", "指标已偏离正常范围，存在潜在风险",
             "授权临期、事务号差/连接数/内存占用超阈值、SGA 峰值偏高、使用 SWAP、"
             "长事务、等锁线程多、丢包增量大、失效对象、临时表空间过大、"
             "日志异常（事件/跟踪）、BINLOG 落后、备份过期、主机内存或磁盘超限、OOM",
             "尽快排查", str(report.count(STATUS_WARN))],
            ["建议", "有优化空间，但不构成风险",
             "参数偏离建议值、连接集中在单节点、碎片率偏高、"
             "慢SQL 条数偏多、存在非 SYSDBA 的 DBA 级授权",
             "择机优化", str(report.count(STATUS_INFO))],
            ["正常", "指标在合理范围内", "各项采集成功且未触发上述条件",
             "无需处理", str(report.count(STATUS_OK))],
            ["未执行", "未能采集到结果，不代表正常",
             "权限不足、语句超时、控制台返回异常",
             "人工确认", str(report.count(STATUS_SKIP))],
        ],
        widths=[0.65, 1.4, 2.85, 0.8, 0.45],
        status_column=0,
    )

    builder.heading(2, "总体结论")
    builder.paragraph(_summary(report))

    builder.heading(2, "分项检查结论")
    entries = sorted(((item.section, item.title, item.status, item.analysis)
                      for item in report.results), key=lambda entry: _section_key(entry[0]))
    rows = [[f"{section} {title}", STATUS_LABEL.get(status, status), text]
            for section, title, status, text in entries]
    builder.table(["检查项", "结果", "说明"], rows, widths=[2.05, 1.0, 3.1], status_column=1)

    # 2 数据库基本信息
    builder.heading(1, "数据库基本信息")
    for key in ("version", "objects", "storage", "license"):
        _render_check(builder, by_key.get(key), output_dir, batch)

    # 3 数据库健康检查
    builder.heading(1, "数据库健康检查")
    builder.paragraph(
        "本章仅列本次纳入的数据库健康检查项。"
        if any(i.section.startswith("3.") for i in report.results) else "本次未纳入本章检查项。"
    )
    for item in sorted(report.results, key=lambda row: _section_key(row.section)):
        if item.section.startswith("3."):
            _render_check(builder, item, output_dir, batch)

    # 4 主机与系统环境
    builder.heading(1, "主机与系统环境")
    builder.paragraph(
        "本章由巡检工具在数据库服务器上执行操作系统命令采集；"
        "命令不可用或无权限时标注“需人工补充”，请在交付前确认。"
    )
    if report.host_info:
        builder.table(["项目", "内容"], [[item.name, item.value] for item in report.host_info],
                      widths=[2.2, 4.8])
    else:
        builder.table(["项目", "内容"], [["主机信息", "需人工补充"]], widths=[2.2, 4.8])

    # 附录
    builder.heading(1, "附录 A 巡检语句清单", numbered=False)
    sql_rows = []
    for item in report.results:
        for part in item.parts:
            label = f"{item.title} - {part.label}" if part.label else item.title
            sql_rows.append([label, " ".join(part.sql.split()) or "（见运行日志）"])
    builder.table(["检查项", "执行语句"], sql_rows, widths=[1.8, 4.7])
