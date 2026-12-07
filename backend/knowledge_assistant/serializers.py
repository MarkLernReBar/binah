"""Typed request bodies for the assistant Knowledge API.

Every field the API accepts is declared here with its bound, so a view never
parses a dict by hand and a limit is refused at the boundary rather than deep in a
read. Response payloads are plain dicts built by their owning module
(``AssistantCitation.as_payload``, ``GroundedAnswer.as_payload``,
``SubmittedProposal.as_payload``, ``receipt_payload``): they are outputs of a
typed value, not a second declaration of one.
"""

from __future__ import annotations

from rest_framework import serializers

from .budget import MAX_PROPOSALS_PER_CONVERSATION, MAX_SEARCH_CALLS_PER_CONVERSATION
from .finder import DEFAULT_ENTRY_LIMIT, MAX_ENTRY_LIMIT
from .proposals import (
    MAX_BODY_CHARS,
    MAX_SOURCE_NOTE_CHARS,
    MAX_STATEMENT_CHARS,
    MAX_TITLE_CHARS,
    MIN_STATEMENT_CHARS,
    MIN_TITLE_CHARS,
)
from .retrieval import DEFAULT_CITATION_LIMIT, MAX_CITATION_LIMIT
from .scope import MAX_QUESTION_CHARS

CONVERSATION_ID_MAX_CHARS = 128
REQUEST_ID_MAX_CHARS = 255
MAX_FOLLOWUP_ANSWER_CHARS = 20_000


class ConversationSerializer(serializers.Serializer):
    """The fields every assistant call needs to be attributable and bounded."""

    conversation_id = serializers.CharField(
        max_length=CONVERSATION_ID_MAX_CHARS,
        help_text="The calling surface's conversation id. Scopes the search allowance.",
    )
    request_id = serializers.CharField(
        max_length=REQUEST_ID_MAX_CHARS,
        required=False,
        allow_blank=True,
        help_text=(
            "Optional idempotency key, unique per organization. A repeat returns the "
            "stored receipt instead of reading twice."
        ),
    )


class QuerySerializer(ConversationSerializer):
    question = serializers.CharField(
        max_length=MAX_QUESTION_CHARS,
        help_text="What to find, in the words a Brain page would use.",
    )
    limit = serializers.IntegerField(
        min_value=1,
        max_value=MAX_CITATION_LIMIT,
        required=False,
        default=DEFAULT_CITATION_LIMIT,
        help_text="How many accepted pages to cite.",
    )


class FinderSerializer(ConversationSerializer):
    """One governed finder call: a question, and how many entry points to return.

    There is no profile, grant, organization or lens field, deliberately. Those
    decide what may be searched, so they are resolved from the request's tenant
    and the reader's own Context Profile, never supplied by a caller.
    """

    question = serializers.CharField(
        max_length=MAX_QUESTION_CHARS,
        help_text="What to find, in the words a Brain page would use.",
    )
    limit = serializers.IntegerField(
        min_value=1,
        max_value=MAX_ENTRY_LIMIT,
        required=False,
        default=DEFAULT_ENTRY_LIMIT,
        help_text="How many entry points to return, best first.",
    )


class FollowUpSerializer(ConversationSerializer):
    page_id = serializers.UUIDField(
        required=False,
        help_text="The accepted page to read again by id. Normally taken from a citation.",
    )
    previous_answer = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=MAX_FOLLOWUP_ANSWER_CHARS,
        help_text=(
            "The previous answer's text. Its citations are read BY ID, so a new search "
            "that finds nothing can never overrule a page the answer already cited."
        ),
    )
    message = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=MAX_QUESTION_CHARS,
        help_text=(
            "Optional operator message. A dispute or a 'how did you get this?' is answered "
            "deterministically from the cited page; anything else is left to the caller."
        ),
    )

    def validate(self, attrs: dict) -> dict:
        if not attrs.get("page_id") and not str(attrs.get("previous_answer") or "").strip():
            raise serializers.ValidationError(
                "Provide page_id, or previous_answer whose citations name the pages to read."
            )
        return attrs


class ProposalSerializer(ConversationSerializer):
    title = serializers.CharField(
        min_length=MIN_TITLE_CHARS,
        max_length=MAX_TITLE_CHARS,
        help_text="Short, clear title for the proposed Company Brain page.",
    )
    statement = serializers.CharField(
        min_length=MIN_STATEMENT_CHARS,
        max_length=MAX_STATEMENT_CHARS,
        help_text="The core factual claim or rule to propose for review.",
    )
    body = serializers.CharField(
        max_length=MAX_BODY_CHARS,
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional fuller markdown detail, context, or [[Page]] links.",
    )
    page_type = serializers.CharField(
        max_length=80,
        required=False,
        allow_blank=True,
        default="",
        help_text="Typed Company Brain page kind. Left blank, the suggestion engine picks one.",
    )
    source_note = serializers.CharField(
        max_length=MAX_SOURCE_NOTE_CHARS,
        required=False,
        allow_blank=True,
        default="",
        help_text="Where this fact came from.",
    )


class ReceiptListSerializer(serializers.Serializer):
    conversation_id = serializers.CharField(
        max_length=CONVERSATION_ID_MAX_CHARS, required=False, allow_blank=True, default=""
    )
    kind = serializers.ChoiceField(
        choices=["answer", "finder", "followup", "proposal"],
        required=False,
        allow_blank=True,
        default="",
    )
    limit = serializers.IntegerField(min_value=1, max_value=50, required=False, default=20)
    before = serializers.CharField(
        max_length=64,
        required=False,
        allow_blank=True,
        default="",
        help_text="Receipt id to page after (newest first).",
    )


__all__ = [
    "CONVERSATION_ID_MAX_CHARS",
    "MAX_FOLLOWUP_ANSWER_CHARS",
    "MAX_PROPOSALS_PER_CONVERSATION",
    "MAX_SEARCH_CALLS_PER_CONVERSATION",
    "ConversationSerializer",
    "FinderSerializer",
    "FollowUpSerializer",
    "ProposalSerializer",
    "QuerySerializer",
    "ReceiptListSerializer",
]
