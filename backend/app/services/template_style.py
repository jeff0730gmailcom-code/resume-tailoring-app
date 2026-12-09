"""Read an uploaded resume's visual style and rebuild tailored content in it.

Built-in gallery templates stay hand-written Jinja. An uploaded PDF or DOCX
is a template in its own right: header bar, sidebar, colors, alignment,
section order, and job-line pattern come from that file, not from a layout
whose name happens to match the filename.
"""
from __future__ import annotations

import base64
import html
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import fitz

from app.models.schemas import TailoredResumeContent
from app.services.docx_segmenter import (
    _DATE_RANGE_RE,
    _EMAIL_RE,
    _LOCATION_LIKE_RE,
    _PHONE_RE,
    _heading_kind,
)

logger = logging.getLogger(__name__)

_DEGREE_RE = re.compile(r"\b(bachelor|master|degree|ph\.?d|b\.?sc|m\.?sc|diploma)\b", re.IGNORECASE)
_SCHOOL_RE = re.compile(r"\b(university|college|faculty|institute|school)\b", re.IGNORECASE)
# A phone glued onto the front of a city line ("+1 (415) Tavares, Florida").
_LEADING_PHONE_RE = re.compile(r"^\+?\d[\d\s().-]{5,}\s+")
_SKILL_LABEL_RE = re.compile(r"^([A-Z][A-Za-z0-9 +/&-]{1,40}):")
_TEST_TOOL_RE = re.compile(
    r"\b(junit|mockito|pytest|jest|playwright|cypress|selenium|unittest|rspec|phpunit|mocha|vitest)\b",
    re.IGNORECASE,
)
# Longest label first so "AI Development" wins over "AI".
_LABEL_BUCKETS = (
    ("ai development", "ai"),
    ("machine learning", "ai"),
    ("front-end", "frontend"),
    ("front end", "frontend"),
    ("back-end", "backend"),
    ("back end", "backend"),
    ("databases", "databases"),
    ("database", "databases"),
    ("languages", "languages"),
    ("language", "languages"),
    ("frontend", "frontend"),
    ("backend", "backend"),
    ("dev ops", "devops"),
    ("devops", "devops"),
    ("testing", "testing"),
    ("cloud", "cloud"),
    ("tools", "tools"),
    ("engineering", "engineering"),
    ("ai", "ai"),
)
_SKILL_FIELDS = ("languages", "backend", "frontend", "cloud", "devops", "databases", "ai", "tools")
_FONT_CSS: str | None = None


@dataclass
class TemplateStyle:
    """Visual rules measured from one uploaded resume."""

    font_family: str = '"Segoe UI", Calibri, Arial, sans-serif'
    name_size: float = 22
    name_color: str = "#111111"
    name_align: str = "left"
    headline_size: float = 13
    headline_color: str = "#222222"
    headline_italic: bool = False
    body_size: float = 11
    body_color: str = "#222222"
    heading_size: float = 13
    heading_color: str = "#111111"
    heading_uppercase: bool = False
    heading_underline: bool = False
    heading_has_icon: bool = False
    accent_color: str = "#111111"
    header_bar_color: str | None = None
    sidebar_color: str | None = None
    sidebar_side: str = "right"
    sidebar_width_ratio: float = 0.30
    sidebar_text_color: str = "#ffffff"
    contact_layout: str = "row"
    contact_align: str = "left"
    section_order: list[str] = field(default_factory=lambda: ["summary", "skills", "experience", "education"])
    heading_labels: dict[str, str] = field(default_factory=dict)
    skills_in_sidebar: bool = False
    education_in_sidebar: bool = False
    job_pattern: str = "title_company_dates"
    job_header_size: float = 12
    company_italic: bool = False
    company_bold: bool = False
    company_color: str = "#222222"
    edu_pattern: str = "degree_dates_school"
    margin_left: float = 40
    margin_right: float = 40
    # Measured from the file. Zeros mean "use the flow layout".
    header_bar_height: float = 0
    name_top: float = 0
    headline_top: float = 0
    contact_top: float = 0
    contact_size: float = 0
    contact_fields: list[str] = field(default_factory=list)
    contact_right_x: float = 0
    # False when email and city sit together in the middle, as on a centered header.
    contact_spread: bool = True
    contact_item_gap: float = 16
    # Distance from the name top to the first section. Zero keeps normal flow.
    header_block_height: float = 0
    skill_labels: list[str] = field(default_factory=list)
    section_gap: float = 12
    heading_gap: float = 5
    after_header: float = 14
    body_leading: float = 0


@dataclass
class _Line:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    color: int
    bold: bool
    italic: bool
    font: str
    page: int
    page_width: float
    detail_italic: bool = False
    detail_bold: bool = False
    detail_color: str = ""


def _hex_from_int(color: int) -> str:
    return f"#{color & 0xFFFFFF:06x}"


def _hex_from_fill(fill: tuple | list | None) -> str | None:
    if not fill or len(fill) < 3:
        return None
    red, green, blue = (max(0, min(255, int(round(channel * 255)))) for channel in fill[:3])
    return f"#{red:02x}{green:02x}{blue:02x}"


def _luminance(fill: tuple | list | None) -> float:
    if not fill or len(fill) < 3:
        return 1.0
    red, green, blue = fill[:3]
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _css_font(font_name: str) -> str:
    lower = (font_name or "").lower()
    if "source sans" in lower or "sourcesans" in lower:
        return "'Source Sans 3', Calibri, \"Segoe UI\", Arial, sans-serif"
    if "roboto" in lower:
        return "Roboto, \"Segoe UI\", Calibri, Arial, sans-serif"
    if any(token in lower for token in ("georgia", "times", "cambria", "garamond", "serif")):
        return 'Georgia, "Times New Roman", serif'
    return '"Segoe UI", Calibri, Arial, sans-serif'


def _is_bullet_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped[0] in "•‣▪●◦○-*":
        return True
    return len(stripped) > 90


def _merge_rows(lines: list[_Line], sidebar: tuple[str, str, float] | None) -> list[_Line]:
    """Join fragments that sit on one baseline in the same column.

    FlowCV puts the job dates in a separate text object on the title's
    baseline, and a sidebar line can share that baseline. Keep columns apart.
    """
    if not lines:
        return []
    ordered = sorted(lines, key=lambda line: (line.page, line.y0, line.x0))
    groups: list[list[_Line]] = [[ordered[0]]]
    for line in ordered[1:]:
        previous = groups[-1][-1]
        same_row = line.page == previous.page and abs(line.y0 - previous.y0) <= 2.4
        same_column = _in_sidebar(line, sidebar) == _in_sidebar(previous, sidebar)
        if same_row and same_column:
            groups[-1].append(line)
        else:
            groups.append([line])

    merged: list[_Line] = []
    for group in groups:
        group.sort(key=lambda line: line.x0)
        parts: list[str] = []
        for index, line in enumerate(group):
            if index and line.x0 - group[index - 1].x1 > 8:
                parts.append(" ")
            parts.append(line.text)
        if len(group) == 1:
            merged.append(group[0])
            continue
        primary = max(group, key=lambda line: len(line.text))
        carried = next((line for line in group if line.detail_color or line.detail_italic or line.detail_bold), None)
        details = [
            line
            for line in group
            if line is not primary and len(line.text.strip()) > 1 and not _DATE_RANGE_RE.search(line.text)
        ]
        detail = max(details, key=lambda line: len(line.text)) if details else None
        merged.append(
            _Line(
                text="".join(parts).strip(),
                x0=min(line.x0 for line in group),
                y0=min(line.y0 for line in group),
                x1=max(line.x1 for line in group),
                y1=max(line.y1 for line in group),
                size=max(line.size for line in group),
                color=primary.color,
                bold=any(line.bold for line in group),
                italic=any(line.italic for line in group),
                font=primary.font,
                page=primary.page,
                page_width=primary.page_width,
                detail_italic=bool(carried and carried.detail_italic) or bool(detail and detail.italic),
                detail_bold=bool(carried and carried.detail_bold) or bool(detail and detail.bold),
                detail_color=(carried.detail_color if carried and carried.detail_color else "")
                or (_hex_from_int(detail.color) if detail else ""),
            )
        )
    return merged


def _page_lines(page: fitz.Page, page_index: int) -> list[_Line]:
    lines: list[_Line] = []
    data = page.get_text("dict")
    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue
        for raw_line in block.get("lines", []):
            spans = []
            for span in raw_line.get("spans", []):
                text = span.get("text") or ""
                if not text.strip():
                    continue
                if float(span.get("size") or 0) < 4:
                    continue
                spans.append(span)
            if not spans:
                continue
            primary = max(spans, key=lambda span: len(span.get("text") or ""))
            text = "".join(span.get("text") or "" for span in spans).strip()
            if not text:
                continue
            x0 = min(span["bbox"][0] for span in spans)
            y0 = min(span["bbox"][1] for span in spans)
            x1 = max(span["bbox"][2] for span in spans)
            y1 = max(span["bbox"][3] for span in spans)
            flags = int(primary.get("flags") or 0)
            font = str(primary.get("font") or "")
            italic = bool(flags & 2) or "italic" in font.lower()
            bold = bool(flags & 16) or "bold" in font.lower()
            detail_italic = False
            detail_bold = False
            detail_color = ""
            others = [
                span
                for span in spans
                if span is not primary
                and len((span.get("text") or "").strip()) > 1
                and not _DATE_RANGE_RE.search(span.get("text") or "")
            ]
            if others:
                detail = max(others, key=lambda span: len(span.get("text") or ""))
                detail_font = str(detail.get("font") or "")
                detail_flags = int(detail.get("flags") or 0)
                detail_italic = bool(detail_flags & 2) or "italic" in detail_font.lower()
                detail_bold = bool(detail_flags & 16) or "bold" in detail_font.lower()
                detail_color = _hex_from_int(int(detail.get("color") or 0))
            lines.append(
                _Line(
                    text=text,
                    x0=x0,
                    y0=y0,
                    x1=x1,
                    y1=y1,
                    size=float(primary.get("size") or 11),
                    color=int(primary.get("color") or 0),
                    bold=bold,
                    italic=italic,
                    font=font,
                    page=page_index,
                    page_width=float(page.rect.width),
                    detail_italic=detail_italic,
                    detail_bold=detail_bold,
                    detail_color=detail_color,
                )
            )
    lines.sort(key=lambda line: (line.page, round(line.y0, 1), line.x0))
    return lines


def _header_bar(page: fitz.Page) -> tuple[str, float, float] | None:
    """Dark full-width band at the top: color, height, and top edge."""
    width = float(page.rect.width)
    height = float(page.rect.height)
    best: tuple[str, float, float] | None = None
    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        fill = drawing.get("fill")
        if rect is None or fill is None:
            continue
        if rect.width < width * 0.8 or rect.y0 > 30:
            continue
        if rect.height < 48 or rect.height > height * 0.35:
            continue
        if _luminance(fill) > 0.45:
            continue
        color = _hex_from_fill(fill)
        if color is None:
            continue
        if best is None or rect.height > best[1]:
            best = (color, float(rect.height), float(rect.y0))
    return best


def _sidebar(page: fitz.Page) -> tuple[str, str, float] | None:
    width = float(page.rect.width)
    height = float(page.rect.height)
    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        fill = drawing.get("fill")
        if rect is None or fill is None:
            continue
        if rect.height < height * 0.65:
            continue
        if not (width * 0.16 <= rect.width <= width * 0.46):
            continue
        if _luminance(fill) > 0.8:
            continue
        color = _hex_from_fill(fill)
        if color is None:
            continue
        side = "left" if rect.x0 < width * 0.2 else "right"
        return color, side, float(rect.width) / width
    return None


def _has_underline(page: fitz.Page, line: _Line) -> bool:
    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        if rect is None:
            continue
        if rect.width < page.rect.width * 0.35 or rect.height > 3.5:
            continue
        if line.y1 - 1 <= rect.y0 <= line.y1 + 8:
            return True
    return False


def _in_sidebar(line: _Line, sidebar: tuple[str, str, float] | None) -> bool:
    if sidebar is None:
        return False
    _color, side, ratio = sidebar
    if side == "right":
        return line.x0 > line.page_width * (1 - ratio) - 8
    return line.x1 < line.page_width * ratio + 8


def _contact_kind(text: str) -> str | None:
    raw = text.strip()
    if _EMAIL_RE.search(raw):
        return "email"
    if "linkedin.com" in raw.lower():
        return "linkedin"
    if _PHONE_RE.search(raw) and len(raw) < 40:
        return "phone"
    if _LOCATION_LIKE_RE.match(raw):
        return "location"
    if len(raw) <= 48 and raw.count(",") >= 1 and not any(character.isdigit() for character in raw):
        return "location"
    return None


def _apply_contact_geometry(
    style: TemplateStyle,
    raw_lines: list[_Line],
    sidebar: tuple[str, str, float] | None,
    first_heading: _Line | None,
    bar_top: float,
) -> None:
    """Record only the contact slots the sample header actually prints, and where."""
    found: list[tuple[str, _Line]] = []
    for line in raw_lines:
        if line.page != 0 or _in_sidebar(line, sidebar):
            continue
        if first_heading is not None and line.y0 >= first_heading.y0 - 2:
            continue
        kind = _contact_kind(line.text)
        if kind:
            found.append((kind, line))
    if not found:
        return
    found.sort(key=lambda item: (item[1].y0, item[1].x0))
    kinds: list[str] = []
    for kind, _line in found:
        if kind not in kinds:
            kinds.append(kind)
    style.contact_fields = kinds
    tops = [line.y0 for _kind, line in found]
    style.contact_top = round(max(0.0, min(tops) - bar_top), 1)
    style.contact_size = round(max(line.size for _kind, line in found), 1)
    if len(found) >= 2 and abs(found[0][1].y0 - found[-1][1].y0) > 8:
        style.contact_layout = "stack"
        return
    style.contact_layout = "row"
    if len(found) >= 2:
        left = min(found, key=lambda item: item[1].x0)[1]
        right = max(found, key=lambda item: item[1].x0)[1]
        style.contact_right_x = round(right.x0, 1)
        # Gap from the end of the left text to the start of the right text.
        # The icon and its gap (about 16pt) sit inside the right item.
        style.contact_item_gap = round(max(8.0, right.x0 - left.x1 - 16.0), 1)
        cluster_mid = (left.x0 + right.x1) / 2
        centered_pair = abs(cluster_mid - left.page_width / 2) < 48 and left.x0 > 120
        style.contact_spread = not centered_pair


def _skill_labels(
    lines: list[_Line],
    headings: list[tuple[_Line, str]],
    sidebar: tuple[str, str, float] | None,
) -> list[str]:
    heading = next((line for line, kind in headings if kind == "skills" and _in_sidebar(line, sidebar)), None)
    if heading is None:
        heading = next((line for line, kind in headings if kind == "skills"), None)
    if heading is None:
        return []
    heading_in_sidebar = _in_sidebar(heading, sidebar)
    labels: list[str] = []
    started = False
    for line in lines:
        if not started:
            if line is heading:
                started = True
            continue
        if _in_sidebar(line, sidebar) != heading_in_sidebar:
            continue
        if _heading_kind(line.text) and len(line.text) <= 40:
            break
        match = _SKILL_LABEL_RE.match(line.text.strip())
        if match is None:
            continue
        label = match.group(1).strip()
        if label not in labels:
            labels.append(label)
    return labels


def _measure_spacing(
    style: TemplateStyle,
    lines: list[_Line],
    main_headings: list[tuple[_Line, str]],
    sidebar: tuple[str, str, float] | None,
) -> None:
    if not main_headings:
        return
    ordered = [line for line in lines if not _in_sidebar(line, sidebar)]
    if style.header_bar_height:
        style.after_header = round(max(6.0, main_headings[0][0].y0 - style.header_bar_height), 1)
    gaps_before: list[float] = []
    gaps_after: list[float] = []
    for heading, _kind in main_headings[1:]:
        previous = [
            line
            for line in ordered
            if line.page == heading.page and line.y1 < heading.y0 - 1 and line is not heading
        ]
        if previous:
            gaps_before.append(heading.y0 - previous[-1].y1)
    for heading, _kind in main_headings:
        following = next(
            (line for line in ordered if line.page == heading.page and line.y0 > heading.y0 + 1 and line is not heading),
            None,
        )
        if following is not None:
            gaps_after.append(following.y0 - heading.y0 - heading.size)
    leadings: list[float] = []
    body = [line for line in ordered if len(line.text) > 40]
    for earlier, later in zip(body, body[1:]):
        gap = later.y0 - earlier.y0
        if earlier.page == later.page and 10 < gap < 22:
            leadings.append(gap)
    if gaps_before:
        gaps_before.sort()
        style.section_gap = round(max(8.0, gaps_before[len(gaps_before) // 2]), 1)
    if gaps_after:
        gaps_after.sort()
        style.heading_gap = round(max(2.0, gaps_after[len(gaps_after) // 2]), 1)
    if leadings and style.body_size:
        leadings.sort()
        style.body_leading = round(leadings[len(leadings) // 2], 1)


def analyze_template_pdf(pdf_path: Path) -> TemplateStyle | None:
    """Measure layout rules from an uploaded resume PDF. None when it has no text."""
    try:
        document = fitz.open(pdf_path)
    except Exception:  # noqa: BLE001
        logger.warning("Could not open template PDF %s", pdf_path, exc_info=True)
        return None
    try:
        if document.page_count < 1:
            return None
        first = document[0]
        header = _header_bar(first)
        sidebar = _sidebar(first)
        raw_lines: list[_Line] = []
        for index, page in enumerate(document):
            raw_lines.extend(_page_lines(page, index))
        lines = _merge_rows(raw_lines, sidebar)
        if not lines:
            return None

        style = TemplateStyle()
        bar_top = 0.0
        if header is not None:
            style.header_bar_color = header[0]
            style.header_bar_height = round(header[1], 1)
            bar_top = header[2]
        if sidebar is not None:
            style.sidebar_color, style.sidebar_side, style.sidebar_width_ratio = sidebar

        headings: list[tuple[_Line, str]] = []
        main_headings: list[tuple[_Line, str]] = []
        for line in lines:
            kind = _heading_kind(line.text)
            if kind and len(line.text) <= 40:
                headings.append((line, kind))
        if headings:
            main_headings = [(line, kind) for line, kind in headings if not _in_sidebar(line, sidebar)]
            style_heading = main_headings[0][0] if main_headings else headings[0][0]
            style.heading_size = round(style_heading.size, 1)
            style.heading_color = _hex_from_int(style_heading.color)
            style.heading_uppercase = style_heading.text.strip().isupper()
            style.heading_underline = _has_underline(document[style_heading.page], style_heading)
            order: list[str] = []
            labels: dict[str, str] = {}
            for line, kind in headings:
                if kind not in order and kind in {"summary", "skills", "experience", "education"}:
                    order.append(kind)
                    labels[kind] = line.text.strip()
            if order:
                style.section_order = order
            style.heading_labels = labels
            style.skills_in_sidebar = any(kind == "skills" and _in_sidebar(line, sidebar) for line, kind in headings)
            style.education_in_sidebar = any(
                kind == "education" and _in_sidebar(line, sidebar) for line, kind in headings
            )

        main_heading_lines = [line for line, _kind in headings if not _in_sidebar(line, sidebar)]
        first_main_heading = main_heading_lines[0] if main_heading_lines else (headings[0][0] if headings else None)
        if first_main_heading is None:
            preamble = [line for line in lines if line.page == 0 and not _in_sidebar(line, sidebar)]
        else:
            preamble = [
                line
                for line in lines
                if line.page == first_main_heading.page
                and line.y0 < first_main_heading.y0 - 2
                and not _in_sidebar(line, sidebar)
            ]
        if preamble:
            name = max(preamble, key=lambda line: line.size)
            style.name_size = round(name.size, 1)
            style.name_color = _hex_from_int(name.color)
            midpoint = (name.x0 + name.x1) / 2
            style.name_align = "center" if abs(midpoint - name.page_width / 2) < 36 else "left"
            style.font_family = _css_font(name.font)
            rest = [line for line in preamble if line is not name]
            headline = next((line for line in rest if _contact_kind(line.text) is None and line.size >= 10), None)
            if headline is not None:
                style.headline_size = round(headline.size, 1)
                style.headline_color = _hex_from_int(headline.color)
                style.headline_italic = headline.italic
            contact_lines = [line for line in rest if line is not headline and _contact_kind(line.text)]
            if len(contact_lines) >= 2 and abs(contact_lines[0].y0 - contact_lines[1].y0) > 8:
                style.contact_layout = "stack"
            else:
                style.contact_layout = "row"
            style.contact_align = style.name_align
            style.name_top = round(max(0.0, name.y0 - bar_top), 1)
            if headline is not None:
                style.headline_top = round(max(0.0, headline.y0 - bar_top), 1)
            if header is None and first_main_heading is not None and first_main_heading.y0 > name.y0:
                style.header_block_height = round(first_main_heading.y0 - name.y0, 1)
            _apply_contact_geometry(style, raw_lines, sidebar, first_main_heading, bar_top)

        body_lines = [line for line in lines if len(line.text) > 80]
        if body_lines:
            style.body_size = round(body_lines[0].size, 1)
            style.body_color = _hex_from_int(body_lines[0].color)

        main_lines = [line for line in lines if not _in_sidebar(line, sidebar) and line.page == 0]
        if main_lines:
            style.margin_left = max(28, min(line.x0 for line in main_lines))
            if sidebar is None:
                right_gaps = [line.page_width - line.x1 for line in main_lines if line.x1 < line.page_width - 20]
                if right_gaps:
                    style.margin_right = max(28, min(right_gaps))
            else:
                style.margin_right = style.margin_left

        if main_headings:
            body_left = min((line.x0 for line in main_lines), default=style.margin_left)
            style.heading_has_icon = main_headings[0][0].x0 > body_left + 12

        style.job_pattern, style.job_header_size, style.company_italic, style.company_bold, style.company_color = (
            _job_style(lines, headings, sidebar)
        )
        style.edu_pattern = _education_pattern(lines, headings, style.education_in_sidebar)
        style.skill_labels = _skill_labels(lines, headings, sidebar)
        _measure_spacing(style, lines, main_headings, sidebar)
        if style.heading_color.lower() not in {"#000000", "#111111", "#222222"}:
            style.accent_color = style.heading_color
        elif style.company_color.lower() not in {"#000000", "#111111", "#222222"}:
            style.accent_color = style.company_color
        if sidebar is not None:
            side_lines = [line for line in lines if _in_sidebar(line, sidebar)]
            if side_lines:
                style.sidebar_text_color = _hex_from_int(side_lines[0].color)
        return style
    except Exception:  # noqa: BLE001
        logger.warning("Could not read template style from %s", pdf_path, exc_info=True)
        return None
    finally:
        document.close()


def _lines_after(lines: list[_Line], heading: _Line, limit: int = 6) -> list[_Line]:
    """Reading-order lines after one heading, stopping at the next heading."""
    found = False
    collected: list[_Line] = []
    for line in lines:
        if not found:
            if line is heading:
                found = True
            continue
        if _heading_kind(line.text) and len(line.text) <= 40:
            break
        collected.append(line)
        if len(collected) >= limit:
            break
    return collected


def _job_style(
    lines: list[_Line],
    headings: list[tuple[_Line, str]],
    sidebar: tuple[str, str, float] | None,
) -> tuple[str, float, bool, bool, str]:
    pattern = "title_company_dates"
    size = 12.0
    italic = False
    bold = False
    color = "#222222"
    heading = next((line for line, kind in headings if kind == "experience" and not _in_sidebar(line, sidebar)), None)
    if heading is None:
        heading = next((line for line, kind in headings if kind == "experience"), None)
    if heading is None:
        return pattern, size, italic, bold, color
    header_lines: list[_Line] = []
    for line in _lines_after(lines, heading, limit=12):
        if _in_sidebar(line, sidebar):
            continue
        if _is_bullet_text(line.text) and header_lines:
            break
        header_lines.append(line)
        if len(header_lines) >= 3:
            break
    dated = next((line for line in header_lines if _DATE_RANGE_RE.search(line.text)), None)
    if dated is None:
        return pattern, size, italic, bold, color
    size = round(dated.size, 1)
    before = _DATE_RANGE_RE.split(dated.text)[0]
    later = [line for line in header_lines if line.y0 > dated.y0 + 2 or line.page > dated.page]
    company_line = next((line for line in later if not _DATE_RANGE_RE.search(line.text) and len(line.text) < 48), None)
    if "," in before:
        pattern = "title_company_dates"
        italic = dated.detail_italic
        bold = dated.detail_bold
        color = dated.detail_color or _hex_from_int(dated.color)
    elif company_line is not None:
        pattern = "title_dates_company"
        italic = company_line.italic or company_line.detail_italic
        bold = company_line.bold or company_line.detail_bold
        color = company_line.detail_color or _hex_from_int(company_line.color)
    return pattern, size, italic, bold, color


def _education_pattern(
    lines: list[_Line],
    headings: list[tuple[_Line, str]],
    in_sidebar: bool,
) -> str:
    if in_sidebar:
        return "stacked"
    heading = next((line for line, kind in headings if kind == "education"), None)
    if heading is None:
        return "degree_dates_school"
    block = _lines_after(lines, heading, limit=4)
    dated = next((line for line in block if _DATE_RANGE_RE.search(line.text)), None)
    if dated is None:
        return "stacked"
    before = _DATE_RANGE_RE.split(dated.text)[0].strip(" ,")
    if "," in before and _SCHOOL_RE.search(before.split(",")[0]):
        return "school_degree_dates"
    if _DEGREE_RE.search(before):
        return "degree_dates_school"
    if _SCHOOL_RE.search(before):
        return "school_degree_dates"
    return "degree_dates_school"


def _esc(value: str | None) -> str:
    return html.escape(value or "", quote=True)


def _display_name(name: str, headline: str) -> str:
    """Keep the header name on one line. A title glued onto the name belongs on the subtitle."""
    cleaned = (name or "").strip()
    title = (headline or "").strip()
    if title and cleaned.lower().endswith(title.lower()) and len(cleaned) > len(title):
        cleaned = cleaned[: -len(title)].strip(" ,-|/")
    return cleaned or (name or "").strip()


def _display_location(location: str | None) -> str:
    text = (location or "").strip()
    trimmed = _LEADING_PHONE_RE.sub("", text).strip(" ,")
    return trimmed or text


def _skill_terms(resume: TailoredResumeContent) -> list[str]:
    values: list[str] = []
    for group in (
        resume.skills.languages,
        resume.skills.backend,
        resume.skills.frontend,
        resume.skills.cloud,
        resume.skills.devops,
        resume.skills.databases,
        resume.skills.ai,
        resume.skills.tools,
    ):
        values.extend(item.strip() for item in group if item and item.strip())
    unique = sorted(set(values), key=len, reverse=True)
    return [term for term in unique if len(term) >= 2]


def _with_bold_terms(text: str, terms: list[str]) -> str:
    """Bold skill names inside prose, the way the sample bolds stack keywords."""
    if not text:
        return ""
    if not terms:
        return _esc(text)
    pattern = re.compile(
        "|".join(rf"(?<![\w.+#]){re.escape(term)}(?![\w.+#])" for term in terms),
        re.IGNORECASE,
    )
    pieces: list[str] = []
    last = 0
    for match in pattern.finditer(text):
        pieces.append(_esc(text[last : match.start()]))
        pieces.append(f"<strong>{_esc(match.group(0))}</strong>")
        last = match.end()
    pieces.append(_esc(text[last:]))
    return "".join(pieces)


def _heading_text(style: TemplateStyle, kind: str, fallback: str) -> str:
    label = style.heading_labels.get(kind) or fallback
    if style.heading_uppercase:
        return _esc(label.upper())
    return _esc(label)


def _icon(kind: str) -> str:
    # Filled glyphs, matching the solid section icons on the sample.
    paths = {
        "summary": "M6 2h9l5 5v13a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2zm8 1.2V8h4.8",
        "skills": "M12 2a7 7 0 0 0-4 12.7V17h8v-2.3A7 7 0 0 0 12 2zM9 19h6v2H9z",
        "experience": "M9 6V4a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v2h5a1 1 0 0 1 1 1v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a1 1 0 0 1 1-1h5zm2 0h2V4h-2v2z",
        "education": "M12 3 2 9l10 6 8-4.8V17h2V9L12 3zm-6 9.2V16c0 1.5 2.7 3 6 3s6-1.5 6-3v-3.8l-6 3.6-6-3.6z",
    }
    path = paths.get(kind, paths["summary"])
    return (
        f'<svg class="sec-icon" viewBox="0 0 24 24" aria-hidden="true">'
        f'<path d="{path}" fill="currentColor"/></svg>'
    )


def _contact_icon(name: str) -> str:
    glyphs = {
        "mail": "M3 5h18v14H3V5zm0 2 9 6 9-6",
        "phone": "M8 3h3l1.2 4.2-2.1 1.2a12 12 0 0 0 5.5 5.5l1.2-2.1L21 13v3a2 2 0 0 1-2.2 2A16 16 0 0 1 6 6.2 2 2 0 0 1 8 3z",
        "pin": "M12 22s7-7.2 7-12a7 7 0 1 0-14 0c0 4.8 7 12 7 12zm0-9a3 3 0 1 1 0-6 3 3 0 0 1 0 6z",
        "link": "M10.5 13.5a4.5 4.5 0 0 0 6.4.4l1.8-1.8a4.5 4.5 0 0 0-6.4-6.4L11 7",
    }
    return (
        f'<svg class="c-icon" viewBox="0 0 24 24" aria-hidden="true">'
        f'<path d="{glyphs[name]}" fill="none" stroke="currentColor" stroke-width="1.7" '
        f'stroke-linejoin="round" stroke-linecap="round"/></svg>'
    )


def _contact_value(kind: str, resume: TailoredResumeContent) -> str:
    contact = resume.contact
    if kind == "email":
        return (contact.email or "").strip()
    if kind == "phone":
        return (contact.phone or "").strip()
    if kind == "location":
        return _display_location(contact.location)
    if kind == "linkedin":
        return (contact.linkedin or "").strip()
    return ""


def _contact_html(style: TemplateStyle, resume: TailoredResumeContent) -> str:
    contact = resume.contact
    email = (contact.email or "").strip()
    phone = (contact.phone or "").strip()
    location = _display_location(contact.location)
    linkedin = (contact.linkedin or "").strip()
    if not any((email, phone, location, linkedin)):
        return ""

    def item(kind: str, text: str) -> str:
        return f'<span class="c-item">{_contact_icon(kind)}{_esc(text)}</span>'

    icons = {"email": "mail", "phone": "phone", "location": "pin", "linkedin": "link"}
    # The sample header lists the slots. A phone or URL the file does not
    # print is not added, because that changes the bar.
    if style.contact_fields:
        filled = [(kind, _contact_value(kind, resume)) for kind in style.contact_fields]
        filled = [(kind, text) for kind, text in filled if text]
        if not filled:
            return ""
        if style.contact_layout == "stack":
            bits = "".join(item(icons[kind], text) for kind, text in filled)
            return f'<div class="contact stack">{bits}</div>'
        if len(filled) == 1:
            kind, text = filled[0]
            return f'<div class="contact row">{item(icons[kind], text)}</div>'
        if not style.contact_spread:
            bits = "".join(item(icons[kind], text) for kind, text in filled)
            return f'<div class="contact row center" style="column-gap:{style.contact_item_gap:.1f}pt">{bits}</div>'
        left = "".join(item(icons[kind], text) for kind, text in filled[:-1])
        right_kind, right_text = filled[-1]
        return (
            f'<div class="contact row spread">'
            f'<span class="c-left">{left}</span>'
            f'<span class="c-right">{item(icons[right_kind], right_text)}</span>'
            f"</div>"
        )

    # Sample header row is email on the left and the city on the right.
    # Phone stays with the email. A long link goes on its own line so the
    # city does not wrap under the name.
    spread = style.contact_layout != "stack" and style.header_bar_color and style.name_align == "left"
    if spread:
        left_bits = []
        if email:
            left_bits.append(item("mail", email))
        if phone:
            left_bits.append(item("phone", phone))
        right = item("pin", location) if location else ""
        row = (
            f'<div class="contact row spread">'
            f'<span class="c-left">{"".join(left_bits)}</span>'
            f'<span class="c-right">{right}</span>'
            f"</div>"
        )
        extra = f'<div class="contact extra">{item("link", linkedin)}</div>' if linkedin else ""
        return row + extra

    bits: list[str] = []
    if email:
        bits.append(item("mail", email))
    if phone:
        bits.append(item("phone", phone))
    if location:
        bits.append(item("pin", location))
    if linkedin:
        bits.append(item("link", linkedin))
    align = "center" if style.contact_align == "center" and style.header_bar_color is None else "left"
    layout = "stack" if style.contact_layout == "stack" else "row"
    return f'<div class="contact {layout} {align}">{"".join(bits)}</div>'


def _label_buckets(label: str) -> list[str]:
    """Buckets a printed skill heading owns. One heading can cover two."""
    key = label.lower().strip()
    if "cloud" in key and "devops" in key:
        return ["cloud", "devops"]
    if key.startswith("ai") or "machine learning" in key:
        return ["ai"]
    for name, bucket in _LABEL_BUCKETS:
        if key == name or key.startswith(name):
            return [bucket]
    return []


def _skill_pools(resume: TailoredResumeContent, labels: list[str]) -> dict[str, list[str]]:
    pools = {
        field: [value.strip() for value in getattr(resume.skills, field) if value and value.strip()]
        for field in _SKILL_FIELDS
    }
    wants_testing = any("testing" in _label_buckets(label) for label in labels)
    if not wants_testing:
        return pools
    moved: list[str] = []
    for field, values in pools.items():
        kept: list[str] = []
        for value in values:
            if _TEST_TOOL_RE.search(value):
                moved.append(value)
            else:
                kept.append(value)
        pools[field] = kept
    pools["testing"] = moved
    return pools


def _skills_html(style: TemplateStyle, resume: TailoredResumeContent) -> str:
    labels = list(style.skill_labels)
    if not labels:
        labels = ["Languages", "Backend", "Frontend", "Cloud", "DevOps", "Databases", "AI", "Tools"]
    pools = _skill_pools(resume, labels)
    label_buckets = [_label_buckets(label) for label in labels]
    default_labels = {
        "languages": "Languages",
        "backend": "Backend",
        "frontend": "Frontend",
        "cloud": "Cloud",
        "devops": "DevOps",
        "databases": "Databases",
        "ai": "AI",
        "tools": "Tools",
        "testing": "Testing",
    }
    # A template that already names every bucket keeps those names.
    # Cloud and tools fold into DevOps and Engineering when the file uses those labels.
    if style.skill_labels:
        covered = {bucket for group in label_buckets for bucket in group}
        for field, fallback in default_labels.items():
            if field in covered or field in {"testing"}:
                continue
            if field == "cloud" and "devops" in covered:
                continue
            if field in {"cloud", "tools"} and "engineering" in covered:
                continue
            labels.append(fallback)
            label_buckets.append([field])

    covered = {bucket for group in label_buckets for bucket in group}
    used: set[str] = set()
    rows: list[tuple[str, list[str]]] = []
    for label, buckets in zip(labels, label_buckets):
        values: list[str] = []
        for bucket in buckets:
            if bucket and bucket not in used:
                values.extend(pools.get(bucket, []))
                used.add(bucket)
        if "devops" in buckets and "cloud" not in covered and "cloud" not in used:
            values.extend(pools.get("cloud", []))
            used.add("cloud")
        if "engineering" in buckets:
            for extra in ("tools", "cloud"):
                if extra not in covered and extra not in used:
                    values.extend(pools.get(extra, []))
                    used.add(extra)
        cleaned = [value for value in values if value]
        if cleaned:
            rows.append((label, cleaned))
    return "".join(
        f'<p class="skill"><strong>{_esc(label)}:</strong> {_esc(", ".join(values))}</p>' for label, values in rows
    )


def _jobs_html(style: TemplateStyle, resume: TailoredResumeContent) -> str:
    company_style = []
    if style.company_italic:
        company_style.append("font-style:italic")
    # The title cell is bold. The company stays regular unless the sample bolds it.
    company_style.append("font-weight:700" if style.company_bold else "font-weight:400")
    company_style.append(f"color:{style.company_color}")
    company_css = ";".join(company_style)
    terms = _skill_terms(resume)
    blocks: list[str] = []
    for job in resume.experience:
        title = _esc(job.title)
        company = _esc(job.company)
        dates = _esc(job.dates)
        if style.job_pattern == "title_dates_company":
            header = (
                '<table class="job-header"><tr>'
                f'<td class="job-title">{title}</td>'
                f'<td class="job-dates">{dates}</td>'
                "</tr></table>"
                f'<div class="company" style="{company_css}">{company}</div>'
            )
        else:
            company_html = f'<span class="company" style="{company_css}">{company}</span>' if company else ""
            comma = ", " if title and company else ""
            header = (
                '<table class="job-header"><tr>'
                f'<td class="job-title"><strong>{title}</strong>{comma}{company_html}</td>'
                f'<td class="job-dates">{dates}</td>'
                "</tr></table>"
            )
        bullets = "".join(
            f'<p class="duty"><span class="mark">&#8226;</span>{_with_bold_terms(bullet, terms)}</p>'
            for bullet in job.bullets
            if bullet and bullet.strip()
        )
        blocks.append(f'<div class="job">{header}<div class="duties">{bullets}</div></div>')
    return "".join(blocks)


def _education_html(style: TemplateStyle, resume: TailoredResumeContent) -> str:
    blocks: list[str] = []
    for edu in resume.education:
        degree = _esc(edu.degree)
        school = _esc(edu.institution)
        dates = _esc(edu.dates)
        if style.edu_pattern == "stacked":
            body = (
                f'<div class="edu-strong">{degree}</div>'
                f'<div class="edu-strong">{school}</div>'
                f'<div class="edu-dates">{dates}</div>'
            )
        elif style.edu_pattern == "school_degree_dates":
            degree_html = f'<span class="company" style="color:{style.accent_color};font-style:italic">{degree}</span>'
            body = (
                '<table class="job-header"><tr>'
                f'<td><strong>{school}</strong>{", " if school and degree else ""}{degree_html}</td>'
                f'<td class="job-dates">{dates}</td></tr></table>'
            )
        else:
            body = (
                '<table class="job-header"><tr>'
                f'<td><strong>{degree}</strong></td>'
                f'<td class="job-dates">{dates}</td></tr></table>'
                f'<div>{school}</div>'
            )
        blocks.append(f'<div class="edu">{body}</div>')
    return "".join(blocks)


def _section(style: TemplateStyle, kind: str, fallback: str, inner: str, sidebar: bool) -> str:
    if not inner:
        return ""
    icon = _icon(kind) if style.heading_has_icon and not sidebar else ""
    underline = " under" if style.heading_underline else ""
    return (
        f'<section class="block">'
        f'<h2 class="sec{underline}">{icon}{_heading_text(style, kind, fallback)}</h2>'
        f'{inner}</section>'
    )


def _column_html(style: TemplateStyle, resume: TailoredResumeContent, sidebar: bool) -> str:
    sidebar_kinds = set()
    if style.skills_in_sidebar:
        sidebar_kinds.add("skills")
    if style.education_in_sidebar:
        sidebar_kinds.add("education")
    pieces: list[str] = []
    order = list(style.section_order)
    if not sidebar:
        for extra in ("certifications", "languages"):
            if extra not in order:
                order.append(extra)
    for kind in order:
        in_side = kind in sidebar_kinds
        if in_side != sidebar:
            continue
        if kind == "summary" and resume.summary:
            summary = _with_bold_terms(resume.summary, _skill_terms(resume))
            pieces.append(_section(style, kind, "Summary", f'<p class="summary">{summary}</p>', sidebar))
        elif kind == "skills":
            pieces.append(_section(style, kind, "Skills", _skills_html(style, resume), sidebar))
        elif kind == "experience":
            pieces.append(_section(style, kind, "Professional Experience", _jobs_html(style, resume), sidebar))
        elif kind == "education":
            pieces.append(_section(style, kind, "Education", _education_html(style, resume), sidebar))
        elif kind == "certifications" and resume.certifications:
            items = "".join(f'<p class="duty"><span class="mark">&#8226;</span>{_esc(line)}</p>' for line in resume.certifications)
            pieces.append(_section(style, kind, "Certifications", items, sidebar))
        elif kind == "languages" and resume.languages:
            items = "".join(f'<p class="plain">{_esc(line)}</p>' for line in resume.languages)
            pieces.append(_section(style, kind, "Languages", items, sidebar))
    return "".join(pieces)


def _embedded_font_css(font_family: str) -> str:
    """Embed the measured family. FlowCV uses Source Sans Pro or Roboto."""
    global _FONT_CSS
    if _FONT_CSS is None:
        folder = Path(__file__).resolve().parent.parent / "fonts"
        faces: list[str] = []
        for family, files in (
            (
                "Source Sans 3",
                (
                    ("400", "normal", "source-sans-3-400.woff2"),
                    ("700", "normal", "source-sans-3-700.woff2"),
                    ("400", "italic", "source-sans-3-400i.woff2"),
                    ("700", "italic", "source-sans-3-700i.woff2"),
                ),
            ),
            (
                "Roboto",
                (
                    ("400", "normal", "roboto-400.woff2"),
                    ("700", "normal", "roboto-700.woff2"),
                    ("400", "italic", "roboto-400i.woff2"),
                    ("700", "italic", "roboto-700i.woff2"),
                ),
            ),
        ):
            for weight, slant, filename in files:
                path = folder / filename
                if not path.is_file():
                    continue
                payload = base64.b64encode(path.read_bytes()).decode("ascii")
                faces.append(
                    f"@font-face {{ font-family: '{family}'; "
                    f"src: url(data:font/woff2;base64,{payload}) format('woff2'); "
                    f"font-weight: {weight}; font-style: {slant}; font-display: swap; }}"
                )
        _FONT_CSS = "\n".join(faces)
    wanted = []
    if "Source Sans 3" in font_family:
        wanted.append("Source Sans 3")
    if "Roboto" in font_family:
        wanted.append("Roboto")
    return "\n".join(line for line in _FONT_CSS.split("\n") if any(name in line for name in wanted))


def render_template_style_html(style: TemplateStyle, resume: TailoredResumeContent) -> str:
    """Fill the measured style with tailored content. Pagination is Chromium's."""
    headline_text = resume.experience[0].title.strip() if resume.experience and resume.experience[0].title else ""
    headline = f'<p class="headline">{_esc(headline_text)}</p>' if headline_text else ""
    header_inner = (
        f'<h1>{_esc(_display_name(resume.contact.name, headline_text))}</h1>'
        f'{headline}'
        f'{_contact_html(style, resume)}'
    )
    if style.header_bar_color:
        header = f'<header class="bar">{header_inner}</header>'
    else:
        header = f'<header class="plain {style.name_align}">{header_inner}</header>'

    left_margin = f"{style.margin_left:.0f}pt"
    right_margin = f"{style.margin_right:.0f}pt"
    side_width = f"{style.sidebar_width_ratio * 595:.0f}pt"
    if style.sidebar_color:
        # The bar has to be painted in the page box itself. A page margin
        # clips a fixed bar, which leaves a white frame around the sample's
        # sidebar. Inset the text with a repeating table header instead.
        page_margin = "0"
    else:
        # A header band has to be painted on the page itself. A side page
        # margin clips it, which leaves the white frame around the sample's
        # black bar. Inset the text with padding instead.
        if style.header_bar_color:
            page_margin = "28pt 0 28pt 0"
        elif style.header_block_height > 0 and style.name_top > 0:
            page_margin = f"{style.name_top:.1f}pt {right_margin} 28pt {left_margin}"
        else:
            page_margin = f"32pt {right_margin} 28pt {left_margin}"
    sidebar_html = ""
    main_html = f'<main>{header}{_column_html(style, resume, sidebar=False)}</main>'
    side_rule = ""
    if style.sidebar_color:
        edge = "right" if style.sidebar_side == "right" else "left"
        outer_edge = "left" if edge == "right" else "right"
        outer_pad = left_margin if edge == "right" else right_margin
        # The color plate is fixed, so the blue bar is on every page. The text
        # is a normal float, so Skills and Education are printed once. A
        # repeating table header keeps later pages inset without a page margin,
        # which would clip the bar.
        # The plate stops a hair inside the sheet, which leaves a white line
        # down the outer edge. Run it past that edge; the page clips the extra.
        side_rule = (
            f".side-plate {{ position: fixed; top: -8pt; {edge}: -8pt; width: calc({side_width} + 8pt); height: 858pt; "
            f"background: {style.sidebar_color}; z-index: 0; }} "
            f"aside {{ float: {edge}; width: {side_width}; position: relative; z-index: 1; "
            f"background: {style.sidebar_color}; color: {style.sidebar_text_color}; "
            f"padding: 5pt 12pt 12pt 23pt; box-sizing: border-box; }} "
            f"aside .sec, aside .skill, aside .edu, aside .summary, aside .edu-strong, aside .edu-dates, "
            f"aside h2.under {{ color: {style.sidebar_text_color}; border-color: {style.sidebar_text_color}; }} "
            f"aside > section:first-child h2.sec {{ margin-top: 0; }} "
            f"table.sheet {{ width: 100%; border-collapse: collapse; }} "
            f"table.sheet > thead > tr > td, table.sheet > tfoot > tr > td {{ height: 26pt; padding: 0; border: 0; }} "
            f"table.sheet > tbody > tr > td {{ padding: 0; border: 0; vertical-align: top; }} "
            f"main {{ margin-{edge}: {side_width}; padding-{edge}: 12pt; padding-{outer_edge}: {outer_pad}; "
            f"box-sizing: border-box; }}"
        )
        sidebar_html = (
            '<div class="side-plate"></div>'
            '<table class="sheet"><thead><tr><td></td></tr></thead>'
            '<tfoot><tr><td></td></tr></tfoot><tbody><tr><td>'
            f'<aside>{_column_html(style, resume, sidebar=True)}</aside>'
            f'{main_html}'
            '</td></tr></tbody></table>'
        )
        main_html = ""
    bar_rule = ""
    if style.header_bar_color:
        bleed_left = left_margin if not style.sidebar_color else "0"
        bleed_right = right_margin if not style.sidebar_color else "0"
        measured = style.header_bar_height > 0 and style.name_top > 0
        full_width = ""
        if bleed_left != "0":
            full_width = f"width: calc(100% + {bleed_left} + {bleed_right}); "
        # Chromium leaves a thin white strip above a band that starts at y=0.
        # Extend the band past the top of the sheet; the page clips the extra,
        # and the name/title/contact shift by the same amount so they stay put.
        top_overlap = 8.0 if not style.sidebar_color else 0.0
        if measured:
            right_rule = ""
            if style.contact_right_x > 0:
                # contact_right_x is the city text. The icon and its gap sit to the
                # left of that text, matching the sample.
                right_left = style.contact_right_x - style.margin_left - 16
                right_rule = (
                    f"header.bar .c-right {{ position: absolute; left: {right_left:.1f}pt; "
                    f"top: 0; margin-left: 0; }}"
                )
            headline_rule = ""
            if style.headline_top > 0:
                headline_rule = (
                    f"header.bar .headline {{ position: absolute; top: {style.headline_top + top_overlap:.1f}pt; "
                    f"left: {left_margin}; right: {right_margin}; margin: 0; line-height: 1; }}"
                )
            contact_rule = ""
            if style.contact_top > 0:
                contact_rule = (
                    f"header.bar .contact {{ position: absolute; top: {style.contact_top + top_overlap:.1f}pt; "
                    f"left: {left_margin}; right: 20pt; margin: 0; display: block; }}"
                )
            bar_rule = (
                f"header.bar {{ background: {style.header_bar_color}; color: {style.name_color}; "
                f"position: relative; height: {style.header_bar_height + top_overlap:.1f}pt; overflow: hidden; {full_width}"
                f"margin: -{top_overlap:.0f}pt -{bleed_right} {style.after_header:.1f}pt -{bleed_left}; padding: 0; }} "
                f"header.bar h1 {{ position: absolute; top: {style.name_top + top_overlap:.1f}pt; left: {left_margin}; "
                f"right: {right_margin}; margin: 0; line-height: 1; }} "
                f"{headline_rule} {contact_rule} "
                f"header.bar h1, header.bar .headline, header.bar .contact {{ color: {style.name_color}; }} "
                f"{right_rule}"
            )
        else:
            horizontal = f"-{bleed_right}" if bleed_left != "0" else "0"
            left_edge = f"-{bleed_left}" if bleed_left != "0" else "0"
            bar_rule = (
                f"header.bar {{ background: {style.header_bar_color}; color: {style.name_color}; {full_width}"
                f"margin: 0 {horizontal} {style.after_header:.1f}pt {left_edge}; padding: 22pt {left_margin} 16pt; }} "
                f"header.bar h1, header.bar .headline, header.bar .contact {{ color: {style.name_color}; }}"
            )
    if style.header_bar_color or style.sidebar_color:
        first_page = "@page :first { margin: 0; }"
    else:
        first_page = "@page :first { margin-top: 28pt; }"
    text_inset = ""
    if style.header_bar_color and not style.sidebar_color:
        text_inset = f"main {{ padding-left: {left_margin}; padding-right: {right_margin}; }}"
    if style.body_leading and style.body_size:
        line_height = f"{style.body_leading / style.body_size:.3f}"
    else:
        line_height = "1.38"
    contact_pt = style.contact_size if style.contact_size else max(style.body_size - 0.5, 9)
    plain_rule = ""
    if (
        not style.header_bar_color
        and not style.sidebar_color
        and style.header_block_height > 0
        and style.headline_top > style.name_top
    ):
        # Place the name, title, and contact on the sample's measured lines.
        # Flow margins were opening a different gap between each row.
        headline_offset = style.headline_top - style.name_top
        contact_offset = style.contact_top - style.name_top if style.contact_top > style.name_top else headline_offset + 8
        plain_rule = (
            f"header.plain {{ position: relative; height: {style.header_block_height:.1f}pt; margin: 0; }} "
            f"header.plain h1 {{ position: absolute; top: 0; left: 0; right: 0; margin: 0; line-height: 1; "
            f"color: {style.name_color}; }} "
            f"header.plain .headline {{ position: absolute; top: {headline_offset:.1f}pt; left: 0; right: 0; "
            f"margin: 0; line-height: 1; }} "
            f"header.plain .contact {{ position: absolute; top: {contact_offset:.1f}pt; left: 0; right: 0; margin: 0; }}"
        )
    font_css = _embedded_font_css(style.font_family)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{_esc(resume.contact.name)}</title>
<style>
  {font_css}
  @page {{ size: A4; margin: {page_margin}; }}
  {first_page}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 0; font-family: {style.font_family}; color: {style.body_color}; font-size: {style.body_size}pt; line-height: {line_height}; }}
  h1 {{ margin: 0; font-size: {style.name_size}pt; font-weight: 700; line-height: 1.05; text-align: {style.name_align}; color: {style.name_color}; }}
  .headline {{ margin: 2pt 0 0; font-size: {style.headline_size}pt; color: {style.headline_color}; font-style: {"italic" if style.headline_italic else "normal"}; font-weight: 400; text-align: {style.name_align}; }}
  header.plain {{ margin: 0 0 8pt; text-align: {style.name_align}; }}
  .contact {{ margin-top: 8pt; font-size: {contact_pt:.1f}pt; font-weight: 400; }}
  .contact.row {{ display: flex; flex-wrap: wrap; gap: 8pt 16pt; align-items: center; }}
  .contact.center {{ justify-content: center; }}
  .contact.spread {{ flex-wrap: nowrap; justify-content: space-between; gap: 12pt; }}
  .contact.extra {{ margin-top: 3pt; }}
  .contact.stack {{ display: flex; flex-direction: column; gap: 3pt; align-items: { "center" if style.contact_align == "center" else "flex-start" }; }}
  .c-left {{ display: inline-flex; gap: 14pt; align-items: center; min-width: 0; }}
  .c-right {{ margin-left: auto; white-space: nowrap; }}
  .c-item {{ display: inline-flex; align-items: center; gap: 5pt; }}
  .c-icon {{ width: 11pt; height: 11pt; flex: 0 0 auto; }}
  h2.sec {{ margin: {style.section_gap:.1f}pt 0 {style.heading_gap:.1f}pt; font-size: {style.heading_size}pt; font-weight: 700; line-height: 1; color: {style.heading_color}; letter-spacing: 0; display: flex; align-items: center; gap: 14pt; }}
  header.bar + section h2.sec, header.plain + section h2.sec {{ margin-top: 0; }}
  h2.under {{ border-bottom: 1px solid {style.heading_color}; padding-bottom: 2pt; }}
  .sec-icon {{ width: 15pt; height: 15pt; flex: 0 0 auto; }}
  .summary {{ margin: 0; }}
  .skill {{ margin: 0; }}
  .job {{ margin: 0 0 8pt; }}
  table.job-header {{ width: 100%; border-collapse: collapse; }}
  table.job-header td {{ padding: 0; vertical-align: baseline; font-size: {style.job_header_size}pt; }}
  .job-title {{ font-weight: 700; }}
  .job-title .company {{ font-weight: 400; }}
  .job-dates {{ text-align: right; white-space: nowrap; font-weight: 400; padding-left: 10pt; width: 1%; }}
  .company {{ margin-top: 1pt; }}
  .duty {{ margin: 0; padding-left: 11pt; break-inside: avoid; page-break-inside: avoid; }}
  .mark {{ display: inline-block; width: 11pt; margin-left: -11pt; }}
  .edu {{ margin: 0 0 4pt; }}
  .edu-strong {{ font-weight: 700; }}
  .edu-dates {{ font-weight: 400; }}
  .plain {{ margin: 0; }}
  h2.sec, table.job-header, .company {{ break-after: avoid; page-break-after: avoid; }}
  .skill, .edu {{ break-inside: avoid; page-break-inside: avoid; }}
  {text_inset}
  {bar_rule}
  {side_rule}
  {plain_rule}
</style>
</head>
<body>
{sidebar_html}
{main_html}
</body>
</html>"""


def render_uploaded_pdf_html(pdf_path: Path, resume: TailoredResumeContent) -> str | None:
    """HTML for one uploaded resume, or None when the file has no measurable text."""
    style = analyze_template_pdf(pdf_path)
    if style is None:
        return None
    return render_template_style_html(style, resume)
