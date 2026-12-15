"""把正文 XML 注入预生成的骨架 docx（纯标准库，无需 python-docx）。"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
STYLE_NAMES = {
    "h1": "XUGU 一级标题",
    "h2": "XUGU二级标题",
    "h3": "XUGU 三级标题",
    "body": "XUGU正文",
    "table": "Table Grid",
}
BODY_MARKER = re.compile(r"<w:p\b[^>]*>(?:(?!</w:p>).)*?@@BODY@@(?:(?!</w:p>).)*?</w:p>", re.S)
_UPDATE_FIELDS = re.compile(r"<w:updateFields[^>]*/>")
# 目录域所在段落，以及域结尾段落
_TOC_PARA = re.compile(r"<w:p\b[^>]*>(?:(?!</w:p>).)*?TOC\s+\\o.*?</w:p>", re.S)
_TOC_BEGIN_RUNS = re.compile(
    r"<w:r><w:fldChar w:fldCharType=\"begin\"/></w:r>.*?<w:r><w:fldChar w:fldCharType=\"separate\"/></w:r>",
    re.S)
_FLD_CHAR = re.compile(r'<w:fldChar w:fldCharType="(begin|end)"/>')


class SkeletonError(RuntimeError):
    pass


class Skeleton:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.exists():
            raise SkeletonError(f"报告骨架不存在：{self.path}")
        with zipfile.ZipFile(self.path) as zf:
            self.entries = [(info.filename, zf.read(info.filename)) for info in zf.infolist()]
        self.parts = dict(self.entries)
        document = self.parts.get("word/document.xml")
        styles_xml = self.parts.get("word/styles.xml")
        if document is None or styles_xml is None:
            raise SkeletonError("骨架 docx 缺少 document.xml 或 styles.xml")
        self.document_xml = document.decode("utf-8")
        self.styles = self._parse_styles(styles_xml)

    @staticmethod
    def _parse_styles(styles_xml: bytes) -> dict:
        root = ElementTree.fromstring(styles_xml)
        by_name = {}
        elements = {}
        for style in root.findall(W_NS + "style"):
            style_id = style.get(W_NS + "styleId")
            name_el = style.find(W_NS + "name")
            if not style_id:
                continue
            elements[style_id] = style
            if name_el is not None:
                by_name[name_el.get(W_NS + "val")] = style_id
        missing = [name for name in STYLE_NAMES.values() if name not in by_name]
        if missing:
            raise SkeletonError(f"骨架缺少样式：{', '.join(missing)}")
        styles = {key: by_name[name] for key, name in STYLE_NAMES.items()}
        styles["_numbering"] = Skeleton._parse_numbering(elements, by_name)
        # 模板可能用数字作为样式 ID，显示名称才是 toc 1 / toc 2。
        normalized = {name.lower().replace(" ", ""): sid for name, sid in by_name.items() if name}
        styles["_toc"] = {level: normalized.get(f"toc{level}", f"TOC{level}") for level in (1, 2)}
        return styles

    @staticmethod
    def _parse_numbering(elements: dict, by_name: dict) -> dict:
        """取出各级标题的 (numId, ilvl)；三级标题样式未写 ilvl 时按层级补 2。"""
        numbering = {}
        for key, default_ilvl in (("h1", 0), ("h2", 1), ("h3", 2)):
            style = elements.get(by_name.get(STYLE_NAMES.get(key, ""), ""))
            if style is None:
                continue
            num_id, ilvl = None, default_ilvl
            ppr = style.find(W_NS + "pPr")
            numpr = ppr.find(W_NS + "numPr") if ppr is not None else None
            if numpr is not None:
                num_el = numpr.find(W_NS + "numId")
                lvl_el = numpr.find(W_NS + "ilvl")
                if num_el is not None:
                    num_id = num_el.get(W_NS + "val")
                if lvl_el is not None:
                    ilvl = int(lvl_el.get(W_NS + "val"))
            if num_id and num_id != "0":
                numbering[key] = (num_id, ilvl)
        return numbering

    @staticmethod
    def _prepare_settings(xml: str, update_toc: bool) -> str:
        """控制是否在打开时更新域。

        - update_toc=False（默认）：保留预置的静态目录，打开无提示，但没有页码。
        - update_toc=True：Word 打开时重建目录，带页码；代价是弹一次
          “该文档包含的域可能引用了其他文件”。
        """
        xml = _UPDATE_FIELDS.sub("", xml)
        if update_toc:
            xml = xml.replace("</w:settings>", '<w:updateFields w:val="true"/></w:settings>')
        return xml

    @staticmethod
    def _toc_end(xml: str, start: int):
        """start 在目录域的 separate 之后，返回配对的 end 标记位置。"""
        depth = 1
        for match in _FLD_CHAR.finditer(xml, start):
            if match.group(1) == "begin":
                depth += 1
                continue
            depth -= 1
            if depth > 0:
                continue
            return match.start()
        return None

    @staticmethod
    def _rewrite_toc(xml: str, entries, toc_styles=None) -> str:
        """用静态条目重写目录域的缓存结果。

        Word 弹“该文档包含的域可能引用了其他文件”，是因为文档要求“打开时更新域”
        （w:updateFields，或域的 w:dirty）。这里把域结果预置成章节清单、
        且不要求打开时更新，打开即无提示；用户仍可手动 F9 更新出页码。
        """
        if not entries:
            return xml
        head = _TOC_PARA.search(xml)
        if head is None:
            return xml
        begin_runs = _TOC_BEGIN_RUNS.search(head.group(0))
        if begin_runs is None:
            return xml
        end = Skeleton._toc_end(xml, head.start() + begin_runs.end())
        if end is None:
            return xml
        tail = xml.find("</w:p>", end)
        if tail < 0:
            return xml
        # 同一段中，end 之前的旧目录文字应清掉，end 之后的正文或书签应保留。
        closing = "<w:r>" + xml[end:tail]

        def runs(number: str, title: str) -> str:
            return ('<w:r><w:t xml:space="preserve">%s</w:t></w:r>'
                    '<w:r><w:tab/></w:r>'
                    '<w:r><w:t xml:space="preserve">%s</w:t></w:r>'
                    % (escape(number), escape(title)))

        def para(level: int, inner: str) -> str:
            style = (toc_styles or {}).get(level, "TOC1" if level == 1 else "TOC2")
            style = escape(style, {'"': "&quot;"})
            # 目录样式本身没有制表位，显式给一个左制表位，避免编号和标题黏在一起
            tab = 900 if level == 1 else 1500
            return ('<w:p><w:pPr><w:pStyle w:val="%s"/>'
                    '<w:tabs><w:tab w:val="left" w:pos="%d"/></w:tabs></w:pPr>%s</w:p>'
                    % (style, tab, inner))

        blocks = []
        for i, (level, number, title) in enumerate(entries):
            inner = runs(number, title)
            if i == 0:
                inner = begin_runs.group(0) + inner
            if i == len(entries) - 1:
                inner += closing
            blocks.append(para(level, inner))

        return xml[:head.start()] + "".join(blocks) + xml[tail + len("</w:p>"):]

    def render(self, body_xml: str, date_text: str, output: Path,
               toc_entries=None, update_toc: bool = False) -> Path:
        document = self.document_xml.replace("@@DATE@@", escape(date_text))
        if not BODY_MARKER.search(document):
            raise SkeletonError("骨架中未找到 @@BODY@@ 插入点")
        document = BODY_MARKER.sub(lambda _match: body_xml, document, count=1)
        document = self._rewrite_toc(document, toc_entries or [], self.styles.get("_toc"))

        output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in self.entries:
                if name == "word/document.xml":
                    data = document.encode("utf-8")
                elif name == "word/settings.xml":
                    data = self._prepare_settings(
                        data.decode("utf-8"), update_toc).encode("utf-8")
                zf.writestr(name, data)
        return output
