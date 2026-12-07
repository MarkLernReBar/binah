"""Typed request bodies for the knowledge-input routes.

Every field a client can set is declared here, so the wire contract has one
definition. DRF's ``Serializer`` IGNORES an undeclared field in silence, which is
exactly how a submitter comes to believe it changed something -- so
:class:`StrictSerializer` turns an undeclared field into a refusal naming it.
``organization_id`` is therefore not a field on any serializer: an organization is
a property of the authenticated session, and a body that carries one is refused
with the field named rather than quietly ignored.

The declarations themselves are validated a second time in
:mod:`knowledge_inputs.bindings` against the registries. These serializers check
SHAPE (strings, lists, lengths); the binding layer checks MEANING (is this provider
registered, does this claim type have a publisher, is this predicate in the
ontology). Neither repeats the other.
"""

from __future__ import annotations

from rest_framework import serializers

KEY_MAX = 120
VERSION_MAX = 8
SOURCE_REF_MAX = 512
IDEMPOTENCY_MAX = 255
REASON_MAX = 512


class StrictSerializer(serializers.Serializer):
    """Refuse a request that carries a field this boundary does not read.

    A silently ignored field is worse than a refused one on every route here: a
    client that sends ``organization_id`` and receives 200 believes the server
    honoured it, and a client that sends ``relationship_types`` to a route that
    never reads them believes it narrowed the read.
    """

    def to_internal_value(self, data):
        if hasattr(data, "keys"):
            unknown = sorted(set(data.keys()) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    {field: "unknown field" for field in unknown}
                )
        return super().to_internal_value(data)


class CommaSeparatedListField(serializers.ListField):
    """A list on a query string, where a repeated parameter is easy to lose.

    DRF reads ``data.get(name)`` from a ``QueryDict``, so ``?object_types=a&object_types=b``
    arrives as ``b`` alone -- a silent narrowing a client would never see. A
    comma-separated value is therefore accepted as well, and it is what the routes
    document. Body requests keep the plain list shape.
    """

    def to_internal_value(self, data):
        if isinstance(data, str):
            data = [value for value in data.split(",") if value.strip()]
        return super().to_internal_value(data)


class InputBindingDeclarationSerializer(StrictSerializer):
    """Declare what a client surface may submit."""

    key = serializers.RegexField(
        r"^[a-z][a-z0-9_]{2,119}$",
        max_length=KEY_MAX,
        help_text="Stable snake_case key of this binding within the organization.",
    )
    version = serializers.RegexField(r"^v[1-9][0-9]*$", max_length=VERSION_MAX)
    surface_key = serializers.RegexField(
        r"^[a-z][a-z0-9_]{2,119}$",
        max_length=KEY_MAX,
        help_text="Stable key of the client surface this binding is for.",
    )
    provider_keys = serializers.ListField(
        child=serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX),
        allow_empty=False,
        max_length=32,
    )
    object_types = serializers.ListField(
        child=serializers.CharField(max_length=KEY_MAX),
        allow_empty=False,
        max_length=64,
    )
    claim_types = serializers.ListField(
        child=serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX),
        allow_empty=False,
        max_length=64,
    )
    reason = serializers.CharField(
        max_length=REASON_MAX, required=False, allow_blank=True, default=""
    )


class OutputBindingDeclarationSerializer(StrictSerializer):
    """Declare what a client surface may read back."""

    key = serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX)
    version = serializers.RegexField(r"^v[1-9][0-9]*$", max_length=VERSION_MAX)
    surface_key = serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX)
    output_kinds = serializers.ListField(
        child=serializers.ChoiceField(
            choices=["accepted_fact", "grounded_brief", "typed_relationship"]
        ),
        allow_empty=False,
        max_length=3,
    )
    object_types = serializers.ListField(
        child=serializers.CharField(max_length=KEY_MAX), allow_empty=False, max_length=64
    )
    claim_types = serializers.ListField(
        child=serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX),
        allow_empty=False,
        max_length=64,
    )
    relationship_types = serializers.ListField(
        child=serializers.CharField(max_length=KEY_MAX),
        required=False,
        allow_empty=True,
        default=list,
        max_length=64,
    )
    grounding_provider_keys = serializers.ListField(
        child=serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX),
        required=False,
        allow_empty=True,
        default=list,
        max_length=32,
    )
    reason = serializers.CharField(
        max_length=REASON_MAX, required=False, allow_blank=True, default=""
    )


class BindingRevocationSerializer(StrictSerializer):
    """Revoke one binding, with the reason a reader of the history will need."""

    binding_key = serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX)
    reason = serializers.CharField(max_length=REASON_MAX, allow_blank=False)


class SubmissionSerializer(StrictSerializer):
    """Submit one piece of evidence through an active input binding."""

    binding_key = serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX)
    provider_key = serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX)
    object_type = serializers.CharField(max_length=KEY_MAX)
    claim_type = serializers.RegexField(
        r"^[a-z][a-z0-9_]{2,119}$",
        max_length=KEY_MAX,
        required=False,
        allow_blank=True,
        default="",
    )
    source_ref = serializers.CharField(max_length=SOURCE_REF_MAX)
    payload = serializers.DictField()
    observed_at = serializers.DateTimeField()
    idempotency_key = serializers.CharField(max_length=IDEMPOTENCY_MAX)


class OutputReadSerializer(StrictSerializer):
    """Read one governed output kind inside an active output binding."""

    binding_key = serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX)
    query = serializers.CharField(required=False, allow_blank=True, default="", max_length=512)
    object_types = CommaSeparatedListField(
        child=serializers.CharField(max_length=KEY_MAX),
        required=False,
        allow_empty=True,
        default=list,
        max_length=64,
    )
    claim_types = CommaSeparatedListField(
        child=serializers.RegexField(r"^[a-z][a-z0-9_]{2,119}$", max_length=KEY_MAX),
        required=False,
        allow_empty=True,
        default=list,
        max_length=64,
    )
    relationship_types = CommaSeparatedListField(
        child=serializers.CharField(max_length=KEY_MAX),
        required=False,
        allow_empty=True,
        default=list,
        max_length=64,
    )
    brief_ref = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=255
    )
    limit = serializers.IntegerField(required=False, min_value=1, max_value=200, default=20)


__all__ = [
    "BindingRevocationSerializer",
    "CommaSeparatedListField",
    "StrictSerializer",
    "InputBindingDeclarationSerializer",
    "OutputBindingDeclarationSerializer",
    "OutputReadSerializer",
    "SubmissionSerializer",
]
