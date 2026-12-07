"""Typed read interpretation and shape validation for admitted claim families.

A claim's immutable payload is the meaning a reader consumes. The Research
fact families publish structured records with no ``text``: the predicate lives
in ``field_key``, the value in ``value``, and the pinned meaning in
``field_contract``. Reading only ``text`` drops them from context and
reflection; reading only the first display-ish key can render a company's
display name as if it were the assertion.

This module derives one typed interpretation -- subject, field meaning, value,
unit and pinned definition -- plus a human-readable statement from the payload
bytes themselves, so historical accepted revisions (including unversioned
ones) keep their meaning without a re-write. It also enforces the closed shape
each registered family declares, refusing unsupported payloads at candidate
compilation and accepted publication rather than stringifying them.

The module holds no storage and imports no provider package: it reads the
immutable mapping and the closed registry only.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from .registries import (
    DEFAULT_INTERPRETATION_BY_CLAIM_TYPE,
    INTERPRETATION_CONTRACTS,
)
from .services import KnowledgeServiceError

_FACT_SCHEMA = "research_accepted_fact.v1"
_VALUE_NODE_SCHEMA = "research_value_node.v1"
_LINK_SCHEMA = "research_fact_links.v1"
_FACT_VALUE_TYPES = ("string", "integer", "boolean")
_SPEAKABLE_KEY = re.compile(r"^[a-z][a-z0-9_]*$")
_MAX_STATEMENT = 4000


def _normalized_claim_type(claim_type: Any) -> str:
    return str(claim_type or "").strip().lower()


def _declared_schema(payload: Any) -> str:
    if not isinstance(payload, Mapping):
        return ""
    return str(payload.get("schema_version") or "").strip()


def _resolve_family_key(payload: Any, *, claim_type: str = "") -> str:
    """The registered interpretation family one payload answers to, or ``""``.

    The declared ``schema_version`` names the family first; a claim type that
    owns a family falls back to it; an unversioned payload that still carries
    the field-fact predicate/value pair is the historical shape of the Research
    fact family. Anything else has no registered family and is untouched.
    """

    schema = _declared_schema(payload)
    if schema:
        for contract in INTERPRETATION_CONTRACTS.values():
            if schema in contract.schema_versions:
                return contract.key
        claim_key = DEFAULT_INTERPRETATION_BY_CLAIM_TYPE.get(
            _normalized_claim_type(claim_type), ""
        )
        if claim_key:
            return claim_key
        return ""
    claim_key = DEFAULT_INTERPRETATION_BY_CLAIM_TYPE.get(
        _normalized_claim_type(claim_type), ""
    )
    if claim_key:
        return claim_key
    if isinstance(payload, Mapping) and "field_key" in payload and "value" in payload:
        return DEFAULT_INTERPRETATION_BY_CLAIM_TYPE.get("research_context_fact", "")
    return ""


def _payload_family(payload: Mapping[str, Any]) -> str:
    """The shape inside the Research fact family, or ``""`` when unsupported."""

    schema = _declared_schema(payload)
    if schema:
        if schema == _FACT_SCHEMA:
            return "fact"
        if schema == _VALUE_NODE_SCHEMA:
            return "value_node"
        if schema == _LINK_SCHEMA:
            return "link"
        return ""
    if "field_key" in payload and "value" in payload:
        return "fact"
    if "relationship_type" in payload or "value_node" in payload:
        return "link"
    if "name" in payload and "value" in payload:
        return "value_node"
    return ""


def _field_meaning(field_key: str) -> str:
    text = field_key.replace("_", " ").strip()
    if not text:
        return "Value"
    return text[:1].upper() + text[1:]


def _value_text(value: Any) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _definition(payload: Mapping[str, Any]) -> tuple[str, str]:
    definition = payload.get("field_contract")
    if not isinstance(definition, Mapping):
        return "unversioned", "unversioned"
    key = str(definition.get("key") or "unversioned").strip() or "unversioned"
    version = str(definition.get("version") or "unversioned").strip() or "unversioned"
    return key, version


def interpret_claim_payload(
    payload: Any, *, claim_type: str = ""
) -> dict[str, Any] | None:
    """A typed read interpretation of one immutable payload, or ``None``.

    Only the field-fact family needs one: the value-node and link payloads
    already carry authored ``text``. The interpretation exposes the subject,
    field meaning, value, unit and pinned definition, and derives the
    human-readable statement the shared read path renders. A payload outside
    the admitted families keeps its verbatim wording and returns ``None``.
    """

    if _resolve_family_key(payload, claim_type=claim_type) != "research_fact":
        return None
    if not isinstance(payload, Mapping):
        return None
    schema = _declared_schema(payload)
    if schema and schema != _FACT_SCHEMA:
        return None
    field_key = payload.get("field_key")
    if not isinstance(field_key, str) or not field_key.strip() or "value" not in payload:
        return None
    field_key = field_key.strip()
    value = payload.get("value")
    unit = str(payload.get("unit") or "").strip()
    definition_key, definition_version = _definition(payload)
    field_meaning = _field_meaning(field_key)
    unit_suffix = f" {unit}" if unit else ""
    statement = f"{field_meaning}: {_value_text(value)}{unit_suffix}"[:_MAX_STATEMENT]
    return {
        "schema_version": schema or "unversioned",
        "family": "research_fact",
        "subject_type": str(payload.get("subject_type") or "").strip(),
        "subject_id": str(payload.get("subject_id") or "").strip(),
        "field_key": field_key,
        "field_meaning": field_meaning,
        "value": value,
        "value_type": str(payload.get("value_type") or "").strip(),
        "unit": unit,
        "definition_key": definition_key,
        "definition_version": definition_version,
        "unversioned": definition_version == "unversioned",
        "statement": statement,
    }


def _validate_fact(payload: Mapping[str, Any], *, versioned: bool) -> None:
    field_key = payload.get("field_key")
    if not isinstance(field_key, str) or not field_key.strip():
        raise KnowledgeServiceError("research fact payload requires a field_key")
    field_key = field_key.strip()
    if versioned and not _SPEAKABLE_KEY.fullmatch(field_key):
        raise KnowledgeServiceError("research fact field_key must be a stable snake_case key")
    if "value" not in payload:
        raise KnowledgeServiceError("research fact payload requires a value")
    value = payload["value"]
    if isinstance(value, (Mapping, list, tuple)):
        raise KnowledgeServiceError("research fact value must be a scalar")
    declared = str(payload.get("value_type") or "").strip().lower()
    if declared:
        if declared not in _FACT_VALUE_TYPES:
            raise KnowledgeServiceError("research fact value_type is unsupported")
        if declared == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise KnowledgeServiceError(
                    "research fact integer value does not match its declared value_type"
                )
        elif declared == "boolean":
            if not isinstance(value, bool):
                raise KnowledgeServiceError(
                    "research fact boolean value does not match its declared value_type"
                )
        elif not isinstance(value, str):
            raise KnowledgeServiceError(
                "research fact string value does not match its declared value_type"
            )
    unit = payload.get("unit")
    if unit is not None and not isinstance(unit, str):
        raise KnowledgeServiceError("research fact unit must be a string")
    definition = payload.get("field_contract")
    if definition is not None and not isinstance(definition, Mapping):
        raise KnowledgeServiceError("research fact field_contract must be an object")


def _validate_value_node(payload: Mapping[str, Any]) -> None:
    for key in ("subject_type", "subject_id", "name", "value"):
        if not str(payload.get(key) or "").strip():
            raise KnowledgeServiceError(f"research value node requires {key}")
    if isinstance(payload["value"], (Mapping, list, tuple)):
        raise KnowledgeServiceError("research value node value must be a scalar")


def _validate_link(payload: Mapping[str, Any]) -> None:
    relationship_type = str(payload.get("relationship_type") or "").strip().lower()
    if (
        not relationship_type
        or not _SPEAKABLE_KEY.fullmatch(relationship_type)
        or len(relationship_type) > 120
    ):
        raise KnowledgeServiceError(
            "research link relationship_type must be a stable snake_case key"
        )
    if not str(payload.get("field_key") or "").strip():
        raise KnowledgeServiceError("research link requires its originating field_key")
    value_node = payload.get("value_node")
    if not isinstance(value_node, Mapping):
        raise KnowledgeServiceError("research link requires a value_node object")
    for key in ("target_kind", "subject_ref"):
        if not str(value_node.get(key) or "").strip():
            raise KnowledgeServiceError(f"research link value_node requires {key}")
    citations = payload.get("citations")
    if citations is not None and not isinstance(citations, list):
        raise KnowledgeServiceError("research link citations must be a list")


def _is_registered_family_version_drift(schema: str) -> bool:
    """True when ``schema`` is an unregistered version of a known family id.

    ``research_accepted_fact.v2`` drifts from the registered
    ``research_accepted_fact.v1`` and is refused. A wholly different schema id
    (an older producer's own family, e.g. ``research_fact_link.v1``) is not a
    drift and keeps the producer's existing contract.
    """

    for contract in INTERPRETATION_CONTRACTS.values():
        for known in contract.schema_versions:
            base = known.rsplit(".v", 1)[0]
            if schema == base or schema.startswith(base + "."):
                return True
    return False


def validate_claim_payload(payload: Any, *, claim_type: str = "") -> None:
    """Refuse an unsupported shape for a payload that declares a family.

    Enforcement is keyed on the payload's declared ``schema_version``: a
    registered family is validated strictly, and a declared-but-unregistered
    version *of that family* is refused rather than guessed. An unversioned
    payload keeps its producer's contract unless it already carries the
    admitted field-fact predicate/value pair, which is validated leniently so
    historical accepted revisions still publish. A claim type with no
    registered family, and a wholly different schema id, are untouched.
    """

    if not isinstance(payload, Mapping):
        return
    schema = _declared_schema(payload)
    claim_key = DEFAULT_INTERPRETATION_BY_CLAIM_TYPE.get(
        _normalized_claim_type(claim_type), ""
    )
    if not schema:
        if claim_key == "research_fact" and "field_key" in payload and "value" in payload:
            _validate_fact(payload, versioned=False)
        return
    contract = next(
        (
            candidate
            for candidate in INTERPRETATION_CONTRACTS.values()
            if schema in candidate.schema_versions
        ),
        None,
    )
    if contract is None:
        if claim_key and _is_registered_family_version_drift(schema):
            raise KnowledgeServiceError("unsupported claim payload schema_version")
        return
    family = _payload_family(payload)
    if family == "fact":
        _validate_fact(payload, versioned=True)
    elif family == "value_node":
        _validate_value_node(payload)
    elif family == "link":
        _validate_link(payload)
    else:
        raise KnowledgeServiceError("unsupported claim payload shape")


def validate_relationship_item(item: Any) -> None:
    """Refuse an unsupported declared relationship family shape.

    Only the Research link family is typed here; a relationship item without a
    declared family keeps the historical label-from-claim-type contract.
    """

    if not isinstance(item, Mapping):
        return
    payload = item.get("payload")
    if not isinstance(payload, Mapping):
        return
    if _declared_schema(payload) != _LINK_SCHEMA:
        return
    _validate_link(payload)
