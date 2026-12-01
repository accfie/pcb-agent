#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 Markdown 设计报告转成 Word（.docx）。

只覆盖报告里实际用到的语法：# 标题、段落、表格、代码块、列表、引用、粗体、分隔线。
不追求通用，追求"打开就能交"。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor, Cm

EAST = "宋体"
EAST_HEAD = "黑体"
MONO = "Consolas"
LATIN = "Times New Roman"


def _set_run(run, size=10.5, bold=False, east=EAST, latin=LATIN, mono=False):
    run.font.size = Pt(size)
    run.font.bold = bold
    name = MONO if mono else latin
    run.font.name = name
    rpr = run._element.get_or_add_rPr()
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.append(fonts)
    fonts.set(qn("w:ascii"), name)
    fonts.set(qn("w:hAnsi"), name)
    fonts.set(qn("w:eastAsia"), MONO if mono else east)


def _shade(cell_or_par, hex_color):
    """给单元格或段落加底色。"""
    el = cell_or_par._element
    pr = el.find(qn("w:tcPr")) if el.tag.endswith("tc") else el.get_or_add_pPr()
    if pr is None:
        pr = OxmlElement("w:tcPr")
        el.append(pr)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color)
    pr.append(shd)


BOLD_RE = re.compile(r"\*\*(.+?)\*\*|`([^`]+)`")


def _add_rich(par, text, size=10.5, base_bold=False):
    """处理 **粗体** 与 `行内代码`。"""
    pos = 0
    for m in BOLD_RE.finditer(text):
        if m.start() > pos:
            _set_run(par.add_run(text[pos:m.start()]), size=size, bold=base_bold)
        if m.group(1) is not None:
            _set_run(par.add_run(m.group(1)), size=size, bold=True)
        else:
            _set_run(par.add_run(m.group(2)), size=size - 0.5, mono=True)
        pos = m.end()
    if pos < len(text):
        _set_run(par.add_run(text[pos:]), size=size, bold=base_bold)


def _split_row(line):
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip() for c in line.split("|")]


def convert(md_path: Path, docx_path: Path) -> None:
    lines = md_path.read_text(encoding="utf-8").splitlines()
    doc = Document()

    # 页面与正文默认样式
    sec = doc.sections[0]
    sec.top_margin = Cm(2.4)
    sec.bottom_margin = Cm(2.4)
    sec.left_margin = Cm(2.6)
    sec.right_margin = Cm(2.6)
    normal = doc.styles["Normal"]
    normal.font.name = LATIN
    normal.font.size = Pt(10.5)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), EAST)

    i = 0
    while i < len(lines):
        raw = lines[i]
        line = raw.rstrip()

        # 代码块
        if line.strip().startswith("```"):
            i += 1
            buf = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            for code_line in buf or [""]:
                par = doc.add_paragraph()
                par.paragraph_format.space_before = Pt(0)
                par.paragraph_format.space_after = Pt(0)
                par.paragraph_format.left_indent = Cm(0.4)
                _shade(par, "F2F2F2")
                _set_run(par.add_run(code_line if code_line else " "), size=9, mono=True)
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
            continue

        # 表格
        if line.startswith("|") and i + 1 < len(lines) and re.match(r"^\|[\s:\-|]+\|$", lines[i + 1].strip()):
            header = _split_row(line)
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_split_row(lines[i]))
                i += 1
            table = doc.add_table(rows=1, cols=len(header))
            table.style = "Table Grid"
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            for idx, text in enumerate(header):
                cell = table.rows[0].cells[idx]
                cell.text = ""
                par = cell.paragraphs[0]
                par.alignment = WD_ALIGN_PARAGRAPH.CENTER
                _add_rich(par, text, size=9.5, base_bold=True)
                _shade(cell, "EDEDED")
            for row in rows:
                cells = table.add_row().cells
                for idx, text in enumerate(row[: len(header)]):
                    cells[idx].text = ""
                    par = cells[idx].paragraphs[0]
                    _add_rich(par, text, size=9.5)
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
            continue

        # 标题
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            level = len(m.group(1))
            text = m.group(2).strip()
            par = doc.add_paragraph()
            if level == 1:
                par.alignment = WD_ALIGN_PARAGRAPH.CENTER
                par.paragraph_format.space_before = Pt(6)
                par.paragraph_format.space_after = Pt(14)
                _set_run(par.add_run(text), size=18, bold=True, east=EAST_HEAD, latin=EAST_HEAD)
            elif level == 2:
                par.paragraph_format.space_before = Pt(12)
                par.paragraph_format.space_after = Pt(6)
                _set_run(par.add_run(text), size=14, bold=True, east=EAST_HEAD, latin=EAST_HEAD)
            elif level == 3:
                par.paragraph_format.space_before = Pt(8)
                par.paragraph_format.space_after = Pt(4)
                _set_run(par.add_run(text), size=12, bold=True, east=EAST_HEAD, latin=EAST_HEAD)
            else:
                par.paragraph_format.space_before = Pt(6)
                par.paragraph_format.space_after = Pt(3)
                _set_run(par.add_run(text), size=10.5, bold=True, east=EAST_HEAD, latin=EAST_HEAD)
            i += 1
            continue

        # 分隔线
        if re.match(r"^\s*---+\s*$", line):
            par = doc.add_paragraph()
            par.paragraph_format.space_before = Pt(2)
            par.paragraph_format.space_after = Pt(2)
            ppr = par._element.get_or_add_pPr()
            bdr = OxmlElement("w:pBdr")
            bottom = OxmlElement("w:bottom")
            bottom.set(qn("w:val"), "single")
            bottom.set(qn("w:sz"), "6")
            bottom.set(qn("w:color"), "BFBFBF")
            bdr.append(bottom)
            ppr.append(bdr)
            i += 1
            continue

        # 空行
        if not line.strip():
            i += 1
            continue

        # 引用
        if line.strip().startswith(">"):
            par = doc.add_paragraph()
            par.paragraph_format.left_indent = Cm(0.8)
            par.paragraph_format.space_before = Pt(3)
            par.paragraph_format.space_after = Pt(3)
            _add_rich(par, line.strip().lstrip("> "), size=10)
            for run in par.runs:
                run.font.italic = True
                run.font.color.rgb = RGBColor(0x44, 0x44, 0x44)
            i += 1
            continue

        # 无序列表
        m = re.match(r"^(\s*)[-*]\s+(.*)$", raw)
        if m:
            indent = len(m.group(1)) // 2
            par = doc.add_paragraph(style="List Bullet")
            par.paragraph_format.left_indent = Cm(0.75 + 0.6 * indent)
            par.paragraph_format.space_after = Pt(2)
            _add_rich(par, m.group(2), size=10.5)
            i += 1
            continue

        # 有序列表
        m = re.match(r"^(\s*)(\d+)\.\s+(.*)$", raw)
        if m:
            par = doc.add_paragraph(style="List Number")
            par.paragraph_format.left_indent = Cm(0.75)
            par.paragraph_format.space_after = Pt(2)
            _add_rich(par, m.group(3), size=10.5)
            i += 1
            continue

        # 普通段落
        par = doc.add_paragraph()
        par.paragraph_format.space_after = Pt(6)
        par.paragraph_format.line_spacing = 1.35
        par.paragraph_format.first_line_indent = Pt(0)
        _add_rich(par, line.strip(), size=10.5)
        i += 1

    docx_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(docx_path))


if __name__ == "__main__":
    src = Path(sys.argv[1] if len(sys.argv) > 1 else "deliverables/设计报告.md")
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else src.with_suffix(".docx")
    convert(src, dst)
    print("[ OK ] %s" % dst)
