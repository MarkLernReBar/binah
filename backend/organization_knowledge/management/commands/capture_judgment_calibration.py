"""Operator-run calibration capture for the Jev knowledge triage judgments.

Runs the candidate-triage judgment against the live decision service for a
bounded, labeled fixture set and writes a calibration artifact:
per-fixture score, chosen label, expected label, agreement, and token usage.
Nothing is written to the knowledge tables. The artifact feeds evaluation
evidence; thresholds stay in code and change only through review.

Usage (operator shell, key configured in the environment):
    python manage.py capture_judgment_calibration --organization <uuid> --out path.json
    python manage.py capture_judgment_calibration --shapes   # validate fixture
    shapes without network access
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from organization_knowledge.judgment import (
    CLIENT,
    JEV_MODEL_PIN,
    NoulQuestion,
    ScoreQuestion,
    is_configured,
    judgment_cache_key,
)
from organization_knowledge.judgment_triage import (
    _candidate_questions,
    _candidate_state,
    _route_support,
    _CANDIDATE_LEVELS,
)

FIXTURES: list[dict[str, Any]] = [
    {
        "id": "supported-direct-quote",
        "expected": "supported",
        "state": {
            "claim_type": "account_state",
            "claim_text": "The account renewed on the annual plan.",
            "subject": "account:acc-renewed",
            "evidence": [
                {
                    "source_type": "crm_record_evidence",
                    "quote": "Contract signed: annual plan renewal, effective 2026-09-01.",
                    "locator": {"record_id": "acc-renewed"},
                }
            ],
            "compiled_by": "calibration_fixture",
        },
    },
    {
        "id": "unsupported-wrong-subject",
        "expected": "unsupported",
        "state": {
            "claim_type": "account_state",
            "claim_text": "The account is on the annual plan.",
            "subject": "account:acc-monthly",
            "evidence": [
                {
                    "source_type": "crm_record_evidence",
                    "quote": "Customer asked about monthly billing options.",
                    "locator": {"record_id": "acc-monthly"},
                }
            ],
            "compiled_by": "calibration_fixture",
        },
    },
    {
        "id": "ambiguous-partial-context",
        "expected": "ambiguous",
        "state": {
            "claim_type": "account_state",
            "claim_text": "The account churned.",
            "subject": "account:acc-quiet",
            "evidence": [
                {
                    "source_type": "crm_record_evidence",
                    "quote": "No login activity recorded in the last 60 days.",
                    "locator": {"record_id": "acc-quiet"},
                }
            ],
            "compiled_by": "calibration_fixture",
        },
    },
]


class Command(BaseCommand):
    help = (
        "Capture a live Jev triage calibration artifact over labeled fixtures. "
        "Read-only against knowledge tables; writes the artifact file only."
    )

    def add_arguments(self, parser):
        parser.add_argument("--organization", type=str, default="")
        parser.add_argument("--out", type=str, default="")
        parser.add_argument("--shapes", action="store_true")

    def handle(self, *args, **options):
        if options["shapes"]:
            for fixture in FIXTURES:
                state = fixture["state"]
                questions = _candidate_questions(len(state["evidence"]))
                cache_key = judgment_cache_key(state, questions)
                self.stdout.write(
                    f"{fixture['id']}: {len(json.dumps(state))} chars, "
                    f"{len(questions)} questions, hash {cache_key[:12]}"
                )
            self.stdout.write("fixture shapes valid")
            return

        organization = str(options["organization"] or "").strip()
        if not organization:
            raise CommandError("--organization is required for a live capture")
        if not is_configured():
            raise CommandError(
                "JEV_DECISIONS_API_KEY is not configured; set the platform key first"
            )
        try:
            uuid.UUID(organization)
        except ValueError as exc:
            raise CommandError("--organization must be a UUID") from exc

        results = []
        agreed = 0
        for fixture in FIXTURES:
            state = fixture["state"]
            questions = {
                "support": ScoreQuestion(
                    instructions=(
                        "Judge how well the cited evidence substantiates the claim "
                        "text for this claim type."
                    ),
                    criteria=list(_CANDIDATE_LEVELS),
                ),
                "quote_supports": NoulQuestion(
                    instructions=(
                        "Does `evidence[0].quote` from its source substantiate the "
                        "claim text?"
                    ),
                    criteria={
                        "true": "The quote alone supports the claim as written.",
                        "false": "The quote does not support the claim as written.",
                    },
                ),
            }
            response = CLIENT.decide(
                organization_id=organization, state=state, questions=questions
            )
            if response is None:
                raise CommandError(
                    "decision service unavailable; check the key and rate limits"
                )
            support = response.answers["support"]
            label = _route_support(support.score)
            agreed += 1 if label == fixture["expected"] else 0
            results.append(
                {
                    "fixture": fixture["id"],
                    "expected": fixture["expected"],
                    "chosen": label,
                    "support_score": support.score,
                    "probabilities": dict(support.probabilities),
                    "confidence": support.confidence,
                    "quote_noul": response.answers["quote_supports"].noul,
                    "request_hash": judgment_cache_key(state, questions),
                    "usage": {
                        "input_tokens": response.input_tokens,
                        "output_tokens": response.output_tokens,
                    },
                }
            )
            self.stdout.write(
                f"{fixture['id']}: score {support.score:.2f} -> {label} "
                f"(expected {fixture['expected']})"
            )

        artifact = {
            "schema_version": "knowledge_triage_calibration.v1",
            "model": JEV_MODEL_PIN,
            "organization_scope": organization,
            "captured_at": timezone_now_iso(),
            "fixtures": results,
            "agreement": {"agreed": agreed, "total": len(FIXTURES)},
        }
        out_path = str(options["out"] or "").strip()
        if out_path:
            with open(out_path, "w") as handle:
                json.dump(artifact, handle, indent=2, sort_keys=True)
            self.stdout.write(f"artifact written to {out_path}")
        else:
            self.stdout.write(json.dumps(artifact, indent=2, sort_keys=True))


def timezone_now_iso() -> str:
    from django.utils import timezone

    return timezone.now().isoformat()
