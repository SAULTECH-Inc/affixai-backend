"""PDF editor helpers that retain source page layout during text editing.

PDF pages store positioned glyphs instead of semantic paragraphs. The editor
keeps the original pages as a visual canvas, adds positioned editable text
spans, and overlays those edits when exporting. Legacy unpositioned drafts can
still use the reflow renderer. The uploaded PDF is never modified in place.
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


def _hex_color(rgb: tuple[int, int, int]) -> str:
    return "#" + "".join(f"{max(0, min(255, channel)):02x}" for channel in rgb)


def _pdf_rgb(color: int) -> str:
    value = int(color or 0)
    return f"#{(value >> 16) & 255:02x}{(value >> 8) & 255:02x}{value & 255:02x}"


def _sample_page_background(pixmap: Any, bbox: tuple[float, float, float, float], scale_x: float, scale_y: float) -> str:
    x0, y0, x1, y1 = bbox
    middle_x = (x0 + x1) / 2
    middle_y = (y0 + y1) / 2
    distance = 2.5
    points = (
        (x0 - distance, middle_y), (x1 + distance, middle_y),
        (middle_x, y0 - distance), (middle_x, y1 + distance),
        (x0 - distance, y0 - distance), (x1 + distance, y0 - distance),
        (x0 - distance, y1 + distance), (x1 + distance, y1 + distance),
    )
    colors: list[tuple[int, int, int]] = []
    for x, y in points:
        px = max(0, min(pixmap.width - 1, int(x * scale_x)))
        py = max(0, min(pixmap.height - 1, int(y * scale_y)))
        try:
            sample = pixmap.pixel(px, py)
            rgb = tuple(int(channel) for channel in sample[:3])
            if len(rgb) == 3:
                colors.append(rgb)
        except Exception:
            continue
    if not colors:
        return "#ffffff"
    # The median ignores a dark text antialiasing pixel if a tight glyph box
    # leaves one of the samples on the edge of the source glyph.
    return _hex_color(tuple(sorted(color[i] for color in colors)[len(colors) // 2] for i in range(3)))


def _position_percent(value: float, total: float) -> str:
    return f"{max(0.0, min(100.0, value / max(1.0, total) * 100.0)):.4f}%"


def _font_family(font_name: str) -> str:
    name = (font_name or "").lower()
    if any(token in name for token in ("courier", "mono", "consol")):
        return "monospace"
    if any(token in name for token in ("times", "serif", "georgia", "garamond")):
        return "Georgia"
    return "Arial"


def _positioned_page_html(page: Any, page_index: int, pixmap: Any, source_has_text: bool) -> str:
    import fitz

    page_width = float(page.rect.width)
    page_height = float(page.rect.height)
    width = max(1.0, page_width)
    height = max(1.0, page_height)
    scale_x = pixmap.width / width
    scale_y = pixmap.height / height
    image_bytes = pixmap.tobytes("jpg", jpg_quality=88)
    image_src = "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii")
    page_style = (
        "position:relative;width:100%;aspect-ratio:" + f"{page_width:.3f}/{page_height:.3f}"
        + ";container-type:inline-size;overflow:hidden;background-color:#ffffff;margin-bottom:12px"
    )
    image = (
        '<img data-pdf-background="1"'
        + (' data-pdf-ocr="1"' if not source_has_text else '')
        + ' data-pdf-page-index="' + str(page_index) + '" src="' + image_src
        + '" alt="" contenteditable="false" style="position:absolute;left:0;top:0;width:100%;height:100%;object-fit:fill;pointer-events:none;user-select:none;z-index:0" />'
    )
    masks: list[str] = []
    texts: list[str] = []
    if source_has_text:
        for block in page.get_text("dict", sort=False).get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = str(span.get("text") or "")
                    if not text.strip():
                        continue
                    source_bbox = tuple(float(value) for value in span.get("bbox", (0, 0, 0, 0)))
                    if len(source_bbox) != 4:
                        continue
                    x0, y0, x1, y1 = source_bbox
                    # Include a tiny margin so the mask also covers antialiased
                    # edge pixels without swallowing nearby rules or text.
                    rect = fitz.Rect(
                        max(0.0, x0 - 0.65),
                        max(0.0, y0 - 0.45),
                        min(page_width, x1 + 0.65),
                        min(page_height, y1 + 0.5),
                    )
                    if rect.is_empty or rect.width <= 0 or rect.height <= 0:
                        continue
                    bbox_value = ",".join(f"{value:.3f}" for value in (rect.x0, rect.y0, rect.x1, rect.y1))
                    bg = _sample_page_background(pixmap, source_bbox, scale_x, scale_y)
                    color = _pdf_rgb(int(span.get("color") or 0))
                    font = _font_family(str(span.get("font") or ""))
                    size = max(3.0, min(144.0, float(span.get("size") or 10.0)))
                    flags = int(span.get("flags") or 0)
                    bold = bool(flags & 16)
                    italic = bool(flags & 2)
                    origin = span.get("origin", (x0, y1 - size * 0.2))
                    origin_x = max(0.0, min(page_width, float(origin[0])))
                    origin_y = max(0.0, min(page_height, float(origin[1])))
                    css_left = _position_percent(rect.x0, width)
                    css_top = _position_percent(rect.y0, height)
                    css_width = _position_percent(rect.width, width)
                    css_height = _position_percent(rect.height, height)
                    mask_style = (
                        "position:absolute;left:" + css_left + ";top:" + css_top
                        + ";width:" + css_width + ";height:" + css_height
                        + ";background-color:" + bg + ";z-index:1"
                    )
                    masks.append(
                        '<span data-pdf-mask="1" data-pdf-page-index="' + str(page_index)
                        + '" data-pdf-bbox="' + bbox_value + '" data-pdf-bg="' + bg
                        + '" style="' + mask_style + '"></span>'
                    )
                    text_style = (
                        "position:absolute;left:" + css_left + ";top:" + css_top
                        + ";width:" + css_width + ";height:" + css_height
                        + ";display:block;box-sizing:border-box;padding:0;margin:0;line-height:1;white-space:pre;overflow:hidden"
                        + ";font-size:" + f"{size / width * 100.0:.4f}cqw"
                        + ";font-family:" + font
                        + ";font-weight:" + ("700" if bold else "400")
                        + ";font-style:" + ("italic" if italic else "normal")
                        + ";color:" + color + ";background-color:" + bg + ";z-index:2"
                    )
                    texts.append(
                        '<span data-pdf-text="1" data-pdf-page-index="' + str(page_index)
                        + '" data-pdf-bbox="' + bbox_value + '" data-pdf-origin="'
                        + f"{origin_x:.3f},{origin_y:.3f}" + '" data-pdf-size="' + f"{size:.2f}"
                        + '" data-pdf-color="' + color + '" data-pdf-bg="' + bg
                        + '" data-pdf-font="' + font + '" data-pdf-bold="' + ("1" if bold else "0")
                        + '" data-pdf-italic="' + ("1" if italic else "0")
                        + '" style="' + text_style + '">' + escape(text) + '</span>'
                    )

    mask_layer = (
        '<div data-pdf-mask-layer="1" contenteditable="false"'
        + ' style="position:absolute;left:0;top:0;width:100%;height:100%;z-index:1;pointer-events:none;user-select:none">'
        + "".join(masks) + '</div>'
    )
    text_layer = (
        '<div data-pdf-text-layer="1" style="position:absolute;left:0;top:0;width:100%;height:100%;z-index:2">'
        + "".join(texts) + '</div>'
    )
    return (
        '<div data-pdf-page-index="' + str(page_index) + '" data-pdf-page-width="' + f"{page_width:.3f}"
        + '" data-pdf-page-height="' + f"{page_height:.3f}" + '" style="' + page_style + '">'
        + image + mask_layer + text_layer + '</div>'
    )


def pdf_to_editor_html(pdf_bytes: bytes) -> str:
    """Render each source page as a fixed-layout canvas with editable text spans."""
    import fitz

    pages: list[str] = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as document:
        for page_index, page in enumerate(document):
            text_spans = [
                span
                for block in page.get_text("dict", sort=False).get("blocks", [])
                if block.get("type") == 0
                for line in block.get("lines", [])
                for span in line.get("spans", [])
                if str(span.get("text") or "").strip()
            ]
            pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            pages.append(_positioned_page_html(page, page_index, pixmap, bool(text_spans)))
    if not pages:
        return "<p><br></p>"
    return sanitize_editor_html(
        '<div data-pdf-layout="positioned" style="width:100%">' + "".join(pages) + "</div>"
    )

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
    "vertical-align", "border", "border-color", "border-width", "position",
    "left", "top", "right", "bottom", "aspect-ratio", "container-type",
    "overflow", "overflow-wrap", "white-space", "line-height", "z-index",
    "display", "box-sizing", "padding", "margin", "margin-bottom", "object-fit",
    "pointer-events", "user-select",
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


def _safe_pdf_attribute(key: str, value: str) -> bool:
    if key in {"data-pdf-background", "data-pdf-ocr", "data-pdf-mask-layer", "data-pdf-text-layer", "data-pdf-mask", "data-pdf-text"}:
        return value == "1"
    if key == "data-pdf-layout":
        return value == "positioned"
    if key in {"data-pdf-bold", "data-pdf-italic"}:
        return value in {"0", "1"}
    if key == "data-pdf-font":
        return value in {"Arial", "Georgia", "monospace"}
    if key in {"data-pdf-color", "data-pdf-bg"}:
        return bool(re.fullmatch(r"#[0-9a-fA-F]{6}", value))
    if key == "data-pdf-bbox":
        return bool(re.fullmatch(r"\d{1,5}(?:\.\d{1,4})?(?:,\d{1,5}(?:\.\d{1,4})?){3}", value))
    if key == "data-pdf-origin":
        return bool(re.fullmatch(r"\d{1,5}(?:\.\d{1,4})?,\d{1,5}(?:\.\d{1,4})?", value))
    if key == "data-pdf-page-index":
        return bool(re.fullmatch(r"\d{1,4}", value))
    if key in {"data-pdf-page-width", "data-pdf-page-height", "data-pdf-size", "data-pdf-base-size"}:
        if not re.fullmatch(r"\d{1,5}(?:\.\d{1,4})?", value):
            return False
        number = float(value)
        return 0 < number <= (10000 if key not in {"data-pdf-size", "data-pdf-base-size"} else 300)
    return False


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
            elif key == "contenteditable" and value.lower() == "false":
                safe_attrs.append('contenteditable="false"')
            elif key.startswith("data-pdf-") and _safe_pdf_attribute(key, value):
                safe_attrs.append(f'{key}="{escape(value, quote=True)}"')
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


def _walk_nodes(node: _Node):
    for child in node.children:
        if isinstance(child, _Node):
            yield child
            yield from _walk_nodes(child)


def _positioned_layout_present(root: _Node) -> bool:
    return any(node.attrs.get("data-pdf-layout") == "positioned" for node in _walk_nodes(root))


def _parse_pdf_bbox(value: str):
    import fitz

    try:
        parts = [float(part) for part in value.split(",")]
        if len(parts) != 4 or not all(__import__("math").isfinite(part) for part in parts):
            return None
        rect = fitz.Rect(parts)
        if rect.is_empty or rect.width <= 0 or rect.height <= 0:
            return None
        return rect
    except (TypeError, ValueError):
        return None


def _pdf_font_name(node: _Node) -> str:
    family = node.attrs.get("data-pdf-font", "Arial")
    bold = node.attrs.get("data-pdf-bold") == "1" or any(child.tag in {"b", "strong"} for child in _walk_nodes(node))
    italic = node.attrs.get("data-pdf-italic") == "1" or any(child.tag in {"i", "em"} for child in _walk_nodes(node))
    variants = {
        "helv": ("helv", "hebo", "heit", "hebi"),
        "tiro": ("tiro", "tibo", "tiit", "tibi"),
        "cour": ("cour", "cobo", "coit", "cobi"),
    }
    base = "cour" if family == "monospace" else "tiro" if family == "Georgia" else "helv"
    variant_index = (1 if bold else 0) + (2 if italic else 0)
    return variants[base][variant_index]


def _pdf_color(value: str, fallback: tuple[float, float, float]):
    match = re.fullmatch(r"#([0-9a-fA-F]{6})", value or "")
    if not match:
        return fallback
    raw = match.group(1)
    return tuple(int(raw[index:index + 2], 16) / 255 for index in (0, 2, 4))


def _positioned_editor_html_to_pdf(root: _Node, source_pdf: bytes) -> bytes:
    import fitz

    with fitz.open(stream=source_pdf, filetype="pdf") as document:
        masks: list[tuple[int, Any, str]] = []
        text_items: list[tuple[int, _Node, Any]] = []
        for node in _walk_nodes(root):
            if node.attrs.get("data-pdf-mask") == "1":
                page_index = int(node.attrs.get("data-pdf-page-index", "-1"))
                bbox = _parse_pdf_bbox(node.attrs.get("data-pdf-bbox", ""))
                if 0 <= page_index < len(document) and bbox is not None:
                    masks.append((page_index, bbox, node.attrs.get("data-pdf-bg", "#ffffff")))
            elif node.attrs.get("data-pdf-text") == "1":
                page_index = int(node.attrs.get("data-pdf-page-index", "-1"))
                bbox = _parse_pdf_bbox(node.attrs.get("data-pdf-bbox", ""))
                if 0 <= page_index < len(document) and bbox is not None:
                    text_items.append((page_index, node, bbox))

        for page_index, bbox, background in masks:
            page = document[page_index]
            page.draw_rect(
                bbox,
                color=None,
                fill=_pdf_color(background, (1, 1, 1)),
                width=0,
                overlay=True,
            )

        for page_index, node, bbox in text_items:
            text = _node_plain_text(node)
            if not text.strip():
                continue
            page = document[page_index]
            font_name = _pdf_font_name(node)
            try:
                font_size = max(3.0, min(144.0, float(node.attrs.get("data-pdf-size", "10"))))
            except ValueError:
                font_size = 10.0
            color = _pdf_color(node.attrs.get("data-pdf-color", ""), (0.12, 0.14, 0.17))
            try:
                origin_x, origin_y = (float(value) for value in node.attrs.get("data-pdf-origin", "").split(","))
            except (ValueError, TypeError):
                origin_x, origin_y = bbox.x0, bbox.y1 - font_size * 0.2
            origin_x = max(0.0, min(float(page.rect.width), origin_x))
            origin_y = max(0.0, min(float(page.rect.height), origin_y))
            try:
                measured = fitz.get_text_length(text, fontname=font_name, fontsize=font_size)
                if measured > bbox.width > 0:
                    font_size = max(3.0, font_size * bbox.width / measured * 0.97)
                page.insert_text(
                    (origin_x, origin_y),
                    text,
                    fontname=font_name,
                    fontsize=font_size,
                    color=color,
                    lineheight=1.0,
                    overlay=True,
                )
            except Exception:
                # Keep the page exportable if a particular font or character
                # cannot be encoded by a built-in PDF font.
                safe_text = text.encode("latin-1", "replace").decode("latin-1")
                page.insert_text(
                    (origin_x, origin_y), safe_text, fontname="helv", fontsize=font_size,
                    color=color, lineheight=1.0, overlay=True,
                )

        return document.tobytes(garbage=4, deflate=True)


def editor_html_to_pdf(html: str, source_pdf: bytes) -> bytes:
    """Export positioned edits over the unchanged source pages, or reflow legacy HTML."""
    from pathlib import Path

    safe_html = sanitize_editor_html(html)
    parser = _TreeParser()
    parser.feed(safe_html)
    parser.close()
    if _positioned_layout_present(parser.root):
        return _positioned_editor_html_to_pdf(parser.root, source_pdf)

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate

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
