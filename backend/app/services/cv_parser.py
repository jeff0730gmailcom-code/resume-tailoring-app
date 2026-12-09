"""CV text extraction service.

Extracts raw text from an uploaded PDF or DOCX master CV so it can be sent
to the AI tailoring step.
"""
from pathlib import Path

from docx import Document
from docx.document import Document as DocumentObject
from pypdf import PdfReader

from app.services.text_sanitize import strip_broken_characters


class CvParsingError(Exception):
    """Raised when a CV file cannot be parsed into text."""


def extract_text_from_cv(file_path: Path, document: DocumentObject | None = None) -> str:
    """Extract plain text from a PDF or DOCX file.

    document, when the caller already loaded the DOCX (e.g. to also run
    style extraction / bullet-count detection on it — see
    app/api/routes/resume.py's upload handler), avoids re-parsing the same
    file from disk a second time.

    Raises CvParsingError if the file type is unsupported or extraction
    yields no usable text (e.g. a scanned/image-only PDF).
    """
    suffix = file_path.suffix.lower()

    if suffix == ".pdf":
        text = _extract_from_pdf(file_path)
    elif suffix == ".docx":
        text = _extract_from_docx(file_path, document)
    else:
        raise CvParsingError(f"Unsupported file type: {suffix}")

    text = strip_broken_characters(text.strip())
    if not text:
        raise CvParsingError(
            "No text could be extracted from this file. If it's a scanned "
            "PDF (image-only), please upload a text-based PDF or DOCX instead."
        )
    return text


def _extract_from_pdf(file_path: Path) -> str:
    """Read a PDF in visual order.

    pypdf follows the content stream. Two-column and header-above-bullet
    resumes then come out with every bullet first and the employer/dates
    later, often after Education, and some generators repeat that stream
    several times. PyMuPDF's sort follows the page from top to bottom, so
    each job's company and dates stay with that job.
    """
    visual = _extract_pdf_visual_order(file_path)
    if visual.strip():
        return visual

    try:
        reader = PdfReader(str(file_path))
    except Exception as exc:  # noqa: BLE001 - surface as a parsing error
        raise CvParsingError(f"Could not read PDF file: {exc}") from exc

    pages_text = []
    for page in reader.pages:
        pages_text.append(page.extract_text() or "")
    return "\n".join(pages_text)


def _extract_pdf_visual_order(file_path: Path) -> str:
    try:
        import fitz
    except Exception:  # noqa: BLE001 - pypdf remains the fallback
        return ""
    try:
        document = fitz.open(str(file_path))
    except Exception:  # noqa: BLE001 - caller falls back to pypdf
        return ""
    try:
        main_parts: list[str] = []
        side_parts: list[str] = []
        for page in document:
            sidebar = _sidebar_cut(page)
            if sidebar is None:
                main_parts.append(page.get_text("text", sort=True) or "")
                continue
            main_words, side_words = _split_column_words(page, sidebar)
            main_parts.append(_words_to_lines(main_words))
            side_text = _words_to_lines(side_words)
            if side_text:
                side_parts.append(side_text)
        # The sidebar is a second column (skills, education). Reading it on
        # the same line as a job glues "Engineering: SaaS" onto the employer.
        # Finish the main column first, then append the sidebar.
        return "\n".join(part for part in main_parts + side_parts if part.strip())
    except Exception:  # noqa: BLE001
        return ""
    finally:
        document.close()


def _sidebar_cut(page) -> tuple[str, float] | None:
    """Return (side, x cut) for a full-height colored bar, or None."""
    width = float(page.rect.width)
    height = float(page.rect.height)
    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        fill = drawing.get("fill")
        if rect is None or fill is None or len(fill) < 3:
            continue
        if rect.height < height * 0.65 or not (width * 0.16 <= rect.width <= width * 0.46):
            continue
        red, green, blue = fill[:3]
        if 0.2126 * red + 0.7152 * green + 0.0722 * blue > 0.8:
            continue
        if rect.x0 < width * 0.2:
            return "left", float(rect.x1)
        return "right", float(rect.x0)
    return None


def _split_column_words(page, sidebar: tuple[str, float]) -> tuple[list, list]:
    side, cut = sidebar
    main_words: list = []
    side_words: list = []
    for word in page.get_text("words") or []:
        x0, _y0, x1 = word[0], word[1], word[2]
        in_side = x1 <= cut + 4 if side == "left" else x0 >= cut - 4
        (side_words if in_side else main_words).append(word)
    return main_words, side_words


def _words_to_lines(words: list) -> str:
    """Join words that share a baseline. Columns are already separated."""
    if not words:
        return ""
    ordered = sorted(words, key=lambda word: (round(word[1], 0), word[0]))
    lines: list[list] = []
    current: list = []
    current_y: float | None = None
    for word in ordered:
        if current_y is None or abs(word[1] - current_y) <= 3:
            current.append(word)
            if current_y is None:
                current_y = word[1]
        else:
            lines.append(current)
            current = [word]
            current_y = word[1]
    if current:
        lines.append(current)
    text_lines: list[str] = []
    for group in lines:
        group.sort(key=lambda word: word[0])
        text_lines.append(" ".join(word[4] for word in group if word[4].strip()))
    return "\n".join(line for line in text_lines if line.strip())


def _extract_from_docx(file_path: Path, document: DocumentObject | None = None) -> str:
    try:
        doc = document if document is not None else Document(str(file_path))
    except Exception as exc:  # noqa: BLE001 - surface as a parsing error
        raise CvParsingError(f"Could not read DOCX file: {exc}") from exc

    paragraphs = [p.text for p in doc.paragraphs]

    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                paragraphs.append(cell.text)

    return "\n".join(paragraphs)
