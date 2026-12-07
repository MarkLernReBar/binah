"""The middleware's trace binding, and the celery header contract.

The trace arm is the request half of ``core.otel``: a caller that sends
``traceparent`` is opting into correlation, and the id it sent must be the id the
rest of the request sees.
"""

from __future__ import annotations

import uuid

from django.test import RequestFactory, SimpleTestCase

from core.otel import current_trace_id
from tenancy.celery_guards import inject_org_context_headers
from tenancy.context import ORGANIZATION_ID_TASK_HEADER
from tenancy.middleware import TenantContextMiddleware

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN = "00f067aa0ba902b7"


class MiddlewareTraceTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _observed(self, extra_meta=None):
        seen = {}

        def get_response(request):
            seen["trace_id"] = current_trace_id()
            from django.http import HttpResponse

            return HttpResponse("ok")

        request = self.factory.get("/api/session/", **(extra_meta or {}))
        TenantContextMiddleware(get_response)(request)
        return seen["trace_id"]

    def test_a_caller_traceparent_is_the_current_trace_id_for_the_request(self):
        self.assertEqual(
            self._observed({"HTTP_TRACEPARENT": f"00-{TRACE}-{SPAN}-01"}), TRACE
        )

    def test_no_header_leaves_the_request_untraced(self):
        self.assertEqual(self._observed(), "")

    def test_an_unusable_header_leaves_the_request_untraced(self):
        self.assertEqual(self._observed({"HTTP_TRACEPARENT": "garbage"}), "")

    def test_the_bind_does_not_outlive_the_request(self):
        self.assertEqual(
            self._observed({"HTTP_TRACEPARENT": f"00-{TRACE}-{SPAN}-01"}), TRACE
        )
        self.assertEqual(current_trace_id(), "")


class InjectOrgContextHeadersTests(SimpleTestCase):
    def test_the_organization_is_stamped_on_the_headers(self):
        organization_id = str(uuid.uuid4())
        headers = inject_org_context_headers(None, organization_id)
        self.assertEqual(headers[ORGANIZATION_ID_TASK_HEADER], organization_id)

    def test_existing_headers_are_preserved(self):
        headers = inject_org_context_headers({"x-other": "kept"}, str(uuid.uuid4()))
        self.assertEqual(headers["x-other"], "kept")

    def test_the_caller_dict_is_not_mutated(self):
        original = {"x-other": "kept"}
        inject_org_context_headers(original, str(uuid.uuid4()))
        self.assertEqual(original, {"x-other": "kept"})

    def test_an_id_the_envelope_would_reject_is_refused_at_publish_time(self):
        # Publishing a non-UUID header produces a delivery the outbox envelope
        # refuses on arrival; raising here names the publisher instead.
        for value in ("", None, "not-a-uuid", "1234"):
            with self.assertRaises(ValueError):
                inject_org_context_headers(None, value)
