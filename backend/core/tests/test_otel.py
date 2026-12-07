"""The trace-id accessors, and the header contract that makes them useful.

``organization_knowledge``'s page-read observer attaches ONLY when the caller's
``traceparent`` trace id equals ``current_trace_id()``. These arms prove the two
sides of that equality, plus the cases where nothing should be bound at all.
"""

from __future__ import annotations

from django.test import SimpleTestCase

from core.otel import (
    bind_trace_id,
    current_trace_id,
    current_traceparent,
    parse_traceparent,
)

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE}-{SPAN}-01"


class ParseTraceparentTests(SimpleTestCase):
    def test_a_well_formed_header_parses(self):
        self.assertEqual(parse_traceparent(TRACEPARENT), (TRACE, SPAN))

    def test_uppercase_hex_is_accepted_and_lowercased(self):
        self.assertEqual(parse_traceparent(TRACEPARENT.upper()), (TRACE, SPAN))

    def test_surrounding_whitespace_is_ignored(self):
        self.assertEqual(parse_traceparent(f"  {TRACEPARENT}  "), (TRACE, SPAN))

    def test_unusable_headers_bind_nothing(self):
        for header in (
            None,
            "",
            "garbage",
            # unsupported version
            f"01-{TRACE}-{SPAN}-01",
            # truncated
            f"00-{TRACE}-{SPAN}",
            # non-hex
            f"00-{'z' * 32}-{SPAN}-01",
            # the W3C "no trace" sentinels
            f"00-{'0' * 32}-{SPAN}-01",
            f"00-{TRACE}-{'0' * 16}-01",
        ):
            self.assertIsNone(parse_traceparent(header), header)


class TraceIdTests(SimpleTestCase):
    def test_nothing_bound_answers_an_empty_string_not_none(self):
        # A log filter populates a ``trace`` token from this on every line.
        self.assertEqual(current_trace_id(), "")
        self.assertIsNone(current_traceparent())

    def test_a_bound_trace_id_is_the_current_one(self):
        with bind_trace_id(TRACE, span_id=SPAN):
            self.assertEqual(current_trace_id(), TRACE)
        self.assertEqual(current_trace_id(), "")

    def test_a_bound_trace_id_round_trips_as_a_traceparent(self):
        with bind_trace_id(TRACE, span_id=SPAN):
            self.assertEqual(current_traceparent(), f"00-{TRACE}-{SPAN}-01")

    def test_a_malformed_trace_id_binds_nothing_and_does_not_raise(self):
        with bind_trace_id("not-a-trace-id", span_id=SPAN) as bound:
            self.assertIsNone(bound)
            self.assertEqual(current_trace_id(), "")

    def test_the_all_zero_trace_id_binds_nothing(self):
        with bind_trace_id("0" * 32, span_id=SPAN):
            self.assertEqual(current_trace_id(), "")

    def test_a_trace_id_without_a_span_id_has_no_traceparent(self):
        with bind_trace_id(TRACE):
            self.assertEqual(current_trace_id(), TRACE)
            self.assertIsNone(current_traceparent())

    def test_a_nested_bind_restores_the_enclosing_trace_id(self):
        with bind_trace_id(TRACE, span_id=SPAN):
            with bind_trace_id("a" * 32, span_id=SPAN):
                self.assertEqual(current_trace_id(), "a" * 32)
            self.assertEqual(current_trace_id(), TRACE)
        self.assertEqual(current_trace_id(), "")
