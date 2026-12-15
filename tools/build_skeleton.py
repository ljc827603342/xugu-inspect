"""维护者脚本：从模板生成报告骨架（assets/report_skeleton.docx）。

骨架 = 封面（日期用 @@DATE@@ 占位）+ 目录域（缓存条目）+ 正文插入点 @@BODY@@，
样式、页眉页脚、分节与编号全部来自模板。运行时只做字符串替换，不再依赖 python-docx。

仅维护骨架时需要此脚本（开发机跑一次即可），服务器上不需要。
用法：python tools/build_skeleton.py
"""
from __future__ import annotations

import sys
from copy import deepcopy
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from docx.text.paragraph import Paragraph

BASE = Path(__file__).resolve().parent.parent
TEMPLATE = BASE / "templates" / "虚谷数据库集群巡检报告模板.docx"
OUTPUT = BASE / "assets" / "report_skeleton.docx"

# 目录缓存与运行时共用同一来源，避免模板维护时重新写入已删除或改号的旧章节。
sys.path.insert(0, str(BASE))
from datetime import datetime
from xginspect.report import CheckResult, Report, toc_entries
from xginspect.runner import plan_items

CHAPTERS = toc_entries(Report(
    "", "", "", datetime.min, "",
    [CheckResult("", section, title, "", "skip", "") for section, title in plan_items()]))


def find_anchor(doc) -> Paragraph:
    heading_styles = {"XUGU 一级标题", "XUGU二级标题", "XUGU 三级标题"}
    last_sect = None
    for paragraph in doc.paragraphs:
        style_name = paragraph.style.name if paragraph.style is not None else ""
        if style_name in heading_styles:
            if last_sect is not None:
                return last_sect
            break
        ppr = paragraph._p.find(qn("w:pPr"))
        if ppr is not None and ppr.find(qn("w:sectPr")) is not None:
            last_sect = paragraph
    if last_sect is None:
        raise SystemExit("模板结构异常：找不到目录页分节符")
    return last_sect


def clear_after(doc, anchor: Paragraph) -> None:
    body = doc.element.body
    sect = body.find(qn("w:sectPr"))
    # 正文页脚（页码）挂在旧正文的分节符上，先搬到 body 级 sectPr
    node = anchor._p.getnext()
    carry = None
    while node is not None and node is not sect:
        if node.tag == qn("w:p"):
            ppr = node.find(qn("w:pPr"))
            candidate = ppr.find(qn("w:sectPr")) if ppr is not None else None
            if candidate is not None and candidate.find(qn("w:footerReference")) is not None:
                carry = candidate
                break
        node = node.getnext()
    if carry is not None:
        for tag in ("w:footerReference", "w:headerReference"):
            for element in carry.findall(qn(tag)):
                sect.insert(0, deepcopy(element))
        pg_num = carry.find(qn("w:pgNumType"))
        if pg_num is not None and sect.find(qn("w:pgNumType")) is None:
            cols = sect.find(qn("w:cols"))
            if cols is not None:
                cols.addprevious(deepcopy(pg_num))
            else:
                sect.append(deepcopy(pg_num))

    node = anchor._p.getnext()
    while node is not None and node is not sect:
        nxt = node.getnext()
        body.remove(node)
        node = nxt


def remove_old_toc(anchor: Paragraph, toc_style_ids) -> None:
    node = anchor._p.getprevious()
    while node is not None and node.tag == qn("w:p"):
        ppr = node.find(qn("w:pPr"))
        pstyle = ppr.find(qn("w:pStyle")) if ppr is not None else None
        style_id = pstyle.get(qn("w:val")) if pstyle is not None else ""
        text = "".join(t.text or "" for t in node.findall(".//" + qn("w:t"))).strip()
        layout_tags = ("w:sectPr", "w:drawing", "w:pict", "w:br")
        blank = not text and not any(node.find(".//" + qn(tag)) is not None for tag in layout_tags)
        if style_id in toc_style_ids or blank:
            nxt = node.getprevious()
            node.getparent().remove(node)
            node = nxt
            continue
        break


def add_field_char(paragraph: Paragraph, kind: str) -> None:
    run = paragraph.add_run()
    element = OxmlElement("w:fldChar")
    element.set(qn("w:fldCharType"), kind)
    run._r.append(element)


def add_instr(paragraph: Paragraph, text: str) -> None:
    run = paragraph.add_run()
    element = OxmlElement("w:instrText")
    element.set(qn("xml:space"), "preserve")
    element.text = text
    run._r.append(element)


def rebuild_toc(doc, anchor: Paragraph) -> None:
    toc_style_ids = {doc.styles[f"toc {n}"].style_id for n in range(1, 10)
                     if f"toc {n}" in doc.styles}
    remove_old_toc(anchor, toc_style_ids)
    paragraphs = []
    first = True
    for level, number, title in CHAPTERS:
        paragraph = doc.add_paragraph(style=f"toc {level}")
        anchor._p.addprevious(paragraph._p)
        paragraphs.append(paragraph)
        if first:
            add_field_char(paragraph, "begin")
            add_instr(paragraph, ' TOC \\o "1-2" \\h \\u ')
            add_field_char(paragraph, "separate")
            first = False
        paragraph.add_run(number)
        paragraph.add_run("\t")
        paragraph.add_run(title)
    if paragraphs:
        add_field_char(paragraphs[-1], "end")


def set_cover_date(doc) -> None:
    for paragraph in doc.paragraphs[:10]:
        if not paragraph.text.startswith("发布日期"):
            continue
        old_runs = list(paragraph.runs)
        for run in old_runs:
            paragraph._p.remove(run._r)
        label = paragraph.add_run("发布日期  ")
        label.bold = True
        label.font.size = Pt(12)
        value = paragraph.add_run("@@DATE@@")
        value.font.size = Pt(12)
        return


def main() -> int:
    if not TEMPLATE.exists():
        print(f"模板不存在：{TEMPLATE}")
        return 1
    doc = Document(str(TEMPLATE))
    set_cover_date(doc)

    anchor = find_anchor(doc)
    clear_after(doc, anchor)
    rebuild_toc(doc, anchor)

    marker = doc.add_paragraph(style="XUGU正文")
    anchor._p.addnext(marker._p)
    marker.add_run("@@BODY@@").font.size = Pt(10.5)

    # 不要设置 w:updateFields：带该标记的文档打开时 Word 会提示
    # “该文档包含的域可能引用了其他文件，是否更新这些域？”。
    # 运行时默认保留静态目录；仅 --toc-update 会要求 Word 更新域。
    settings = doc.settings.element
    for existing in settings.findall(qn("w:updateFields")):
        settings.remove(existing)

    # 删除示例正文不会自动删除其图片关系。只处理主文档不再引用的图片；
    # 页眉、页脚等其他部件的关系独立保留。
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    used = {value for node in doc.element.iter() for value in node.attrib.values()}
    for rid, rel in list(doc.part.rels.items()):
        if rel.reltype == RT.IMAGE and rid not in used:
            doc.part.drop_rel(rid)

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(OUTPUT))
    print(f"骨架已生成：{OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
