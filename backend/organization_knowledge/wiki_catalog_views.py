"""Authenticated read-only catalog transport. Query values never confer authority."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import BinaryIO, cast

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from pydantic import TypeAdapter, ValidationError
from rest_framework.exceptions import APIException, ParseError, UnsupportedMediaType
from rest_framework.parsers import BaseParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from users.access_roles import normalize_platform_role, resolve_actor_platform_role
from users.permissions import (
    IsOrganizationMember,
    IsOrganizationMemberViewerWriteExempt,
)

logger = logging.getLogger(__name__)

from . import _wiki_page_trace as page_trace
from . import wiki_catalog_contracts as wire
from ._wiki_catalog_deadline import ChangesDeadlineExceeded
from ._wiki_catalog_identity_refs import IdentityFormat, identity_scope
from ._wiki_catalog_sources import enable_request_memo
from .library_candidates import SearchUnavailable
from .library_search import DEFAULT_LIMIT as LIBRARY_SEARCH_LIMIT
from .library_search import MAX_LIMIT as LIBRARY_SEARCH_MAX
from .library_search import search_library
from .services import (
    KnowledgeAuthorizationError,
    KnowledgeNotFound,
    KnowledgeServiceError,
)
from .views import _organization, _request_context
from .wiki_catalog import CatalogChanged, catalog
from .wiki_catalog_graph import (
    LIBRARY_GRAPH_LIMIT,
    MetadataReadExceeded,
    library_graph,
    library_metadata,
)
from .wiki_catalog_links import read_links
from .wiki_catalog_pages import history, read_page, recent_changes, resolve
from .wiki_graph_preview import (
    DEFAULT_PAGE_NEIGHBOR_LIMIT,
    graph_preview,
    page_neighbors,
)

REVISION: TypeAdapter[wire.RevisionRef] = TypeAdapter(wire.RevisionRef)


class CatalogPayloadTooLarge(APIException):
    status_code = 413
    default_detail = "Catalog request is too large."


def unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


class CatalogJSONParser(BaseParser):
    media_type = "application/json"

    def parse(
        self,
        stream: BinaryIO,
        media_type: str | None = None,
        parser_context: Mapping[str, object] | None = None,
    ) -> object:
        maximum = 1024 * 1024
        request = cast(Request, parser_context["request"]) if parser_context else None
        declared = request.META.get("CONTENT_LENGTH", "") if request else ""
        try:
            if declared.isdecimal() and int(declared) > maximum:
                raise CatalogPayloadTooLarge()
            raw = stream.read(maximum + 1)
            if len(raw) > maximum:
                raise CatalogPayloadTooLarge()
            return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json_object)
        except (ValueError, RecursionError):
            raise ParseError("Invalid catalog request.") from None


def batch_request(request: Request) -> wire.BatchLinkRequest:
    if request.query_params:
        raise KnowledgeServiceError("Batch selectors belong in the body")
    if request.content_type != "application/json":
        raise UnsupportedMediaType(request.content_type)
    return wire.BatchLinkRequest.model_validate(request.data)


def query_values(request, allowed: set[str]) -> dict[str, str]:
    if set(request.query_params) - allowed or any(
        len(request.query_params.getlist(key)) != 1 for key in request.query_params
    ):
        raise KnowledgeServiceError("Invalid catalog query")
    return dict(request.query_params.items())


def integer(value: str | None, default: int, maximum: int = 100) -> int:
    if value is None:
        return default
    if not value.isdecimal() or not 1 <= int(value) <= maximum:
        raise KnowledgeServiceError("Invalid catalog bound")
    return int(value)


def expected(request) -> str | None:
    token = request.headers.get("X-Knowledge-Read-State")
    if token is not None and not 1 <= len(token) <= 512:
        raise KnowledgeServiceError("Invalid read state")
    return token


def updated_since(value: str | None) -> datetime | None:
    """An ISO instant for the graph preview's recency filter; naive values are refused."""

    if value is None:
        return None
    parsed = parse_datetime(value)
    if parsed is None or timezone.is_naive(parsed):
        raise KnowledgeServiceError("Invalid graph filter")
    return parsed


def negotiated(request: Request) -> IdentityFormat:
    value = request.headers.get("X-Knowledge-Identity-Format", "literal.v1")
    if value not in ("literal.v1", "reference.v1"):
        raise KnowledgeServiceError("Invalid catalog identity format")
    return "reference.v1" if value == "reference.v1" else "literal.v1"


class CatalogView(APIView):
    permission_classes = (IsAuthenticated, IsOrganizationMember)
    renderer_classes = (JSONRenderer,)
    operation = "catalog"

    def get(self, request):
        if _organization(request) is None:
            return Response({"detail": "Organization access is required."}, status=403)
        with page_trace.http_observer(request, self.operation):
            try:
                page_trace.begin("context")
                context = enable_request_memo(
                    _request_context(request, operation="catalog-" + self.operation)
                )
                page_trace.attach(context.request_id)
                result = self.read(request, context)
                page_trace.begin("serialize")
                payload = result.model_dump(mode="json")
                if len(JSONRenderer().render(payload)) > 2 * 1024 * 1024:
                    raise RuntimeError("Catalog response exceeded its bounded envelope")
                page_trace.begin("response")
                response = Response(payload, headers={"Cache-Control": "private, no-store"})
                page_trace.responded(
                    response.status_code,
                    (
                        "page"
                        if isinstance(result, wire.ReaderPage)
                        else "pending" if isinstance(result, wire.ReaderPending) else "none"
                    ),
                )
                return response
            except SearchUnavailable as error:
                page_trace.begin("response", interrupted=True)
                response = Response(
                    {
                        "detail": "The library could not be counted; retry the search.",
                        "complete": False,
                    },
                    status=503,
                    headers={"Cache-Control": "private, no-store"},
                )
                page_trace.responded(response.status_code)
                return response
            except MetadataReadExceeded as error:
                page_trace.begin("response", interrupted=True)
                response = Response(
                    {"detail": str(error), "complete": False},
                    status=503,
                    headers={"Cache-Control": "private, no-store"},
                )
                page_trace.responded(response.status_code)
                return response
            except ChangesDeadlineExceeded:
                page_trace.begin("response", interrupted=True)
                response = Response(
                    {"detail": "Recent changes could not finish; retry the request."},
                    status=503,
                )
                page_trace.responded(response.status_code)
                return response
            except KnowledgeNotFound:
                page_trace.begin("response", interrupted=True)
                response = Response({"detail": "Page unavailable."}, status=404)
                page_trace.responded(response.status_code)
                return response
            except CatalogChanged:
                page_trace.begin("response", interrupted=True)
                response = Response({"detail": "Library changed; refresh the read."}, status=409)
                page_trace.responded(response.status_code)
                return response
            except KnowledgeAuthorizationError:
                page_trace.begin("response", interrupted=True)
                response = Response({"detail": "Organization access is required."}, status=403)
                page_trace.responded(response.status_code)
                return response
            except (
                KnowledgeServiceError,
                ValidationError,
                ValueError,
                json.JSONDecodeError,
            ):
                page_trace.begin("response", interrupted=True)
                response = Response({"detail": "Invalid catalog request."}, status=400)
                page_trace.responded(response.status_code)
                return response
            except Exception:
                # Last resort, search only: a normal question never becomes an HTML 500. The
                # detail is a fixed string (never ``str(exc)``: it can carry SQL and tenant
                # identifiers) and the cause is logged with the operation and request id.
                if self.operation != "search":
                    raise
                logger.exception(
                    "library search failed operation=%s request=%s", self.operation, request.path
                )
                page_trace.begin("response", interrupted=True)
                response = Response(
                    {"detail": "The library search could not complete; retry.", "complete": False},
                    status=503,
                    headers={"Cache-Control": "private, no-store"},
                )
                page_trace.responded(response.status_code)
                return response

    def read(self, request, context):
        values = query_values(
            request,
            {"q", "classification", "authority", "filing", "folder", "limit", "cursor"},
        )
        cursor = values.pop("cursor", None)
        values["limit"] = integer(values.get("limit"), 50)
        return catalog(
            context,
            wire.CatalogQuery.model_validate(values),
            cursor=cursor,
            identity_format=negotiated(request),
        )


class CatalogPagesView(CatalogView):
    operation = "pages"

    def read(self, request, context):
        op = request.query_params.get("op")
        if op == "resolve":
            values = query_values(request, {"op", "address_kind", "address", "cursor"})
            return resolve(
                context,
                values.get("address", ""),
                identity_format=negotiated(request),
                address_kind=values.get("address_kind", "page_key"),
                cursor=values.get("cursor"),
            )
        if op == "history":
            values = query_values(
                request, {"op", "page_key", "claim_revision_id", "cursor", "limit"}
            )
            claim_id = (
                uuid.UUID(values["claim_revision_id"]) if "claim_revision_id" in values else None
            )
            return history(
                context,
                values.get("page_key", ""),
                identity_format=negotiated(request),
                claim_revision_id=claim_id,
                cursor=values.get("cursor"),
                limit=integer(values.get("limit"), 50),
                expected_token=expected(request),
            )
        if op == "read":
            page_trace.begin("request_validation")
            values = query_values(request, {"op", "page_key", "revision", "cursor"})
            raw = values.get("revision")
            if raw is not None and len(raw) > 2048:
                raise KnowledgeServiceError("Invalid revision selector")
            revision = REVISION.validate_json(raw) if raw else None
            page_trace.begin("role")
            role = resolve_actor_platform_role(
                actor=request.user, organization=_organization(request)
            )
            role = normalize_platform_role(role) if role else None
            return read_page(
                context,
                values.get("page_key", ""),
                identity_format=negotiated(request),
                revision=revision,
                expected_token=expected(request),
                cursor=values.get("cursor"),
                can_edit=role is not None and role != "viewer",
                can_restore_native=role == "admin",
            )
        raise KnowledgeServiceError("Invalid page operation")


class CatalogChangesView(CatalogView):
    operation = "changes"

    def read(self, request, context):
        values = query_values(request, {"cursor", "limit"})
        return recent_changes(
            context,
            identity_format=negotiated(request),
            cursor=values.get("cursor"),
            limit=integer(values.get("limit"), 50),
            expected_token=expected(request),
        )


class CatalogLinksView(CatalogView):
    # POST carries a read-only query; membership and source authority still apply.
    permission_classes = (IsAuthenticated, IsOrganizationMemberViewerWriteExempt)
    # Session CSRF checks and the view share the same bounded, strict parsed body.
    parser_classes = (CatalogJSONParser,)
    operation = "links"

    def post(self, request):
        return self.get(request)

    def read(self, request, context):
        if request.method == "POST":
            body = batch_request(request)
            return read_links(
                context,
                [source.page_key for source in body.sources],
                identity_format=negotiated(request),
                source_states=body.sources,
                cursor=body.cursor,
                expected_token=expected(request),
                direction=body.direction,
                depth=body.depth,
                limit=body.limit,
            )
        values = query_values(request, {"page_key", "cursor", "limit", "depth", "direction"})
        return read_links(
            context,
            [values.get("page_key", "")],
            identity_format=negotiated(request),
            cursor=values.get("cursor"),
            expected_token=expected(request),
            limit=integer(values.get("limit"), 100),
            depth=integer(values.get("depth"), 1, 2),
            direction=values.get("direction", "outgoing"),
        )


class CatalogSearchView(CatalogView):
    """GET only: the whole library searched by name, partial memory, spelling or meaning.

    One bounded read over every page the caller may read; there is no cursor, because the
    answer is the best matches from the whole library and not a window of it. The reply
    states how the question was read and how many pages were looked through, so an empty
    answer is an honest "nothing" rather than "nothing yet".
    """

    operation = "search"

    def read(self, request, context):
        values = query_values(request, {"q", "limit"})
        query = values.get("q", "").strip()
        if not query:
            raise KnowledgeServiceError("Search needs some words")
        return search_library(
            context,
            query=query,
            limit=integer(values.get("limit"), LIBRARY_SEARCH_LIMIT, LIBRARY_SEARCH_MAX),
            identity_format=negotiated(request),
        )


class CatalogGraphView(CatalogView):
    """GET only: the cursor-paged library graph; no sidebar query or root selector."""

    operation = "graph"

    def read(self, request, context):
        values = query_values(request, {"cursor", "limit", "mode"})
        if values.get("mode") not in (None, "metadata"):
            raise KnowledgeServiceError("Invalid graph mode")
        if values.get("mode") == "metadata":
            if values.keys() != {"mode"}:
                raise KnowledgeServiceError("Metadata read has no continuation")
            return library_metadata(context, identity_format=negotiated(request))
        return library_graph(
            context,
            identity_format=negotiated(request),
            cursor=values.get("cursor"),
            limit=integer(values.get("limit"), LIBRARY_GRAPH_LIMIT),
            expected_token=expected(request),
        )


class CatalogGraphPreviewView(CatalogView):
    """One bounded aggregate graph read: labels and adjacency, never a page body.

    The annex's W1 endpoint. It answers from the accepted projections and their typed
    relationships in a fixed number of statements, so the canvas paints on the first
    response instead of walking the whole library, and it reports the caps it hit so the
    surface never draws a bounded payload as the whole graph.
    """

    operation = "graph-preview"

    def read(self, request, context):
        values = query_values(
            request, {"node_type", "edge_type", "is_active", "updated_since", "fold"}
        )
        active = values.get("is_active", "true")
        if active not in ("true", "false"):
            raise KnowledgeServiceError("Invalid graph filter")
        # ``fold`` is opt-in and additive: absent is the payload this route has always
        # answered, so a caller that does not know the parameter -- an older client, or
        # this one before the slice that introduced it -- reads exactly what it read
        # before. An unknown value is refused here rather than forwarded: a service that
        # silently read "fold=bulkk" as "none" would answer a star and call it a graph.
        return graph_preview(
            context,
            node_type=values.get("node_type", ""),
            edge_type=values.get("edge_type", ""),
            is_active=active == "true",
            updated_since=updated_since(values.get("updated_since")),
            fold=values.get("fold", "none"),
        )


class CatalogPageNeighborsView(CatalogView):
    """Which pages one page connects to: identity, label and relationship kind.

    The page-scoped companion of the graph preview. The preview answers nodes newest
    first, so on a large library a page's own edges can fall outside its window and the
    page is left stating a count with nothing behind it. This read starts from the page
    and spends a constant number of statements on its incident edges, whatever the
    library holds.
    """

    operation = "graph-neighbors"

    def read(self, request, context):
        values = query_values(request, {"page_key", "limit", "depth"})
        page_key = values.get("page_key", "")
        if not page_key or len(page_key) > 700:
            raise KnowledgeServiceError("Invalid page key")
        with identity_scope(context, negotiated(request), selectors=[page_key]):
            return page_neighbors(
                context,
                page_key,
                limit=integer(values.get("limit"), DEFAULT_PAGE_NEIGHBOR_LIMIT),
                depth=integer(values.get("depth"), 1, 2),
            )
