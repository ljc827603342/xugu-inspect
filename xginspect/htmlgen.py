"""HTML 报告：与 docx 同源数据，输出单文件、内联样式、可直接浏览器查看或打印为 PDF。

不依赖任何第三方库；表格与状态着色规则与 docx 保持一致。
"""
from __future__ import annotations

from html import escape
from pathlib import Path
from typing import List

from .checks import (STATUS_FAIL, STATUS_INFO, STATUS_LABEL, STATUS_OK,
                     STATUS_SKIP, STATUS_WARN, scalar)
from .report import (ROW_EXPORT_LIMIT, Report, _fmt_number, _section_key,
                     _summary, _transpose_if_wide)
from .parser import TableData

# 与 docx 相同的四级配色
LEVEL_COLOR = {
    "正常": ("#E8F5E9", "#2E7D32"),
    "建议": ("#E3F0FA", "#1F6FB2"),
    "警告": ("#FFF6E0", "#B8860B"),
    "异常": ("#FDE8E8", "#C00000"),
    "未执行": ("#F2F2F2", "#808080"),
}

CSS = """
* { box-sizing: border-box; }
body { margin: 0; padding: 0 0 60px; font-family: -apple-system, "PingFang SC",
       "Microsoft YaHei", "Source Han Sans SC", sans-serif; color: #1a1a1a;
       background: #f5f6f8; line-height: 1.7; }
.wrap { max-width: 1180px; margin: 0 auto; padding: 0 24px; }
header { background: #1f3a5f; color: #fff; padding: 36px 0 28px; margin-bottom: 28px; }
header h1 { margin: 0 0 10px; font-size: 26px; font-weight: 600; letter-spacing: 1px; }
header .meta { font-size: 13px; opacity: .85; }
header .meta span { margin-right: 22px; }
h2 { font-size: 19px; margin: 34px 0 14px; padding-left: 11px;
     border-left: 4px solid #1f3a5f; color: #1f3a5f; }
h3 { font-size: 15px; margin: 24px 0 10px; color: #333; }
.card { background: #fff; border-radius: 6px; padding: 20px 24px; margin-bottom: 18px;
        box-shadow: 0 1px 3px rgba(0,0,0,.06); }
.summary { font-size: 15px; padding: 14px 18px; background: #fff;
           border-left: 4px solid #1f3a5f; border-radius: 4px; margin-bottom: 22px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
/* 列多的表（如 3.1 集群节点 15 列）在 1180px 容器里必然放不下：
   表头不允许换行，内容又是 IP、版本号这类长串。给它一个横向滚动容器，
   既不撑破页面，也不牺牲可读性。 */
.table-scroll { overflow-x: auto; margin: 10px 0 18px; }
.table-scroll table { margin: 0; min-width: 100%; }
th { background: #DEEAF6; color: #1f3a5f; font-weight: 600; text-align: left;
     padding: 9px 10px; border: 1px solid #c9d8e8; white-space: nowrap; }
/* 原来用 break-all 会在任意字符处断开，IP 被切成「203.0.113.150 / 14320」。
   用 break-word 而不是 anywhere：anywhere 的断点会参与最小宽度计算，
   列被压窄后 IP 照样断行；break-word 只在确实放不下时才断，
   列宽按最长单词撑开，IP、版本号这类值能保持完整。 */
td { padding: 8px 10px; border: 1px solid #e2e6ea; vertical-align: top;
     overflow-wrap: break-word; }
tr:nth-child(even) td { background: #fafbfc; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
.badge { display: inline-block; padding: 2px 10px; border-radius: 11px;
         font-size: 12px; font-weight: 600; white-space: nowrap; }
.analysis { margin: 8px 0 14px; padding: 12px 16px; background: #f8f9fb;
            border-left: 3px solid #c9d8e8; border-radius: 3px; font-size: 14px; }
pre { background: #f6f7f9; border: 1px solid #e2e6ea; border-radius: 4px;
      padding: 12px 14px; overflow-x: auto; font-size: 12px; line-height: 1.55;
      font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace; }
.hint { font-size: 12px; color: #888; margin: -8px 0 14px; }
.empty { color: #999; font-style: italic; }
footer { text-align: center; font-size: 12px; color: #999; margin-top: 40px; }
@media print {
  body { background: #fff; }
  .card { box-shadow: none; border: 1px solid #e2e6ea; page-break-inside: avoid; }
  header { background: #fff; color: #1f3a5f; border-bottom: 2px solid #1f3a5f; }
  /* 打印时滚动容器会把超出部分直接裁掉，宁可溢出也不能丢数据 */
  .table-scroll { overflow: visible; }
  table { font-size: 11px; }
}
"""


def _badge(status: str) -> str:
    label = STATUS_LABEL.get(status, status)
    bg, fg = LEVEL_COLOR.get(label, ("#eee", "#333"))
    return f'<span class="badge" style="background:{bg};color:{fg}">{escape(label)}</span>'


def _part_html(part) -> str:
    """按子项的 render 方式输出，与 docx 的 _render_part 保持一致。

    之前 HTML 一律当表格渲染，导致 `render="kv"` 的项（如慢SQL时间）
    丢了单位——docx 显示「3000 毫秒」，HTML 只有「3000」。
    """
    if part.render == "code":
        raw = (part.table.raw or "").strip()
        return (f"<pre>{escape(raw)}</pre>" if raw
                else '<p class="empty">未获取到执行结果。</p>')
    if part.render == "kv":
        value = scalar(part.table)
        if part.value_map and value in part.value_map:
            value = f"{value}（{part.value_map[value]}）"
        unit = f" {part.unit}" if part.unit else ""
        return f"<p>{escape(value or '未获取')}{escape(unit)}</p>"
    return _table_html(part.table, force=part.transpose, detail_csv=part.detail_csv)


def _table_html(table: TableData, limit: int = ROW_EXPORT_LIMIT,
                force: bool = False, detail_csv: str = "") -> str:
    if not table.parsed or not table.rows:
        raw = (table.raw or "").strip()
        if raw:
            note = ('<p class="hint">未按标准表格解析，以下为原始输出，请人工核对。</p>'
                    if table.confidence == "raw" else "")
            return note + f"<pre>{escape(raw)}</pre>"
        return ('<p class="empty">查询返回空结果集（0 行）。</p>' if table.parsed
                else '<p class="empty">未获取到执行结果。</p>')

    columns = list(table.columns)
    rows = table.rows[:limit]
    # 与 docx 保持一致：列多行少时转置，1 列 1 行直接出文字
    if len(columns) == 1 and len(rows) == 1:
        value = rows[0][0] if rows[0] else ""
        return f'<p>{escape(str(columns[0]))}：{escape(str(value) or "未获取")}</p>'
    columns, rows, note = _transpose_if_wide(columns, rows, force=force)
    head = "".join(f"<th>{escape(str(c))}</th>" for c in columns)
    body: List[str] = []
    for row in rows:
        cells = "".join(f"<td>{escape(str(_fmt_number(v)))}</td>" for v in row)
        body.append(f"<tr>{cells}</tr>")
    more = ""
    if len(table.rows) > limit:
        source = (f'完整明细：<a href="{escape(detail_csv, quote=True)}">{escape(detail_csv)}</a>'
                  if detail_csv else "完整数据见本次结果 JSON")
        more = f'<p class="hint">共 {len(table.rows)} 条，此处仅列前 {limit} 条；{source}。</p>'
    # 提示语放在滚动容器外面，否则会跟着表格一起横向滚走
    note_html = f'<p class="hint">{escape(note)}</p>' if note else ""
    return (f'{note_html}<div class="table-scroll"><table><thead><tr>{head}</tr></thead>'
            f"<tbody>{''.join(body)}</tbody></table></div>{more}")


def render_html(report: Report, path: Path) -> Path:
    """生成单文件 HTML 报告。"""
    parts: List[str] = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>虚谷数据库巡检报告 {escape(report.host)}</title>",
        f"<style>{CSS}</style></head><body>",
        '<header><div class="wrap">',
        f"<h1>虚谷数据库集群巡检报告</h1>",
        '<div class="meta">',
        f"<span>数据库：{escape(str(report.host))}:{escape(str(report.port))}</span>",
        f"<span>用户：{escape(report.user)}</span>",
        f"<span>生成时间：{report.generated_at.strftime('%Y-%m-%d %H:%M')}</span>",
        f"<span>版本：{escape(report.version_text or '未获取')}</span>",
        "</div></div></header>",
        '<div class="wrap">',
    ]

    # 1 巡检结论
    parts.append("<h2>1 巡检结论</h2>")
    parts.append(f'<div class="summary">{escape(_summary(report))}</div>')

    # 结论等级说明：与 docx 报告保持一致，读者先分清等级再看结论
    parts.append("<h3>结论等级说明</h3>")
    parts.append('<div class="table-scroll"><table><thead><tr><th style="width:8%">等级</th>'
                 '<th style="width:22%">含义</th><th style="width:42%">典型场景</th>'
                 '<th style="width:12%">处理要求</th><th style="width:6%">本次</th>'
                 "</tr></thead><tbody>")
    for meaning, scene, action, status in (
        ("已发生故障，或存在直接影响业务可用性的风险",
         "节点状态异常或集群降级为只读、存储副本状态异常、表空间介质错误、"
         "错误日志命中 19002 或存在核心转储",
         "立即处理", STATUS_FAIL),
        ("指标已偏离正常范围，存在潜在风险",
         "授权临期、事务号差/连接数/内存占用超阈值、SGA 峰值偏高、使用 SWAP、"
         "长事务、等锁线程多、丢包增量大、失效对象、临时表空间过大、"
         "日志异常（事件/跟踪）、BINLOG 落后、备份过期、主机内存或磁盘超限、OOM",
         "尽快排查", STATUS_WARN),
        ("有优化空间，但不构成风险",
         "参数偏离建议值、连接集中在单节点、碎片率偏高、"
         "慢SQL 条数偏多、存在非 SYSDBA 的 DBA 级授权",
         "择机优化", STATUS_INFO),
        ("指标在合理范围内", "各项采集成功且未触发上述条件", "无需处理", STATUS_OK),
        ("未能采集到结果，不代表正常",
         "权限不足、语句超时、控制台返回异常", "人工确认", STATUS_SKIP),
    ):
        parts.append(
            f"<tr><td>{_badge(status)}</td><td>{escape(meaning)}</td>"
            f"<td>{escape(scene)}</td><td>{escape(action)}</td>"
            f"<td>{report.count(status)}</td></tr>"
        )
    parts.append("</tbody></table></div>")

    entries = sorted(((item.section, item.title, item.status, item.analysis)
                      for item in report.results), key=lambda e: _section_key(e[0]))
    rows = "".join(
        f"<tr><td>{escape(sec)} {escape(title)}</td><td>{_badge(status)}</td>"
        f"<td>{escape(analysis)}</td></tr>"
        for sec, title, status, analysis in entries
    )
    parts.append("<h3>分项检查结论</h3>")
    parts.append('<div class="table-scroll"><table><thead><tr><th style="width:22%">检查项</th>'
                 '<th style="width:8%">结果</th><th>说明</th></tr></thead>'
                 f"<tbody>{rows}</tbody></table></div>")

    # 2 数据库基本信息
    parts.append("<h2>2 数据库基本信息</h2>")
    for key in ("version", "objects", "storage", "license"):
        item = next((r for r in report.results if r.key == key), None)
        if item is None:
            continue
        parts.append(f'<div class="card"><h3>{escape(item.section)} {escape(item.title)}</h3>')
        parts.append(f'<div class="analysis">{escape(item.analysis)}</div>')
        for part in item.parts:
            if part.label:
                parts.append(f"<h3>{escape(part.label)}</h3>")
            parts.append(_part_html(part))
        parts.append("</div>")

    # 3 数据库健康检查
    parts.append("<h2>3 数据库健康检查</h2>")
    for item in sorted(report.results, key=lambda r: _section_key(r.section)):
        if not item.section.startswith("3."):
            continue
        parts.append(f'<div class="card"><h3>{escape(item.section)} {escape(item.title)}'
                     f"　{_badge(item.status)}</h3>")
        parts.append(f'<div class="analysis">{escape(item.analysis)}</div>')
        for part in item.parts:
            if part.error:
                parts.append(f'<p class="hint">执行未成功：{escape(part.error)}</p>')
            if part.label:
                parts.append(f"<h3>{escape(part.label)}</h3>")
            parts.append(_part_html(part))
        parts.append("</div>")

    # 4 主机与系统环境
    host_items = [r for r in report.results if r.section.startswith("4")]
    if host_items:
        parts.append("<h2>4 主机与系统环境</h2>")
        for item in host_items:
            parts.append(f'<div class="card"><h3>{escape(item.section)} {escape(item.title)}'
                         f"　{_badge(item.status)}</h3>")
            parts.append(f'<div class="analysis">{escape(item.analysis)}</div>')
            for part in item.parts:
                parts.append(_table_html(part.table))
            parts.append("</div>")

    parts.append(f'<footer>本报告由虚谷数据库巡检工具 {escape(report.version_text or "")} 生成</footer>')
    parts.append("</div></body></html>")

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(parts), encoding="utf-8")
    return path
