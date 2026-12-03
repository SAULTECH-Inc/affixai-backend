"""Structured, best-effort PDF editing helpers.

PDF pages store positioned glyphs instead of semantic paragraphs. We therefore
reconstruct a Word-like document model with pdf2docx, expose that model as safe
HTML for the editor, and reflow the edited structure into a new PDF. The
uploaded PDF remains the source document and is never modified in place.
"""
from __future__ import annotations

import base64
import binascii
import io
import re
from dataclasses import dataclass, field
from html import escape
from html.parser import HTMLParser
from typing import Any


def _docx_run_html(run: Any, document: Any) -> str:
    """Render one python-docx run, including inline images, as editor HTML."""
    fragments: list[str] = []
    text = escape(run.text or "").replace("\n", "<br>")
    if text:
        run_styles: list[str] = []
        if run.font.size is not None:
            run_styles.append(f"font-size: {run.font.size.pt:g}pt")
        font_name = (run.font.name or "").strip()
        allowed_fonts = {
            "arial", "calibri", "times new roman", "georgia", "verdana",
            "courier new", "tahoma", "trebuchet ms",
        }
        if font_name.lower() in allowed_fonts:
            run_styles.append(f"font-family: {font_name}")
        if run_styles:
            text = f'<span style="{"; ".join(run_styles)}">{text}</span>'
        if run.bold:
            text = f"<strong>{text}</strong>"
        if run.italic:
            text = f"<em>{text}</em>"
        if run.underline:
            text = f"<u>{text}</u>"
        if run.font.strike:
            text = f"<s>{text}</s>"
        color = run.font.color.rgb if run.font.color else None
        if color:
            text = f'<span style="color: #{color}">{text}</span>'
        fragments.append(text)

    # python-docx exposes inline image relationships through the DrawingML
    # blip embedded in a run. Export the bytes as data URLs so drafts do not
    # depend on temporary conversion files.
    try:
        for blip in run._element.xpath(".//a:blip"):
            rel_id = blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
            part = document.part.related_parts.get(rel_id) if rel_id else None
            if not part:
                continue
            mime = part.content_type or "image/png"
            if not mime.startswith("image/"):
                continue
            encoded = base64.b64encode(part.blob).decode("ascii")
            fragments.append(f'<img src="data:{mime};base64,{encoded}" alt="" />')
    except Exception:
        # A decorative or unsupported DrawingML object should not prevent the
        # rest of a source PDF from becoming editable.
        pass
    return "".join(fragments)


def _docx_paragraph_html(paragraph: Any, document: Any) -> str:
    text = "".join(_docx_run_html(run, document) for run in paragraph.runs)
    if not text.strip():
        return "<p><br></p>"

    style_name = (paragraph.style.name or "").lower() if paragraph.style else ""
    heading = re.search(r"heading\s*([1-6])", style_name)
    if heading:
        tag = f"h{heading.group(1)}"
    elif "title" == style_name:
        tag = "h1"
    else:
        sizes = [run.font.size.pt for run in paragraph.runs if run.font.size is not None]
        max_size = max(sizes, default=0)
        nonempty_runs = [run for run in paragraph.runs if run.text.strip()]
        is_bold = bool(nonempty_runs) and all(run.bold for run in nonempty_runs)
        tag = "h1" if max_size >= 20 and is_bold else "h2" if max_size >= 15 and is_bold else "p"

    styles: list[str] = []
    alignment = paragraph.alignment
    if alignment is not None:
        alignments = {0: "left", 1: "center", 2: "right", 3: "justify"}
        if int(alignment) in alignments:
            styles.append(f"text-align: {alignments[int(alignment)]}")
    style_attr = f' style="{"; ".join(styles)}"' if styles else ""

    # pdf2docx marks reconstructed list paragraphs with Word list styles.
    # Preserve the list shape; exact numbering formats and nesting are a
    # best-effort reconstruction from the source PDF.
    if "list" in style_name:
        list_tag = "ol" if any(key in style_name for key in ("number", "decimal")) else "ul"
        return f"<{list_tag}><li>{text}</li></{list_tag}>"
    return f"<{tag}{style_attr}>{text}</{tag}>"


def pdf_to_editor_html(pdf_bytes: bytes) -> str:
    """Reconstruct a PDF as editable HTML using pdf2docx + python-docx."""
    from docx import Document as DocxDocument
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    from app.common.services.document_processing import pdf_to_docx

    converted = pdf_to_docx(pdf_bytes)
    document = DocxDocument(io.BytesIO(converted))
    blocks: list[str] = []
    for child in document.element.body.iterchildren():
        if isinstance(child, CT_P):
            blocks.append(_docx_paragraph_html(Paragraph(child, document), document))
        elif isinstance(child, CT_Tbl):
            table = Table(child, document)
            rows: list[str] = []
            for row_index, row in enumerate(table.rows):
                cells = []
                for cell in row.cells:
                    cell_html = "".join(
                        _docx_paragraph_html(paragraph, document)
                        for paragraph in cell.paragraphs
                    )
                    cells.append(f"<td>{cell_html or '<p><br></p>'}</td>")
                rows.append(f"<tr>{''.join(cells)}</tr>")
            blocks.append(f"<table><tbody>{''.join(rows)}</tbody></table>")

    content = "".join(blocks).strip()
    if not content:
        content = "<p><br></p>"
    return sanitize_editor_html(content)


# Only the structures our editor and PDF renderer understand are retained.
_ALLOWED_TAGS = {
    "p", "div", "span", "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "u", "s", "strike", "br", "hr",
    "ul", "ol", "li", "blockquote", "table", "thead", "tbody",
    "tr", "td", "th", "img", "a",
}
_VOID_TAGS = {"br", "hr", "img"}
_SAFE_STYLE_PROPERTIES = {
    "color", "background-color", "font-family", "font-size", "font-weight",
    "font-style", "text-align", "text-decoration", "width", "height",
    "vertical-align", "border", "border-color", "border-width",
}


def _safe_style(raw: str) -> str:
    declarations: list[str] = []
    for declaration in raw.split(";"):
        if ":" not in declaration:
            continue
        key, value = declaration.split(":", 1)
        key, value = key.strip().lower(), value.strip()
        if key not in _SAFE_STYLE_PROPERTIES or not value or len(value) > 100:
            continue
        if any(token in value.lower() for token in ("url(", "expression(", "javascript:", "<", ">", "{")):
            continue
        declarations.append(f"{key}: {escape(value, quote=True)}")
    return "; ".join(declarations)


class _SafeHtmlParser(HTMLParser):
    """Allowlist sanitizer that retains text and strips active HTML content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.output: list[str] = []
        self.open_tags: list[str] = []
        self.drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "iframe", "object", "svg", "math"}:
            self.drop_depth += 1
            return
        if self.drop_depth or tag not in _ALLOWED_TAGS:
            return
        safe_attrs: list[str] = []
        for key, value in attrs:
            if value is None:
                continue
            key = key.lower()
            value = value.strip()
            if key == "style":
                style = _safe_style(value)
                if style:
                    safe_attrs.append(f'style="{style}"')
            elif tag == "img" and key == "src" and re.fullmatch(
                r"data:image/(?:png|jpeg|jpg|gif|bmp);base64,[A-Za-z0-9+/=\s]+",
                value,
                re.I,
            ):
                if len(value) <= 5 * 1024 * 1024:
                    safe_attrs.append(f'src="{escape(value, quote=True)}"')
            elif tag == "img" and key in {"alt", "width", "height"}:
                if key == "alt" or re.fullmatch(r"\d{1,4}(?:px|%)?", value):
                    safe_attrs.append(f'{key}="{escape(value, quote=True)}"')
            elif tag == "a" and key == "href" and value.lower().startswith(("https://", "http://", "mailto:")):
                safe_attrs.append(f'href="{escape(value, quote=True)}"')
        attr_text = " " + " ".join(safe_attrs) if safe_attrs else ""
        if tag in _VOID_TAGS:
            self.output.append(f"<{tag}{attr_text}>")
        else:
            self.output.append(f"<{tag}{attr_text}>")
            self.open_tags.append(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "iframe", "object", "svg", "math"} and self.drop_depth:
            self.drop_depth -= 1
            return
        if self.drop_depth or tag not in self.open_tags:
            return
        while self.open_tags:
            current = self.open_tags.pop()
            self.output.append(f"</{current}>")
            if current == tag:
                break

    def handle_data(self, data: str) -> None:
        if not self.drop_depth:
            self.output.append(escape(data))

    def close(self) -> None:
        super().close()
        while self.open_tags:
            self.output.append(f"</{self.open_tags.pop()}>")


def sanitize_editor_html(value: str) -> str:
    parser = _SafeHtmlParser()
    parser.feed(value or "")
    parser.close()
    clean = "".join(parser.output).strip()
    return clean or "<p><br></p>"


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[Any] = field(default_factory=list)


class _TreeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, {key: value or "" for key, value in attrs})
        self.stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)


def _reportlab_inline(node: Any) -> str:
    from xml.sax.saxutils import escape as xml_escape

    if isinstance(node, str):
        return xml_escape(node)
    tag = node.tag
    content = "".join(_reportlab_inline(child) for child in node.children)
    if tag == "br":
        return "<br/>"
    if tag in {"strong", "b"}:
        return f"<b>{content}</b>"
    if tag in {"em", "i"}:
        return f"<i>{content}</i>"
    if tag == "u":
        return f"<u>{content}</u>"
    if tag in {"s", "strike"}:
        return f"<strike>{content}</strike>"
    if tag == "a" and node.attrs.get("href"):
        href = escape(node.attrs["href"], quote=True)
        return f'<link href="{href}" color="#635bda">{content}</link>'
    if tag == "span":
        style = node.attrs.get("style", "")
        match = re.search(r"(?:^|;)\s*color\s*:\s*(#[0-9a-fA-F]{3,8}|[a-zA-Z]+)", style)
        if match:
            content = f'<font color="{match.group(1)}">{content}</font>'
        font_size = re.search(r"(?:^|;)\s*font-size\s*:\s*([0-9.]+)(pt|px)?", style, re.I)
        if font_size:
            size = float(font_size.group(1))
            if font_size.group(2) == "px":
                size *= 0.75
            content = f'<font size="{min(48, max(6, size)):g}">{content}</font>'
        font_family = re.search(r"(?:^|;)\s*font-family\s*:\s*([^;]+)", style, re.I)
        if font_family:
            safe_fonts = {
                "arial": "Helvetica", "calibri": "EditorVera",
                "times new roman": "Times-Roman", "georgia": "Times-Roman",
                "verdana": "EditorVera", "courier new": "Courier",
                "tahoma": "Helvetica", "trebuchet ms": "Helvetica",
            }
            face = safe_fonts.get(font_family.group(1).strip().strip("'\"").lower())
            if face:
                content = f'<font face="{face}">{content}</font>'
            return content
        return content
    if tag == "img":
        return ""
    return content


def _style_value(node: _Node, name: str) -> str | None:
    style = node.attrs.get("style", "")
    match = re.search(rf"(?:^|;)\s*{re.escape(name)}\s*:\s*([^;]+)", style, re.I)
    return match.group(1).strip().lower() if match else None


def _node_plain_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    return "".join(_node_plain_text(child) for child in node.children)


def _node_flowables(node: _Node, styles: dict[str, Any], max_width: float) -> list[Any]:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT, TA_RIGHT
    from reportlab.lib.units import inch
    from reportlab.platypus import (
        HRFlowable,
        Image as PdfImage,
        ListFlowable,
        ListItem,
        Paragraph,
        Spacer,
        Table as PdfTable,
        TableStyle,
    )

    tag = node.tag
    if tag == "img":
        src = node.attrs.get("src", "")
        match = re.fullmatch(r"data:image/(png|jpeg|jpg|gif|bmp);base64,([A-Za-z0-9+/=\s]+)", src, re.I)
        if not match:
            return []
        try:
            data = base64.b64decode(match.group(2), validate=True)
            if not data or len(data) > 4 * 1024 * 1024:
                return []
            image = PdfImage(io.BytesIO(data), kind="proportional")
            ratio = min(1.0, max_width / max(1.0, image.imageWidth), 4 * inch / max(1.0, image.imageHeight))
            image.drawWidth *= ratio
            image.drawHeight *= ratio
            image.hAlign = "LEFT"
            return [image, Spacer(1, 6)]
        except (ValueError, binascii.Error, OSError):
            return []
    if tag == "hr":
        return [HRFlowable(width="100%", thickness=0.8, color=colors.HexColor("#aeb4bd"), spaceBefore=8, spaceAfter=8)]
    if tag in {"ul", "ol"}:
        items = []
        for child in node.children:
            if isinstance(child, _Node) and child.tag == "li":
                item_content = []
                inline = "".join(_reportlab_inline(grandchild) for grandchild in child.children if not (isinstance(grandchild, _Node) and grandchild.tag in {"ul", "ol"}))
                item_content.append(Paragraph(inline or " ", styles["BodyText"]))
                for nested in child.children:
                    if isinstance(nested, _Node) and nested.tag in {"ul", "ol"}:
                        item_content.extend(_node_flowables(nested, styles, max_width - 18))
                items.append(ListItem(item_content))
        if not items:
            return []
        return [ListFlowable(items, bulletType="1" if tag == "ol" else "bullet", leftIndent=20, bulletFontName=styles["BodyText"].fontName, bulletFontSize=9), Spacer(1, 5)]
    if tag == "table":
        row_nodes = [child for child in node.children if isinstance(child, _Node) and child.tag in {"thead", "tbody"}]
        source_rows = [
            row
            for section in row_nodes
            for row in section.children
            if isinstance(row, _Node) and row.tag == "tr"
        ]
        column_count = max(
            (
                sum(1 for cell in row.children if isinstance(cell, _Node) and cell.tag in {"td", "th"})
                for row in source_rows
            ),
            default=1,
        )
        cell_width = max_width / max(1, column_count)
        rows: list[list[Any]] = []
        for row in source_rows:
            cells = []
            for cell in row.children:
                if not isinstance(cell, _Node) or cell.tag not in {"td", "th"}:
                    continue
                cell_content: list[Any] = []
                for child in cell.children:
                    if isinstance(child, _Node):
                        cell_content.extend(_node_flowables(child, styles, max(48, cell_width - 12)))
                    elif child.strip():
                        cell_content.append(Paragraph(_reportlab_inline(child), styles["BodyText"]))
                cells.append(cell_content or [Paragraph(" ", styles["TableHeader" if cell.tag == "th" else "BodyText"])])
            if cells:
                rows.append(cells)
        if not rows:
            return []
        column_count = max(map(len, rows))
        for row in rows:
            row.extend([Paragraph(" ", styles["BodyText"])] * (column_count - len(row)))
        widths = [max_width / column_count] * column_count
        table = PdfTable(rows, colWidths=widths, repeatRows=1, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#aeb4bd")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f2f5")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        return [table, Spacer(1, 8)]
    if tag in {"p", "div", "span", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "td", "th", "li"}:
        image_flowables: list[Any] = []
        inline_fragments: list[str] = []
        for child in node.children:
            if isinstance(child, _Node) and child.tag == "img":
                if inline_fragments:
                    inline_style = styles["BodyText"]
                    image_flowables.append(Paragraph("".join(inline_fragments), inline_style))
                    inline_fragments = []
                image_flowables.extend(_node_flowables(child, styles, max_width))
            elif isinstance(child, _Node) and child.tag in {"table", "ul", "ol", "hr"}:
                if inline_fragments:
                    image_flowables.append(Paragraph("".join(inline_fragments), styles["BodyText"]))
                    inline_fragments = []
                image_flowables.extend(_node_flowables(child, styles, max_width))
            else:
                inline_fragments.append(_reportlab_inline(child))

        html = "".join(inline_fragments).strip()
        if html:
            align = _style_value(node, "text-align")
            alignment = {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT, "justify": TA_JUSTIFY}.get(align)
            style = styles.get(tag, styles["BodyText"])
            if alignment is not None:
                style = style.clone(f"{style.name}-{alignment}", alignment=alignment)
            if tag == "blockquote":
                style = style.clone("blockquote", leftIndent=14, borderColor=colors.HexColor("#c6cbd2"), borderWidth=1, borderPadding=7)
            image_flowables.insert(0, Paragraph(html, style))
        if tag not in {"td", "th", "li"}:
            image_flowables.append(Spacer(1, 5 if tag in {"h1", "h2", "h3"} else 3))
        return image_flowables
    return [item for child in node.children if isinstance(child, _Node) for item in _node_flowables(child, styles, max_width)]


def editor_html_to_pdf(html: str, source_pdf: bytes) -> bytes:
    """Reflow safe editor HTML into a new PDF using the source page size."""
    from pathlib import Path
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate

    safe_html = sanitize_editor_html(html)
    parser = _TreeParser()
    parser.feed(safe_html)
    parser.close()

    try:
        import fitz

        with fitz.open(stream=source_pdf, filetype="pdf") as original:
            rect = original[0].rect
            page_size = (float(rect.width), float(rect.height))
    except Exception:
        page_size = LETTER

    # ReportLab ships Bitstream Vera fonts, which support Unicode text beyond
    # the built-in Helvetica/Times encodings.
    reportlab_fonts = Path(__import__("reportlab").__file__).parent / "fonts"
    vera = reportlab_fonts / "Vera.ttf"
    vera_bold = reportlab_fonts / "VeraBd.ttf"
    vera_italic = reportlab_fonts / "VeraIt.ttf"
    vera_bold_italic = reportlab_fonts / "VeraBI.ttf"
    try:
        if vera.exists() and "EditorVera" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("EditorVera", str(vera)))
            pdfmetrics.registerFont(TTFont("EditorVera-Bold", str(vera_bold)))
            pdfmetrics.registerFont(TTFont("EditorVera-Italic", str(vera_italic)))
            pdfmetrics.registerFont(TTFont("EditorVera-BoldItalic", str(vera_bold_italic)))
            pdfmetrics.registerFontFamily("EditorVera", normal="EditorVera", bold="EditorVera-Bold", italic="EditorVera-Italic", boldItalic="EditorVera-BoldItalic")
        font_name = "EditorVera" if vera.exists() else "Helvetica"
    except Exception:
        font_name = "Helvetica"

    sheet = getSampleStyleSheet()
    body = ParagraphStyle("BodyText", parent=sheet["BodyText"], fontName=font_name, fontSize=10.5, leading=15, textColor=colors.HexColor("#1f2937"), spaceAfter=3, alignment=TA_LEFT, allowWidows=0, allowOrphans=0)
    table_header = ParagraphStyle("TableHeader", parent=body, fontName="EditorVera-Bold" if font_name == "EditorVera" else "Helvetica-Bold")
    styles: dict[str, Any] = {"BodyText": body, "TableHeader": table_header}
    for level, size in ((1, 20), (2, 16), (3, 13), (4, 12), (5, 11), (6, 10.5)):
        styles[f"h{level}"] = ParagraphStyle(f"h{level}", parent=body, fontName="EditorVera-Bold" if font_name == "EditorVera" else "Helvetica-Bold", fontSize=size, leading=size + 4, textColor=colors.HexColor("#18202b"), spaceBefore=10, spaceAfter=6, keepWithNext=True)
    margin = min(54, page_size[0] * 0.1)
    content_width = page_size[0] - margin * 2
    story = [flow for child in parser.root.children if isinstance(child, _Node) for flow in _node_flowables(child, styles, content_width)]
    if not story:
        story = [_node_flowables(_Node("p", children=[" "]), styles, content_width)[0]]
    output = io.BytesIO()
    doc = SimpleDocTemplate(
        output,
        pagesize=page_size,
        leftMargin=min(54, page_size[0] * 0.1),
        rightMargin=min(54, page_size[0] * 0.1),
        topMargin=min(54, page_size[1] * 0.1),
        bottomMargin=min(54, page_size[1] * 0.1),
        title="Edited document",
    )
    doc.build(story)
    return output.getvalue()
