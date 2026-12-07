"""Turn a pasted block, a file, a call transcript or a web page into one clean source.

Add Knowledge starts from messy input. This module only reads: it decodes, cleans and
bounds the text, names where it came from, and says plainly what it did to it (trimmed,
timestamps removed). It never writes to the Brain and never opens a network connection of
its own. A web page is read through a fetcher the caller supplies (the same tenant-bound,
public-address-pinned research retrieval provider the Research engine uses).

Every refusal is an ``IngestError`` carrying a stable ``code`` and a sentence a person can
act on.
"""

from __future__ import annotations

import html
import io
import re
import socket
import zipfile
from dataclasses import dataclass, field
from datetime import date
from typing import Callable
from urllib.parse import urlsplit

#: What one source may carry as supporting detail. Matches the proposal body limit.
MAX_SOURCE_CHARS = 20_000
#: Larger input is refused before it is read, not silently cut.
MAX_UPLOAD_BYTES = 2_000_000
MAX_PASTE_CHARS = 400_000

KINDS = ("paste", "file", "transcript", "page")
_TEXT_SUFFIXES = (".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log", ".text")
_HTML_SUFFIXES = (".html", ".htm")
_CAPTION_SUFFIXES = (".vtt", ".srt")
_EXCEL_SUFFIXES = (".xlsx",)
SUPPORTED_FILES = (
    "text, Markdown, CSV, Excel (.xlsx), JSON, HTML, captions (.vtt, .srt), Word (.docx) and PDF"
)


class IngestError(ValueError):
    """The input cannot become a source. ``code`` is stable; the message is for a person."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class IngestedSource:
    kind: str
    text: str
    source_ref: str
    observed_on: date
    title_hint: str = ""
    original_chars: int = 0
    truncated: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)
    parse_quality: dict[str, int | float] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "text": self.text,
            "source_ref": self.source_ref,
            "observed_on": self.observed_on.isoformat(),
            "title_hint": self.title_hint,
            "original_chars": self.original_chars,
            "truncated": self.truncated,
            "notes": list(self.notes),
            "parse_quality": dict(self.parse_quality),
        }


# ---------------------------------------------------------------------------
# Cleaning
# ---------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BLANKS = re.compile(r"\n{3,}")
_SPACES = re.compile(r"[ \t\u00a0]+")


def clean_text(raw: str) -> str:
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", text)
    text = "\n".join(_SPACES.sub(" ", line).strip() for line in text.split("\n"))
    return _BLANKS.sub("\n\n", text).strip()


def _bound(text: str, notes: list[str]) -> tuple[str, bool, int]:
    original = len(text)
    if original <= MAX_SOURCE_CHARS:
        return text, False, original
    cut = text[:MAX_SOURCE_CHARS]
    # Cut on a sentence or line end when one is close, so the kept text ends cleanly.
    boundary = max(cut.rfind("\n"), cut.rfind(". "))
    if boundary > MAX_SOURCE_CHARS * 0.8:
        cut = cut[: boundary + 1]
    notes.append(
        f"This is long ({original:,} characters). Kept the first {len(cut):,}; "
        "the rest is not saved. Split it up if the rest matters."
    )
    return cut.strip(), True, original


_SCRIPT = re.compile(r"<(script|style|noscript|template)\b[^>]*>.*?</\1>", re.I | re.S)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_BLOCK_END = re.compile(r"</(p|div|li|tr|h[1-6]|section|article|blockquote)>|<br\s*/?>", re.I)
_TAG = re.compile(r"<[^>]+>")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def html_to_text(markup: str) -> tuple[str, str]:
    """Readable text and the page title from HTML."""

    title_match = _TITLE.search(markup)
    title = clean_text(html.unescape(_TAG.sub(" ", title_match.group(1)))) if title_match else ""
    body = _COMMENT.sub(" ", _SCRIPT.sub(" ", markup))
    body = _BLOCK_END.sub("\n", body)
    body = html.unescape(_TAG.sub(" ", body))
    return clean_text(body), title


def _decode(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _docx_text(raw: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise IngestError(
            "unreadable", "That Word file could not be opened. Save it again or paste the text."
        ) from exc
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    return clean_text(html.unescape(_TAG.sub("", xml)))


_XLSX_MAX_UNCOMPRESSED_BYTES = 12_000_000
_XLSX_MAX_SHEETS = 20
_XLSX_MAX_ROWS_PER_SHEET = 500
_XLSX_MAX_COLS_PER_ROW = 40
_XLSX_COL_REF = re.compile(r"^([A-Z]{1,3})\d+$")


def _xlsx_col_index(cell_ref: str) -> int:
    match = _XLSX_COL_REF.match(cell_ref.upper())
    if not match:
        return -1
    idx = 0
    for ch in match.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


_XML_ENTITY_DECL = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _safe_xml_fromstring(xml_bytes: bytes):
    import xml.etree.ElementTree as ET

    if _XML_ENTITY_DECL.search(xml_bytes):
        raise IngestError(
            "unreadable",
            "That Excel file contains unsupported XML declarations. Save it as a standard .xlsx or CSV.",
        )
    return ET.fromstring(xml_bytes)


def _xlsx_text_with_quality(raw: bytes) -> tuple[str, dict[str, int | float]]:
    """Extract clean Markdown/TSV sheet text and quality metrics from an .xlsx workbook."""
    import xml.etree.ElementTree as ET

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            total_uncompressed = sum(info.file_size for info in archive.infolist())
            if total_uncompressed > _XLSX_MAX_UNCOMPRESSED_BYTES:
                raise IngestError(
                    "too_large",
                    "That Excel workbook expands past the safe memory ceiling. Export the relevant tab as CSV or upload a smaller workbook.",
                )
            names = set(archive.namelist())
            if "xl/workbook.xml" not in names:
                raise IngestError(
                    "unreadable",
                    "That Excel file could not be opened. Save it as .xlsx or CSV and try again.",
                )

            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in names:
                sst_root = _safe_xml_fromstring(archive.read("xl/sharedStrings.xml"))
                for si in sst_root.iter():
                    if si.tag.endswith("}si") or si.tag == "si":
                        parts = [
                            t.text or ""
                            for t in si.iter()
                            if t.tag.endswith("}t") or t.tag == "t"
                        ]
                        shared_strings.append("".join(parts))

            rel_targets: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rels_root = _safe_xml_fromstring(archive.read("xl/_rels/workbook.xml.rels"))
                for rel in rels_root.iter():
                    if rel.tag.endswith("}Relationship") or rel.tag == "Relationship":
                        rid = rel.attrib.get("Id", "")
                        target = rel.attrib.get("Target", "").lstrip("/")
                        if rid and target:
                            if not target.startswith("xl/"):
                                target = f"xl/{target}"
                            rel_targets[rid] = target

            wb_root = _safe_xml_fromstring(archive.read("xl/workbook.xml"))
            sheet_specs: list[tuple[str, str]] = []
            for idx, elem in enumerate(wb_root.iter(), start=1):
                if elem.tag.endswith("}sheet") or elem.tag == "sheet":
                    sheet_name = (elem.attrib.get("name") or f"Sheet {idx}").strip()
                    rid = ""
                    for attr_k, attr_v in elem.attrib.items():
                        if attr_k.endswith("}id") or attr_k == "r:id":
                            rid = attr_v
                            break
                    path = rel_targets.get(rid, f"xl/worksheets/sheet{idx}.xml")
                    if path in names:
                        sheet_specs.append((sheet_name, path))
                    if len(sheet_specs) >= _XLSX_MAX_SHEETS:
                        break

            if not sheet_specs:
                for path in sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))[:_XLSX_MAX_SHEETS]:
                    sheet_specs.append((path.rsplit("/", 1)[-1].removesuffix(".xml"), path))

            rendered_sheets: list[str] = []
            total_rows = 0
            for sheet_name, path in sheet_specs:
                sheet_root = _safe_xml_fromstring(archive.read(path))
                sheet_lines: list[str] = []
                row_count = 0
                for row_elem in sheet_root.iter():
                    if not (row_elem.tag.endswith("}row") or row_elem.tag == "row"):
                        continue
                    if row_count >= _XLSX_MAX_ROWS_PER_SHEET:
                        break
                    cells_by_col: dict[int, str] = {}
                    fallback_col = 0
                    for cell in row_elem:
                        if not (cell.tag.endswith("}c") or cell.tag == "c"):
                            continue
                        col_idx = _xlsx_col_index(cell.attrib.get("r", ""))
                        if col_idx < 0:
                            col_idx = fallback_col
                        fallback_col = col_idx + 1
                        if col_idx >= _XLSX_MAX_COLS_PER_ROW:
                            continue
                        cell_type = cell.attrib.get("t", "")
                        val = ""
                        if cell_type == "inlineStr":
                            val = "".join(
                                t.text or ""
                                for t in cell.iter()
                                if t.tag.endswith("}t") or t.tag == "t"
                            )
                        else:
                            v_elem = next(
                                (ch for ch in cell if ch.tag.endswith("}v") or ch.tag == "v"),
                                None,
                            )
                            raw_v = (v_elem.text or "") if v_elem is not None else ""
                            if cell_type == "s":
                                try:
                                    s_idx = int(raw_v)
                                    val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                                except ValueError:
                                    val = ""
                            elif cell_type == "b":
                                val = "TRUE" if raw_v == "1" else "FALSE"
                            else:
                                val = raw_v
                        cleaned_cell = _SPACES.sub(" ", str(val).replace("\n", " ").replace("|", "/")).strip()
                        if cleaned_cell:
                            cells_by_col[col_idx] = cleaned_cell
                    if cells_by_col:
                        max_col = min(max(cells_by_col), _XLSX_MAX_COLS_PER_ROW - 1)
                        ordered = [cells_by_col.get(c, "") for c in range(max_col + 1)]
                        sheet_lines.append(" | ".join(ordered).rstrip())
                        row_count += 1
                if sheet_lines:
                    total_rows += row_count
                    rendered_sheets.append(f"## {sheet_name}\n" + "\n".join(sheet_lines))
    except IngestError:
        raise
    except (zipfile.BadZipFile, ET.ParseError, KeyError, OSError, ValueError) as exc:
        raise IngestError(
            "unreadable",
            "That Excel file could not be read. Save it as .xlsx or CSV, or paste the rows.",
        ) from exc

    text = clean_text("\n\n".join(rendered_sheets))
    quality: dict[str, int | float] = {
        "sheets_read": len(sheet_specs),
        "non_empty_sheets": len(rendered_sheets),
        "rows_read": total_rows,
        "extracted_chars": len(text),
    }
    if not text:
        raise IngestError(
            "empty",
            "That Excel workbook has no readable text cells yet. Add rows or paste the text.",
        )
    return text, quality


#: A multi-page PDF this empty is a scan, not knowledge: refuse it instead of saving
#: near-empty text that will read back as nothing.
_DEGENERATE_MIN_PAGES = 4
_DEGENERATE_EMPTY_PAGE_CHARS = 15
_DEGENERATE_EMPTY_PAGE_RATIO = 0.75
_DEGENERATE_MIN_BYTES_FOR_RATIO = 20_000
_DEGENERATE_MIN_CHARS_PER_PAGE = 25


def _pdf_text_with_quality(raw: bytes) -> tuple[str, dict[str, int | float]]:
    """Readable PDF text plus honest parse-quality metrics for the source receipt.

    A multi-page PDF that is almost all blank pages, or that extracts a degenerate
    characters-per-byte ratio, is a scanned or garbled document: refuse it with a reason
    a person can act on rather than saving almost no text.
    """
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as exc:  # pragma: no cover - pypdf ships with the backend
        raise IngestError(
            "unsupported_type", "Reading PDFs is not available here. Paste the text instead."
        ) from exc
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            raise IngestError(
                "unreadable", "That PDF is password protected. Remove the password or paste the text."
            )
        page_texts = [(page.extract_text() or "") for page in reader.pages[:60]]
    except IngestError:
        raise
    except (PyPdfError, ValueError, OSError, KeyError) as exc:
        raise IngestError(
            "unreadable", "That PDF could not be read. Paste the text instead."
        ) from exc
    text = clean_text("\n\n".join(page_texts))
    pages_read = len(page_texts)
    empty_pages = sum(
        1 for page in page_texts if len(clean_text(page)) < _DEGENERATE_EMPTY_PAGE_CHARS
    )
    quality: dict[str, int | float] = {
        "pages_read": pages_read,
        "empty_pages": empty_pages,
        "extracted_chars": len(text),
        "chars_per_byte_ratio": round(len(text) / max(1, len(raw)), 4),
    }
    if pages_read >= _DEGENERATE_MIN_PAGES and (
        empty_pages / pages_read >= _DEGENERATE_EMPTY_PAGE_RATIO
        or (
            len(raw) >= _DEGENERATE_MIN_BYTES_FOR_RATIO
            and len(text) < pages_read * _DEGENERATE_MIN_CHARS_PER_PAGE
        )
    ):
        raise IngestError(
            "degenerate_parse",
            f"That {pages_read}-page PDF yielded almost no readable text "
            f"({empty_pages} blank pages). It may be a scanned image PDF; paste the text instead.",
        )
    return text, quality


def _pdf_text(raw: bytes) -> str:
    return _pdf_text_with_quality(raw)[0]


# ---------------------------------------------------------------------------
# Transcripts
# ---------------------------------------------------------------------------

_CUE_TIME = re.compile(r"^\s*\d{1,2}:\d{2}(?::\d{2})?[.,]?\d*\s*-->\s*\d{1,2}:\d{2}")
_CUE_NUMBER = re.compile(r"^\s*\d{1,5}\s*$")
_LEADING_STAMP = re.compile(r"^\s*[\[(]?\s*\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\s*[\])]?\s*[-–—]?\s*")
_TRAILING_STAMP = re.compile(r"\s*[\[(]\s*\d{1,2}:\d{2}(?::\d{2})?\s*[\])]\s*(?=:)")
_SPEAKER = re.compile(r"^([A-Z][\w.'’-]*(?:\s[A-Z][\w.'’-]*){0,3}|Speaker\s*\d+|Unknown)\s*:\s*(.+)$")


def normalize_transcript(raw: str) -> tuple[str, int]:
    """Speaker turns, one per line, without timestamps or caption plumbing.

    Returns the text and how many distinct speakers were recognised (zero when the input
    has no ``Name:`` turns, which is fine: it is then kept as plain text).
    """

    turns: list[tuple[str, str]] = []
    for line in clean_text(raw).split("\n"):
        if not line or line.upper().startswith("WEBVTT") or _CUE_TIME.match(line):
            continue
        if _CUE_NUMBER.match(line) or line.upper().startswith(("NOTE ", "STYLE", "REGION")):
            continue
        line = _TRAILING_STAMP.sub("", _LEADING_STAMP.sub("", line)).strip()
        if not line:
            continue
        match = _SPEAKER.match(line)
        if match:
            speaker, said = match.group(1).strip(), match.group(2).strip()
            if turns and turns[-1][0] == speaker:
                # Captions repeat the speaker on every cue: one person talking is one turn.
                turns[-1] = (speaker, f"{turns[-1][1]} {said}")
            else:
                turns.append((speaker, said))
        elif turns and turns[-1][0]:
            speaker, said = turns[-1]
            turns[-1] = (speaker, f"{said} {line}")
        else:
            turns.append(("", line))
    speakers = {speaker for speaker, _ in turns if speaker}
    text = "\n".join(f"{speaker}: {said}" if speaker else said for speaker, said in turns)
    return text, len(speakers)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def _require_text(raw: str, *, what: str) -> str:
    text = clean_text(raw)
    if not text:
        raise IngestError("empty", f"There is nothing in that {what} to add yet.")
    if len(text) < 12:
        raise IngestError(
            "too_short",
            "That is too short to be knowledge. Say it as a full sentence, "
            "for example “We reply to inbound demo requests within 15 minutes.”",
        )
    return text


def _slug(value: str, *, limit: int = 60) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")[:limit] or "untitled"


def ingest_paste(raw: str, *, observed_on: date) -> IngestedSource:
    if len(str(raw or "")) > MAX_PASTE_CHARS:
        raise IngestError(
            "too_large",
            f"That is more than {MAX_PASTE_CHARS:,} characters. Paste the part that matters.",
        )
    notes: list[str] = []
    text, truncated, original = _bound(_require_text(raw, what="text"), notes)
    return IngestedSource(
        kind="paste",
        text=text,
        source_ref=f"paste:{observed_on.isoformat()}",
        observed_on=observed_on,
        original_chars=original,
        truncated=truncated,
        notes=tuple(notes),
    )


def ingest_transcript(
    raw: str, *, observed_on: date, call_title: str = ""
) -> IngestedSource:
    if len(str(raw or "")) > MAX_PASTE_CHARS * 2:
        raise IngestError(
            "too_large", "That transcript is very long. Paste the part of the call that matters."
        )
    cleaned = _require_text(raw, what="transcript")
    notes: list[str] = []
    text, speakers = normalize_transcript(cleaned)
    if not text:
        raise IngestError("empty", "There is no spoken text in that transcript.")
    if speakers:
        notes.append(
            f"Read {speakers} speaker{'s' if speakers != 1 else ''}; timestamps removed."
        )
    text, truncated, original = _bound(text, notes)
    title = clean_text(call_title)[:80]
    label = _slug(title, limit=48) if title else "call"
    return IngestedSource(
        kind="transcript",
        text=text,
        source_ref=f"call:{observed_on.isoformat()}:{label}",
        observed_on=observed_on,
        title_hint=title,
        original_chars=original,
        truncated=truncated,
        notes=tuple(notes),
    )


def ingest_file(
    name: str, raw: bytes, *, observed_on: date, content_type: str = ""
) -> IngestedSource:
    filename = (str(name or "").strip().replace("\\", "/").rsplit("/", 1)[-1])[:120]
    if not raw:
        raise IngestError("empty", "That file is empty.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise IngestError(
            "too_large",
            f"That file is {len(raw) / 1_000_000:.1f} MB. The limit is "
            f"{MAX_UPLOAD_BYTES // 1_000_000} MB. Upload the part that matters.",
        )
    lower = filename.lower()
    notes: list[str] = []
    title = ""
    kind = "file"
    parse_quality: dict[str, int | float] = {}
    if lower.endswith(".pdf") or raw.startswith(b"%PDF"):
        text, parse_quality = _pdf_text_with_quality(raw)
        page_word = "page" if parse_quality["pages_read"] == 1 else "pages"
        blank_word = "page" if parse_quality["empty_pages"] == 1 else "pages"
        notes.append(
            f"Read {parse_quality['pages_read']} PDF {page_word}; "
            f"{parse_quality['empty_pages']} blank {blank_word}."
        )
        if not text:
            raise IngestError(
                "unreadable",
                "That PDF has no readable text (it may be a scan). Paste the text instead.",
            )
    elif lower.endswith(_EXCEL_SUFFIXES):
        text, parse_quality = _xlsx_text_with_quality(raw)
        sheet_word = "sheet" if parse_quality["non_empty_sheets"] == 1 else "sheets"
        row_word = "row" if parse_quality["rows_read"] == 1 else "rows"
        notes.append(
            f"Read Excel workbook ({parse_quality['non_empty_sheets']} {sheet_word}, "
            f"{parse_quality['rows_read']} {row_word})."
        )
    elif lower.endswith(".docx") or raw.startswith(b"PK\x03\x04"):
        if not lower.endswith(".docx"):
            raise IngestError(
                "unsupported_type", f"That file type is not supported. Use {SUPPORTED_FILES}."
            )
        text = _docx_text(raw)
        notes.append("Read as a Word document.")
    elif lower.endswith(_HTML_SUFFIXES):
        text, title = html_to_text(_decode(raw))
    elif lower.endswith(_CAPTION_SUFFIXES):
        text, speakers = normalize_transcript(_decode(raw))
        kind = "transcript"
        notes.append("Captions read as a call transcript; timestamps removed.")
    elif lower.endswith(_TEXT_SUFFIXES) or content_type.startswith("text/"):
        text = clean_text(_decode(raw))
    else:
        raise IngestError(
            "unsupported_type",
            f"{filename or 'That file'} is not a type Add Knowledge can read yet. "
            f"Use {SUPPORTED_FILES}, or paste the text.",
        )
    if "\x00" in text or text.count("\ufffd") > max(20, len(text) // 20):
        raise IngestError(
            "unreadable", "That file does not look like text. Paste the text instead."
        )
    text = _require_text(text, what="file")
    if kind == "file" and not title:
        # A document's own first heading names it better than its file name ("Voice guide.md").
        heading = re.search(r"^\s*#{1,3}\s+(.+?)\s*$", text, re.M)
        if heading:
            title = clean_text(heading.group(1))[:120]
    text, truncated, original = _bound(text, notes)
    source_ref = (
        f"call:{observed_on.isoformat()}:{_slug(filename.rsplit('.', 1)[0], limit=48)}"
        if kind == "transcript"
        else f"file:{_slug(filename, limit=100)}"
    )
    return IngestedSource(
        kind=kind,
        text=text,
        source_ref=source_ref,
        observed_on=observed_on,
        title_hint=title or filename.rsplit(".", 1)[0].replace("_", " ").replace("-", " ")[:80],
        original_chars=original,
        truncated=truncated,
        notes=tuple(notes),
        parse_quality=parse_quality,
    )


# ---------------------------------------------------------------------------
# Web pages (read through a caller-supplied, already-safe fetcher)
# ---------------------------------------------------------------------------

PageFetcher = Callable[[str], str]
_BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp")


def validate_page_url(raw: str) -> str:
    """A public http(s) address, or an ``IngestError`` that says what to fix."""

    url = str(raw or "").strip()
    if not url:
        raise IngestError("bad_url", "Paste the web address of the page.")
    if "://" not in url:
        url = f"https://{url}"
    if len(url) > 2000 or any(ord(character) < 33 for character in url):
        raise IngestError("bad_url", "That does not look like a web address.")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError as exc:
        raise IngestError("bad_url", "That does not look like a web address.") from exc
    if parts.scheme not in {"http", "https"} or not host or parts.username or parts.password:
        raise IngestError(
            "bad_url", "Use a normal web address that starts with https:// and has no login in it."
        )
    if "." not in host or host.endswith(_BLOCKED_SUFFIXES) or host == "localhost":
        raise IngestError("bad_url", "Only public web pages can be read.")
    if re.fullmatch(r"[\d.]+|[0-9a-f:]+", host):
        raise IngestError("bad_url", "Use the page's name, not a numeric address.")
    return url


def public_host_addresses(hostname: str) -> tuple[str, ...]:
    """DNS answers for a provider host. The adapter itself rejects any non-public address."""

    return tuple(
        dict.fromkeys(
            str(sockaddr[0])
            for _family, _type, _proto, _canonname, sockaddr in socket.getaddrinfo(
                hostname, 443, type=socket.SOCK_STREAM
            )
        )
    )


def ingest_page(url: str, *, observed_on: date, fetch: PageFetcher) -> IngestedSource:
    safe_url = validate_page_url(url)
    try:
        fetched = fetch(safe_url)
    except IngestError:
        raise
    text = str(fetched or "")
    title = ""
    if re.search(r"<(html|body|head|p|div)\b", text[:2000], re.I):
        text, title = html_to_text(text)
    else:
        text = clean_text(text)
    heading = re.search(r"^\s*#\s+(.+)$", text, re.M)
    if heading and not title:
        title = clean_text(heading.group(1))[:120]
    if not text:
        raise IngestError(
            "page_empty",
            "That page came back empty (it may need a login or build its text in the browser). "
            "Paste the text from it instead.",
        )
    text = _require_text(text, what="page")
    notes: list[str] = []
    text, truncated, original = _bound(text, notes)
    return IngestedSource(
        kind="page",
        text=text,
        source_ref=f"page:{safe_url}"[:512],
        observed_on=observed_on,
        title_hint=title[:120],
        original_chars=original,
        truncated=truncated,
        notes=tuple(notes),
    )


MAX_CHUNKS_PER_DOCUMENT = 20
_HEADING_SPLIT = re.compile(r"(?m)(?=^#{1,2}\s+\S)")


def ingest_chunked_source(
    raw: str,
    *,
    source_ref: str,
    observed_on: date,
    title_hint: str = "",
    max_chunks: int = MAX_CHUNKS_PER_DOCUMENT,
) -> list[IngestedSource]:
    """Split a long text or markdown document (> MAX_SOURCE_CHARS) into bounded section chunks.

    Each chunk stays within ``MAX_SOURCE_CHARS``, preserves heading context when present,
    and receives a deterministic ``{source_ref}#part-{index}`` reference when more than
    one chunk is produced.
    """
    if len(str(raw or "")) > MAX_PASTE_CHARS:
        raise IngestError(
            "paste_too_long",
            f"That text is over {MAX_PASTE_CHARS:,} characters. Split it into smaller pieces first.",
        )
    cleaned = _require_text(clean_text(raw), what="document")
    base_ref = str(source_ref or "paste:document").strip()[:480]
    base_title = clean_text(title_hint)[:100]
    if len(cleaned) <= MAX_SOURCE_CHARS:
        return [
            IngestedSource(
                kind="paste",
                text=cleaned,
                source_ref=base_ref,
                observed_on=observed_on,
                title_hint=base_title,
                original_chars=len(cleaned),
                truncated=False,
                notes=(),
            )
        ]

    sections = [part.strip() for part in _HEADING_SPLIT.split(cleaned) if part.strip()]
    chunks: list[str] = []
    current = ""
    for section in sections:
        candidate = f"{current}\n\n{section}".strip() if current else section
        if len(candidate) <= MAX_SOURCE_CHARS:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        remaining = section
        while len(remaining) > MAX_SOURCE_CHARS:
            window = remaining[:MAX_SOURCE_CHARS]
            boundary = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(". "))
            if boundary < int(MAX_SOURCE_CHARS * 0.5):
                boundary = MAX_SOURCE_CHARS
            else:
                boundary += 1
            chunks.append(remaining[:boundary].strip())
            remaining = remaining[boundary:].strip()
        current = remaining
    if current:
        chunks.append(current)

    capped_limit = max(1, min(int(max_chunks), MAX_CHUNKS_PER_DOCUMENT))
    was_capped = len(chunks) > capped_limit
    kept = chunks[:capped_limit]
    results: list[IngestedSource] = []
    total = len(kept)
    for idx, chunk_text in enumerate(kept, start=1):
        heading = re.search(r"^\s*#{1,2}\s+(.+)$", chunk_text, re.M)
        section_title = clean_text(heading.group(1))[:80] if heading else f"Part {idx}"
        chunk_title = f"{base_title} — {section_title}"[:120] if base_title else section_title[:120]
        notes: list[str] = [f"Part {idx} of {total} from {len(cleaned):,}-character document."]
        if was_capped and idx == total:
            notes.append(f"Stopped at {capped_limit} parts; split the remainder separately.")
        results.append(
            IngestedSource(
                kind="paste",
                text=chunk_text,
                source_ref=f"{base_ref}#part-{idx}" if total > 1 else base_ref,
                observed_on=observed_on,
                title_hint=chunk_title,
                original_chars=len(cleaned),
                truncated=was_capped,
                notes=tuple(notes),
            )
        )
    return results

