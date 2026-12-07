"""Score one client's Brain bundle against Spec Level 1. Report only.

Level 1 is the "Minimum viable Brain" table in ``Brain-Baseline-Spec-rev37``: nine things a
Context Profile must have before it can run. This command reads a ``brain-bundle@1`` document
(the packaged fixture by default), scores it, and prints one row per item with PASS or FAIL
and the reason. It is the program's scoreboard: run it before and after every content slice.

Reads only. No organization is bound, no database is opened, nothing is written, and nothing
is accepted or proposed. Every page in a bundle loads as a proposal, so the report's
``accepted`` column is informational; the content verdict is what a slice moves.

The score is guarded by a recorded history (``fixtures/<client>/level1_history.jsonl``, one
line per accepted bundle revision), not by a pinned digest: the table ends with what changed
since the last recorded line, and ``--record`` appends the line for the revision in the tree.
A row that passed in the previous line may only fail when that line records the expectation
and its reason, so a regression is still refused — and a legitimate regeneration is a one-line
diff instead of a re-pinned hash.

Usage::

    python manage.py brain_level1_readiness --client <slug>
    python manage.py brain_level1_readiness --client <slug> --bundle /tmp/regenerated.yaml
    python manage.py brain_level1_readiness --client <slug> --json
    python manage.py brain_level1_readiness --client <slug> --require-pass   # exit 1 on a FAIL
    python manage.py brain_level1_readiness --client <slug> --record --commit <sha>

Exit code is 0 unless ``--require-pass`` is given and at least one row fails (then 1). The
human table is the default output; ``--json`` prints the typed report
(:func:`~organization_knowledge.migration.level1_readiness.readiness_payload`) plus the
``history`` delta against the last recorded revision.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

from django.core.management.base import BaseCommand, CommandError

from organization_knowledge import brain_bundle
from organization_knowledge.migration import level1_history, level1_readiness


class Command(BaseCommand):
    help = (
        "Score a client's Brain bundle against Spec rev 37 Level 1 (report only): one row "
        "per required item, PASS or FAIL with the reason, and the change since the last "
        "recorded revision."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--client",
            required=True,
            help="Client slug naming the fixture (migration/fixtures/<client>/)",
        )
        parser.add_argument(
            "--bundle",
            default="",
            help="Read this bundle file instead of the packaged fixture (a regeneration diff)",
        )
        parser.add_argument("--json", action="store_true", help="Print the typed report as JSON")
        parser.add_argument(
            "--require-pass",
            action="store_true",
            help="Exit 1 when any Level 1 row fails (for a gate or a cron check)",
        )
        parser.add_argument(
            "--history",
            default="",
            help="Read and record this history file instead of the packaged fixture's",
        )
        parser.add_argument(
            "--record",
            action="store_true",
            help="Append one line for the scored revision to the history (the accepted record)",
        )
        parser.add_argument(
            "--commit",
            default="",
            help="The commit that carries this bundle revision; recorded in the line",
        )
        parser.add_argument(
            "--expect-regression",
            action="append",
            default=[],
            metavar="ITEM:WHY",
            help=(
                "Record that a row which passed in the previous line is expected to fail, "
                "and why. Required with --record when a row falls from PASS to FAIL"
            ),
        )

    def handle(self, *args, **options) -> None:
        client = (options["client"] or "").strip()
        history_path = (options["history"] or "").strip() or None
        recorded: level1_history.HistoryEntry | None = None
        if options["expect_regression"] and not options["record"]:
            raise CommandError("--expect-regression is only meaningful with --record")
        if options["record"] and options["require_pass"]:
            raise CommandError(
                "--record accepts the scored revision and --require-pass rejects a failing "
                "one: run them separately so the record and the exit code cannot disagree"
            )
        try:
            bundle = brain_bundle.load_bundle(
                client, path=(options["bundle"] or "").strip() or None
            )
            report = level1_readiness.score_bundle(bundle, client=bundle.client)
            entries = level1_history.load_history(client, path=history_path)
            delta = level1_history.history_delta(entries[-1], report) if entries else None
            if options["record"]:
                entry = level1_history.entry_from_report(
                    report,
                    # The scorer's own clock: a record dated by the local calendar can name a
                    # day the freshness gate did not see.
                    accepted_on=datetime.now(timezone.utc).date().isoformat(),
                    commit=options["commit"],
                    previous=entries[-1] if entries else None,
                    expected_regressions=_expected_regressions(options["expect_regression"]),
                )
                written = level1_history.append_entry(client, entry, path=history_path)
                recorded, entries = entry, (*entries, entry)
                if not options["json"]:
                    self.stdout.write(f"recorded {entry.bundle_digest} in {written}")
        except brain_bundle.BrainBundleError as exc:
            raise CommandError(f"{exc.code}: {exc}") from exc
        except level1_readiness.ReadinessError as exc:
            raise CommandError(f"level1_readiness: {exc}") from exc
        except level1_history.Level1HistoryError as exc:
            raise CommandError(f"level1_history: {exc}") from exc
        if options["json"]:
            payload = level1_readiness.readiness_payload(report)
            payload["history"] = delta.payload() if delta else None
            self.stdout.write(json.dumps(payload, indent=2, sort_keys=True))
        else:
            self.stdout.write(level1_readiness.render_table(report))
            self.stdout.write(_history_section(client, history_path, entries, delta, recorded))
        failed = report.failed_items
        if options["require_pass"] and failed:
            self.stderr.write(
                f"--require-pass: {len(failed)} of {len(report.rows)} Level 1 rows FAIL "
                f"({', '.join(failed)})"
            )
            sys.exit(1)


def _history_section(
    client: str,
    path: str | None,
    entries: tuple[level1_history.HistoryEntry, ...],
    delta: level1_history.HistoryDelta | None,
    recorded: level1_history.HistoryEntry | None = None,
) -> str:
    """The record the table's numbers are measured against, and the change since it."""

    label = path or f"fixtures/{client}/{level1_history.HISTORY_FIXTURE_NAME}.jsonl"
    lines = [f"history ({label}, {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}):"]
    if delta is not None:
        lines.append(f"    {delta.render()}")
    elif recorded is not None:
        lines.append(
            f"    {recorded.bundle_digest} is the first recorded revision "
            f"(commit {recorded.commit}, {recorded.accepted_on}); the next change prints as a "
            f"delta against it"
        )
    else:
        lines.append(
            f"    no recorded revision for {client}: the score is unrecorded. Record one with "
            f"`python manage.py brain_level1_readiness --client {client} --record "
            f"--commit <sha>` so the next change is a one-line diff"
        )
    return "\n".join(lines)


def _expected_regressions(values: list[str]) -> tuple[tuple[str, str], ...]:
    """``--expect-regression <item>:<why>`` as ``(item, why)`` pairs."""

    pairs: list[tuple[str, str]] = []
    for value in values:
        item, _, reason = value.partition(":")
        if not item.strip() or not reason.strip():
            raise CommandError(
                f"--expect-regression {value!r} must be <row item>:<why the failure is intended>"
            )
        pairs.append((item.strip(), reason.strip()))
    return tuple(pairs)
