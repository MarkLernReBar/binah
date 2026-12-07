"""Pure reads of messy input: no database, no network, no model.

Covers the ingestion cleaner (paste, file, transcript, page), Aria's deterministic reading
(category, personal versus shared, statement) and the model seam (valid, invalid, raising).
"""

from __future__ import annotations

import io
import zipfile
from datetime import date

import pytest

from organization_knowledge import brain_ingest as ingest
from organization_knowledge import brain_suggest as suggest
from organization_knowledge.services import KnowledgeServiceError

DAY = date(2026, 11, 2)


@pytest.fixture(autouse=True)
def enable_db_access_for_all_tests():
    """These cases are pure; override the backend-wide database autouse fixture."""

    yield


# --- ingestion ---------------------------------------------------------------


def test_paste_is_cleaned_and_labelled_with_its_day():
    source = ingest.ingest_paste("  We reply   within 15 minutes.\r\n\r\n\r\n\r\nAlways.  ", observed_on=DAY)
    assert source.text == "We reply within 15 minutes.\n\nAlways."
    assert source.source_ref == "paste:2026-11-02"
    assert not source.truncated and source.notes == ()


@pytest.mark.parametrize("raw", ["", "   \n\t ", None])
def test_empty_paste_is_a_calm_refusal(raw):
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_paste(raw, observed_on=DAY)
    assert caught.value.code == "empty"
    assert "nothing" in str(caught.value).lower()


def test_one_word_is_too_short_and_says_what_to_do():
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_paste("hi", observed_on=DAY)
    assert caught.value.code == "too_short"
    assert "full sentence" in str(caught.value)


def test_huge_paste_is_trimmed_with_a_plain_note_not_silently():
    sentence = "Every rep logs the call outcome the same day. "
    source = ingest.ingest_paste(sentence * 2000, observed_on=DAY)
    assert source.truncated and len(source.text) <= ingest.MAX_SOURCE_CHARS
    assert source.original_chars == len((sentence * 2000).strip())
    assert "Kept the first" in source.notes[0]


def test_absurdly_large_paste_is_refused_before_it_is_read():
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_paste("x " * (ingest.MAX_PASTE_CHARS), observed_on=DAY)
    assert caught.value.code == "too_large"


def test_transcript_loses_timestamps_and_keeps_speakers():
    raw = "[00:00:03] Maria: What does onboarding cost?\n[00:00:09] Sam: Nothing. We include it in every plan.\nIt takes a week."
    source = ingest.ingest_transcript(raw, observed_on=DAY, call_title="Acme kickoff")
    assert source.text == (
        "Maria: What does onboarding cost?\nSam: Nothing. We include it in every plan. It takes a week."
    )
    assert source.source_ref == "call:2026-11-02:Acme-kickoff"
    assert "2 speakers" in source.notes[0]


def test_webvtt_captions_become_a_transcript():
    vtt = b"WEBVTT\n\n1\n00:00:01.000 --> 00:00:04.000\nSam: We never discount in the first year.\n\n2\n00:00:05.000 --> 00:00:08.000\nSam: Annual prepay only.\n"
    source = ingest.ingest_file("call.vtt", vtt, observed_on=DAY)
    assert source.kind == "transcript"
    assert source.text == "Sam: We never discount in the first year. Annual prepay only."
    assert source.source_ref.startswith("call:2026-11-02:call")


def test_text_markdown_and_html_files_are_read():
    md = ingest.ingest_file("Voice guide.md", b"# Voice\n\nWe never use exclamation marks.", observed_on=DAY)
    assert md.source_ref == "file:Voice-guide.md" and "exclamation" in md.text
    page = b"<html><head><title>Pricing</title><style>x{}</style></head><body><h1>Plans</h1><p>Starter is $99 a month.</p><script>bad()</script></body></html>"
    html = ingest.ingest_file("pricing.html", page, observed_on=DAY)
    assert html.title_hint == "Pricing" and "Starter is $99 a month." in html.text and "bad()" not in html.text


def test_docx_text_is_extracted():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "word/document.xml",
            "<w:document><w:body><w:p><w:r><w:t>We sell to property managers.</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>Minimum 50 units.</w:t></w:r></w:p></w:body></w:document>",
        )
    source = ingest.ingest_file("icp.docx", buffer.getvalue(), observed_on=DAY)
    assert source.text == "We sell to property managers.\nMinimum 50 units."


def test_pdf_with_text_is_read():
    pypdf = pytest.importorskip("pypdf")
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    out = io.BytesIO()
    writer.write(out)
    # A blank PDF has no text: the refusal must say so and offer paste.
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_file("scan.pdf", out.getvalue(), observed_on=DAY)
    assert caught.value.code == "unreadable" and "Paste the text" in str(caught.value)


def _text_pdf(sentences: list[str]) -> bytes:
    """A small multi-page PDF whose pages carry real, extractable sentences."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    for sentence in sentences:
        page = writer.add_blank_page(300, 200)
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 20 100 Td ({sentence}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
        font = DictionaryObject()
        font[NameObject("/Type")] = NameObject("/Font")
        font[NameObject("/Subtype")] = NameObject("/Type1")
        font[NameObject("/BaseFont")] = NameObject("/Helvetica")
        fonts = DictionaryObject()
        fonts[NameObject("/F1")] = writer._add_object(font)
        resources = DictionaryObject()
        resources[NameObject("/Font")] = fonts
        page[NameObject("/Resources")] = resources
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.acceptance
def test_mostly_blank_multipage_pdf_is_refused_as_a_degenerate_scan():
    pypdf = pytest.importorskip("pypdf")
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(200, 200)
    out = io.BytesIO()
    writer.write(out)
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_file("scan.pdf", out.getvalue(), observed_on=DAY)
    assert caught.value.code == "degenerate_parse"
    assert "scanned" in str(caught.value) and "paste the text" in str(caught.value).lower()


@pytest.mark.acceptance
def test_multipage_text_pdf_succeeds_and_records_parse_quality():
    pypdf = pytest.importorskip("pypdf")
    raw = _text_pdf(
        [
            "We sell to property managers across the United States.",
            "Minimum engagement is 50 units per property.",
            "We reply to inbound demo requests within 15 minutes.",
            "Annual prepay includes onboarding at no extra cost.",
        ]
    )
    source = ingest.ingest_file("playbook.pdf", raw, observed_on=DAY)
    assert "property managers" in source.text and "50 units" in source.text
    assert source.parse_quality["pages_read"] == 4
    assert source.parse_quality["empty_pages"] == 0
    assert 0 < source.parse_quality["chars_per_byte_ratio"] < 1
    assert "Read 4 PDF pages; 0 blank pages." in source.notes
    assert source.as_dict()["parse_quality"] == dict(source.parse_quality)


@pytest.mark.acceptance
def test_docx_source_records_a_concise_parse_note():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "word/document.xml",
            "<w:document><w:body><w:p><w:r><w:t>We sell to property managers.</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>Minimum 50 units.</w:t></w:r></w:p></w:body></w:document>",
        )
    source = ingest.ingest_file("icp.docx", buffer.getvalue(), observed_on=DAY)
    assert source.text == "We sell to property managers.\nMinimum 50 units."
    assert source.notes == ("Read as a Word document.",)
    assert source.parse_quality == {}


@pytest.mark.acceptance
def test_garbled_low_text_ratio_multipage_pdf_is_refused():
    pypdf = pytest.importorskip("pypdf")
    raw = _text_pdf(["Annual prepay only."] * 4)
    # Pad the file past the 20 KB threshold without adding readable text: every page
    # has real text, so the characters-per-page trigger must fire on its own.
    raw = raw + b"0" * 20_000
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_file("garbled.pdf", raw, observed_on=DAY)
    assert caught.value.code == "degenerate_parse"
    assert "0 blank pages" in str(caught.value)


@pytest.mark.parametrize(
    "name,raw,code",
    [
        ("empty.txt", b"", "empty"),
        ("movie.mp4", b"\x00\x00\x00\x18ftypmp42", "unsupported_type"),
        ("blob.bin", b"\x00\x01\x02\x03", "unsupported_type"),
    ],
)
def test_unreadable_files_get_a_specific_calm_refusal(name, raw, code):
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_file(name, raw, observed_on=DAY)
    assert caught.value.code == code


def test_file_over_the_limit_is_refused_with_its_size():
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_file("big.txt", b"a" * (ingest.MAX_UPLOAD_BYTES + 1), observed_on=DAY)
    assert caught.value.code == "too_large" and "MB" in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://localhost/admin",
        "https://127.0.0.1/",
        "https://[::1]/",
        "https://user:pass@example.com/",
        "ftp://example.com/file",
        "https://intranet.internal/wiki",
        "https://printer.local/",
        "https://nodot/",
    ],
)
def test_page_addresses_that_are_not_public_are_refused(url):
    with pytest.raises(ingest.IngestError) as caught:
        ingest.validate_page_url(url)
    assert caught.value.code == "bad_url"


def test_page_is_read_only_through_the_supplied_fetcher_and_bare_domains_get_https():
    seen = []

    def fetch(url):
        seen.append(url)
        return "# Pricing\n\nStarter is $99 per month. Pro is $249 per month."

    source = ingest.ingest_page("example.com/pricing", observed_on=DAY, fetch=fetch)
    assert seen == ["https://example.com/pricing"]
    assert source.source_ref == "page:https://example.com/pricing"
    assert source.title_hint == "Pricing" and "$249" in source.text


def test_empty_page_says_it_may_need_a_login():
    with pytest.raises(ingest.IngestError) as caught:
        ingest.ingest_page("https://example.com/", observed_on=DAY, fetch=lambda url: "   ")
    assert caught.value.code == "page_empty" and "Paste the text" in str(caught.value)


# --- reading it: category, scope, statement -----------------------------------


@pytest.mark.parametrize(
    "text,category",
    [
        ("Our tagline never uses exclamation marks, and the tone is plain and warm.", "messaging-and-voice"),
        ("When buyers say we are too expensive, compare total cost; the main competitor is Acme.", "objections-and-competitors"),
        ("Qualification playbook: step 1 confirm the buyer, then hand off within 15 minutes.", "playbooks"),
        ("The Starter plan includes 3 seats and pricing is $99 per month.", "products"),
        ("Our ICP is property managers with 50 or more units; small landlords are a poor fit.", "customers-and-icp"),
        ("For this client the account manager is Dana and the kickoff is Nov 3.", "client-or-workspace"),
        ("Zorp.", "company"),
    ],
)
def test_category_is_chosen_from_several_phrasings(text, category):
    assert suggest.classify_category(text)[0] == category


@pytest.mark.parametrize(
    "text",
    [
        "I prefer short subject lines.",
        "My preference: no emojis in my drafts.",
        "Personally I like bullet lists and I always sign off with Best.",
        "Remind me to follow up on Fridays.",
        "I'd rather see replies grouped by company.",
    ],
)
def test_personal_preferences_are_classified_personal(text):
    scope, _reason, ambiguous = suggest.classify_scope(text)
    assert (scope, ambiguous) == ("personal", False)
    with pytest.raises(KnowledgeServiceError) as caught:
        suggest.ensure_shareable(text)
    assert "own preference" in str(caught.value)


@pytest.mark.parametrize(
    "text",
    [
        "We never use exclamation marks in subject lines.",
        "Our company replies to demo requests within 15 minutes.",
        "Pricing starts at $99 per month.",
    ],
)
def test_company_statements_are_shared(text):
    assert suggest.classify_scope(text)[0] == "shared"
    suggest.ensure_shareable(text)


@pytest.mark.parametrize("text", ["I prefer that we always quote annual prepay.", "I prefer that binah quotes annual prepay."])
def test_a_preference_stated_as_a_company_rule_is_ambiguous_not_personal(text):
    scope, _reason, ambiguous = suggest.classify_scope(text)
    assert (scope, ambiguous) == ("shared", True)
    suggest.ensure_shareable(text)


def test_key_statement_skips_filler_and_questions():
    text = "Thanks everyone for joining. So, um, how are you? We will not discount below 10 percent without VP approval. Anyway."
    assert suggest.key_statement(text) == "We will not discount below 10 percent without VP approval."


def test_a_lead_in_is_dropped_and_the_sentence_decides_the_category_of_a_mixed_block():
    block = (
        "Thanks all for the sync. A few reminders from the sales ops review: every inbound demo "
        "request gets a reply within 15 minutes during business hours, no exceptions. If the buyer "
        "has fewer than 50 units we route them to the self-serve plan. Also lunch is at noon."
    )
    result = suggest.suggest(text=block)
    assert result.statement == (
        "Every inbound demo request gets a reply within 15 minutes during business hours, no exceptions."
    )
    assert result.category == "playbooks"
    assert result.title.startswith("Every inbound demo request gets a reply")


def test_fallback_suggestion_is_labelled_keywords_not_aria():
    result = suggest.suggest(
        text="Starter pricing is $99 per month and includes 3 seats.",
        unavailable_reason="Aria's model is not switched on for this workspace.",
    )
    assert result.engine == "keywords" and result.category == "products"
    assert result.folder == "products" and "not switched on" in result.fallback_reason


def test_model_answer_is_used_when_valid_and_checked_when_not():
    text = "Starter pricing is $99 per month and includes 3 seats."

    def good(system, user):
        return '```json\n{"category":"products","folder":"Pricing Plans","title":"Starter plan price","statement":"Starter pricing is $99 per month","scope":"shared","replaces":[],"reason":"It is a price."}\n```'

    result = suggest.suggest(text=text, completion=good)
    assert (result.engine, result.category, result.folder) == ("aria", "products", "pricing-plans")
    assert result.title == "Starter plan price" and result.reason == "It is a price."

    def wrong(system, user):
        return '{"category":"not-a-category","folder":"!!!","statement":"The moon is made of cheese and costs $1","scope":"shared"}'

    guarded = suggest.suggest(text=text, completion=wrong)
    assert guarded.engine == "aria" and guarded.category == "products" and guarded.folder == "products"
    assert "cheese" not in guarded.statement

    def personal(system, user):
        return '{"category":"company","statement":"Starter pricing is $99 per month","scope":"personal"}'

    assert suggest.suggest(text=text, completion=personal).scope == "personal"


def test_model_failure_degrades_to_keywords_and_says_so():
    def boom(system, user):
        raise TimeoutError("slow")

    result = suggest.suggest(text="Our playbook says hand off within 15 minutes.", completion=boom)
    assert result.engine == "keywords" and "could not read it just now" in result.fallback_reason

    def junk(system, user):
        return "I cannot help with that."

    assert suggest.suggest(text="Our playbook says hand off within 15 minutes.", completion=junk).engine == "keywords"


def test_model_may_only_replace_a_candidate_it_was_shown():
    related = [
        suggest.RelatedFact("c-1", "p", "Price", "Starter is $79 per month.", "", "doc", "may_contradict"),
    ]

    def chooses(system, user):
        assert "id=c-1" in user
        return '{"category":"products","statement":"Starter pricing is $99 per month","scope":"shared","replaces":["c-1","c-999"]}'

    result = suggest.suggest(text="Starter pricing is $99 per month.", related=related, completion=chooses)
    assert result.replaces == ["c-1"]


# --- related facts -------------------------------------------------------------

ROWS = [
    {"claim_id": "a", "page_slug": "p1", "page_title": "Uptime", "text": "We promise 99.9% uptime.", "observed_at": "2026-10-01", "source_ref": "doc:1", "status": "accepted"},
    {"claim_id": "b", "page_slug": "p2", "page_title": "Reply time", "text": "We reply to demo requests within 15 minutes.", "observed_at": "2026-10-02", "source_ref": "doc:2", "status": "accepted"},
    {"claim_id": "c", "page_slug": "p3", "page_title": "Offices", "text": "The Boston office is closed on holidays.", "observed_at": "2026-10-03", "source_ref": "doc:3", "status": "proposed"},
]


def test_same_fact_in_other_words_is_a_duplicate_not_a_new_fact():
    found = suggest.relate("We promise 99.9% uptime", ROWS)
    assert found[0].relation == "duplicate" and found[0].claim_id == "a"


def test_a_changed_number_on_the_same_topic_may_contradict():
    found = suggest.relate("We reply to demo requests within 5 minutes.", ROWS)
    assert found[0].relation == "may_contradict" and found[0].claim_id == "b"


def test_a_negation_on_the_same_topic_may_contradict():
    found = suggest.relate("We do not promise 99.9% uptime.", ROWS)
    assert found[0].relation == "may_contradict"


def test_an_unrelated_fact_finds_nothing():
    assert suggest.relate("Our CEO enjoys sailing and also baking sourdough.", ROWS) == []


def _make_xlsx(sheets: list[tuple[str, list[list[tuple[str, str]]]]]) -> bytes:
    """Build a minimal valid OpenXML .xlsx archive in memory for testing."""
    buf = io.BytesIO()
    shared: list[str] = []
    with zipfile.ZipFile(buf, "w") as zf:
        wb_sheets = []
        rels = []
        for idx, (sheet_name, rows) in enumerate(sheets, start=1):
            wb_sheets.append(
                f'<sheet name="{sheet_name}" sheetId="{idx}" r:id="rId{idx}"/>'
            )
            rels.append(
                f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xml = []
            for r_idx, row in enumerate(rows, start=1):
                cell_xml = []
                for c_idx, (kind, val) in enumerate(row):
                    col_letter = chr(ord("A") + c_idx)
                    ref = f"{col_letter}{r_idx}"
                    if kind == "s":
                        if val not in shared:
                            shared.append(val)
                        s_idx = shared.index(val)
                        cell_xml.append(f'<c r="{ref}" t="s"><v>{s_idx}</v></c>')
                    elif kind == "inline":
                        cell_xml.append(
                            f'<c r="{ref}" t="inlineStr"><is><t>{val}</t></is></c>'
                        )
                    elif kind == "b":
                        cell_xml.append(f'<c r="{ref}" t="b"><v>{val}</v></c>')
                    else:
                        cell_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
                row_xml.append(f'<row r="{r_idx}">{"".join(cell_xml)}</row>')
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>',
            )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rels)}</Relationships>',
        )
        if shared:
            si_xml = "".join(f"<si><t>{s}</t></si>" for s in shared)
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"{si_xml}</sst>",
            )
    return buf.getvalue()


@pytest.mark.acceptance
def test_excel_xlsx_workbook_extracts_sheets_rows_and_parse_quality():
    raw = _make_xlsx(
        [
            (
                "ICP Rules",
                [
                    [("s", "Segment"), ("s", "Min Doors"), ("s", "Target")],
                    [("s", "SMB SFR"), ("n", "50"), ("b", "1")],
                    [("inline", "HOA / Condo"), ("n", "0"), ("b", "0")],
                ],
            ),
            ("Empty Sheet", []),
            (
                "Territory Map",
                [
                    [("s", "State"), ("s", "AE Owner")],
                    [("s", "Texas"), ("s", "Brandon")],
                ],
            ),
        ]
    )
    source = ingest.ingest_file("narpm_event_context.xlsx", raw, observed_on=DAY)
    assert source.kind == "file"
    assert "## ICP Rules" in source.text
    assert "SMB SFR | 50 | TRUE" in source.text
    assert "HOA / Condo | 0 | FALSE" in source.text
    assert "## Territory Map" in source.text
    assert "Texas | Brandon" in source.text
    assert "Empty Sheet" not in source.text
    assert source.parse_quality["sheets_read"] == 3
    assert source.parse_quality["non_empty_sheets"] == 2
    assert source.parse_quality["rows_read"] == 5
    assert any("Excel workbook (2 sheets, 5 rows)" in n for n in source.notes)


@pytest.mark.acceptance
def test_empty_or_corrupt_excel_xlsx_is_refused_plainly():
    empty_raw = _make_xlsx([("Blank", [])])
    with pytest.raises(ingest.IngestError) as empty_exc:
        ingest.ingest_file("blank.xlsx", empty_raw, observed_on=DAY)
    assert empty_exc.value.code == "empty"

    with pytest.raises(ingest.IngestError) as bad_exc:
        ingest.ingest_file("corrupt.xlsx", b"not-a-zip-archive", observed_on=DAY)
    assert bad_exc.value.code == "unreadable"

    entity_buf = io.BytesIO()
    with zipfile.ZipFile(entity_buf, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><workbook/>',
        )
    with pytest.raises(ingest.IngestError) as ent_exc:
        ingest.ingest_file("bomb.xlsx", entity_buf.getvalue(), observed_on=DAY)
    assert ent_exc.value.code == "unreadable"

