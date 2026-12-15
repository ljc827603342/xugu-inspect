"""生成 WordprocessingML 片段（纯标准库）。

运行环境不安装 python-docx，因此正文由本模块拼 XML，再注入到预生成的骨架 docx。
"""
from __future__ import annotations

from typing import Optional, Sequence
from xml.sax.saxutils import escape

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

# 状态色：同时支持状态码与中文标签（表格里放的是「正常/警告」这类中文）
STATUS_COLOR = {
    "ok": "2E7D32", "正常": "2E7D32",       # 绿
    "info": "1F6FB2", "建议": "1F6FB2",     # 蓝
    "warn": "B8860B", "警告": "B8860B",     # 黄
    "fail": "C00000", "异常": "C00000",     # 红
    "skip": "808080", "未执行": "808080",   # 灰
}

FONT_BODY = "宋体"
FONT_HEAD = "微软雅黑"
FONT_CODE = "Consolas"

# 正文样式的缩进是“2 字符”（firstLineChars），只写 firstLine 清不掉，
# 会导致表格单元格里也带首行缩进、把短文本挤成两行，因此两个属性都要显式写。
_INDENT_BODY = 'w:firstLineChars="0" w:firstLine="480"'
_INDENT_NONE = ('w:firstLineChars="0" w:firstLine="0" '
                'w:leftChars="0" w:left="0" w:rightChars="0" w:right="0"')


def _run(text: str, font: str, size_half_points: int, bold: bool = False,
         color: Optional[str] = None) -> str:
    rpr = [
        f'<w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:eastAsia="{font}" w:hint="eastAsia"/>',
    ]
    if bold:
        rpr.append("<w:b/><w:bCs/>")
    if color:
        rpr.append(f'<w:color w:val="{color}"/>')
    rpr.append(f'<w:sz w:val="{size_half_points}"/><w:szCs w:val="{size_half_points}"/>')
    # 文本里的换行转成 <w:br/>，表格单元格才能按行排版
    body = "<w:br/>".join(
        f'<w:t xml:space="preserve">{escape(part)}</w:t>'
        for part in str(text).split("\n")
    )
    return f"<w:r><w:rPr>{''.join(rpr)}</w:rPr>{body}</w:r>"


class DocBuilder:
    """按骨架里已有的样式 ID 组装正文。"""

    def __init__(self, styles: dict):
        self.styles = styles
        self.parts: list[str] = []

    # ---------- 基础块 ----------
    def paragraph(self, text: str, *, indent: bool = True, bold: bool = False,
                  size: float = 10.5, color: Optional[str] = None,
                  space_after: int = 120, keep_next: bool = False) -> None:
        style = self.styles["body"]
        ppr = [f'<w:pStyle w:val="{style}"/>']
        if keep_next:
            ppr.append("<w:keepNext/>")
        ppr.append(f'<w:spacing w:before="0" w:after="{space_after}" w:line="360" w:lineRule="auto"/>')
        ppr.append(f'<w:ind {_INDENT_BODY if indent else _INDENT_NONE}/>')
        self.parts.append(
            f"<w:p><w:pPr>{''.join(ppr)}</w:pPr>"
            f"{_run(text, FONT_BODY, int(round(size * 2)), bold, color)}</w:p>"
        )

    def heading(self, level: int, text: str, *, numbered: bool = True) -> None:
        style = self.styles[f"h{level}"]
        size = {1: 20, 2: 15, 3: 12.5}[level]
        num = self._numbering(level) if numbered else '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr>'
        self.parts.append(
            f'<w:p><w:pPr><w:pStyle w:val="{style}"/>{num}<w:keepNext/></w:pPr>'
            f"{_run(text, FONT_HEAD, int(round(size * 2)), True)}</w:p>"
        )

    def _numbering(self, level: int) -> str:
        """显式写出多级编号：三级标题在骨架样式里没写 ilvl，必须补上才能编成 2.3.1。"""
        entry = self.styles.get("_numbering", {}).get(f"h{level}")
        if not entry:
            return ""
        num_id, ilvl = entry
        return f'<w:numPr><w:ilvl w:val="{ilvl}"/><w:numId w:val="{num_id}"/></w:numPr>'

    def code(self, text: str, max_lines: int = 40) -> None:
        lines = text.strip("\n").splitlines()
        truncated = len(lines) > max_lines
        lines = lines[:max_lines]
        ppr = (
            '<w:spacing w:before="60" w:after="120" w:line="240" w:lineRule="auto"/>'
            '<w:keepLines/>'
            '<w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/>'
            f'<w:ind {_INDENT_NONE}/>'
        )
        runs = []
        for idx, line in enumerate(lines):
            if idx:
                runs.append("<w:r><w:br/></w:r>")
            runs.append(_run(line, FONT_CODE, 17))
        self.parts.append(f"<w:p><w:pPr>{ppr}</w:pPr>{''.join(runs)}</w:p>")
        if truncated:
            self.paragraph(f"……（原始输出共 {len(text.splitlines())} 行，此处仅展示前 {max_lines} 行）",
                           indent=False, size=9, color="808080")

    def table(self, columns: Sequence[str], rows: Sequence[Sequence[str]],
              *, widths: Optional[Sequence[float]] = None,
              status_column: Optional[int] = None, total_twips: int = 8306) -> None:
        count = len(columns)
        if widths:
            scale = sum(widths)
            col_widths = [int(total_twips * w / scale) for w in widths]
        else:
            col_widths = [int(total_twips / count)] * count
        font_half = 15 if count >= 9 else 17  # 15 = 7.5pt，17 = 8.5pt

        grid = "".join(f'<w:gridCol w:w="{w}"/>' for w in col_widths)
        out = [
            "<w:tbl>",
            '<w:tblPr><w:tblStyle w:val="%s"/>' % self.styles["table"],
            f'<w:tblW w:type="dxa" w:w="{total_twips}"/>',
            '<w:jc w:val="center"/><w:tblLayout w:type="fixed"/>',
            '<w:tblCellMar><w:left w:w="85" w:type="dxa"/><w:right w:w="85" w:type="dxa"/></w:tblCellMar>',
            '<w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" w:firstColumn="0" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/>',
            "</w:tblPr>",
            f"<w:tblGrid>{grid}</w:tblGrid>",
        ]

        def cell(text: str, width: int, header: bool, status: Optional[str]) -> str:
            shade = '<w:shd w:val="clear" w:color="auto" w:fill="DEEAF6"/>' if header else ""
            color = STATUS_COLOR.get(status or "") if status else None
            run = _run(str(text), FONT_BODY, font_half, header, color)
            # 表头单元格加 keepNext，避免表头单独留在页尾、数据行翻到下一页
            keep = "<w:keepNext/>" if header else ""
            return (
                f'<w:tc><w:tcPr><w:tcW w:type="dxa" w:w="{width}"/>{shade}</w:tcPr>'
                f'<w:p><w:pPr>{keep}<w:spacing w:before="20" w:after="20" w:line="240" w:lineRule="auto"/>'
                f'<w:ind {_INDENT_NONE}/></w:pPr>'
                f"{run}</w:p></w:tc>"
            )

        out.append('<w:tr><w:trPr><w:cantSplit/><w:tblHeader/></w:trPr>')
        out.extend(cell(name, col_widths[i], True, None) for i, name in enumerate(columns))
        out.append("</w:tr>")

        for values in rows:
            # 多行内容的行不锁死，避免整行被挤到下一页
            guard = "" if any("\n" in str(value) for value in values) else "<w:cantSplit/>"
            out.append(f"<w:tr><w:trPr>{guard}</w:trPr>")
            for idx in range(count):
                value = values[idx] if idx < len(values) else ""
                status = value if status_column == idx else None
                out.append(cell(value, col_widths[idx], False, status))
            out.append("</w:tr>")
        out.append("</w:tbl>")
        out.append('<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="120" w:lineRule="auto"/></w:pPr></w:p>')
        self.parts.extend(out)

    def spacer(self) -> None:
        self.parts.append('<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="120" w:lineRule="auto"/></w:pPr></w:p>')

    def xml(self) -> str:
        return "".join(self.parts)
