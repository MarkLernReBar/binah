"""The accepted revisions of a client's Level 1 score, one reviewable line each.

A Level 1 verdict used to be guarded by pinning the bundle's digest, its page count and the
exact text of the report's table in the tests. That guards the wrong thing: the loader already
refuses a bundle whose ``provenance.digest`` disagrees with its own data, and the provenance
block already states the counts, so a pinned hash only said "nobody touched the fixture" — and
it said it by turning every merge red the moment a content slice regenerated the bundle. On
2026-11-08 a regeneration moved the digest from ``96b717c7…`` to ``47430051…`` and froze main
for the length of an afternoon; every later slice re-pinned the same numbers.

What a reviewer actually needs is the record: which revision was accepted, what it measured,
and which rows moved. That is this module, and the record is one line per accepted revision in
``fixtures/<client>/level1_history.jsonl``. The tests then assert behaviour rather than a hash:

* a row that passed in the previous entry may only fail if the new entry says so and why
  (:func:`check_history`), so a silent regression still stops the change;
* the last entry must describe the committed bundle's digest and measured counts, so a
  regeneration has to append its line in the same change — the reviewable record;
* the report prints the change since the previous entry (:class:`HistoryDelta`), so a reader
  sees what a bundle revision did without diffing two YAML files.

Everything here reads and writes one JSONL file and never opens a database. The entries are
data, so a slice that changes the bundle appends a line instead of re-pinning a hash.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

from organization_knowledge.migration.client_data import FIXTURE_ROOT

if TYPE_CHECKING:  # the import would be a cycle: readiness is scored without the history
    from organization_knowledge.migration.level1_readiness import ReadinessReport

#: ``fixtures/<client>/level1_history.jsonl`` — beside the bundle it describes.
HISTORY_FIXTURE_NAME = "level1_history"
HISTORY_SUFFIX = ".jsonl"

#: The keys one line must carry. Unknown keys are *ignored*, not refused: the file accumulates
#: a line per revision forever, so a later slice that adds a field must not make every line
#: already recorded unreadable. A missing key is still an error, which is what catches a
#: misnamed field.
_ENTRY_KEYS = frozenset(
    {
        "bundle_digest",
        "accepted_on",
        "commit",
        "page_count",
        "link_count",
        "claim_count",
        "tier0_tokens",
        "rows",
        "expected_regressions",
    }
)
_REGRESSION_KEYS = frozenset({"item", "reason"})

#: One line is a record a reviewer reads in the diff; a line longer than this is a document.
MAX_LINE_LENGTH = 900

_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
#: ``date.fromisoformat`` also accepts the compact ``YYYYMMDD`` on 3.11+; a record's date is
#: written one way so two lines cannot disagree about the shape of the same fact.
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Level1HistoryError(ValueError):
    """The recorded history is missing, unreadable, or does not describe the bundle."""


@dataclass(frozen=True)
class ExpectedRegression:
    """A row the new revision is expected to fail, and the reason a person accepted that.

    The move itself is not recorded: it is read from the two lines' verdicts, so a line cannot
    claim a direction the verdicts do not show.
    """

    item: str
    reason: str

    def as_json(self) -> dict[str, str]:
        return {"item": self.item, "reason": self.reason}


@dataclass(frozen=True)
class HistoryEntry:
    """One accepted bundle revision: what it measured, and what it changed on purpose."""

    bundle_digest: str
    accepted_on: str
    commit: str
    page_count: int
    link_count: int
    claim_count: int
    tier0_tokens: int
    rows: Mapping[str, str]
    expected_regressions: tuple[ExpectedRegression, ...] = ()

    def as_json(self) -> dict[str, Any]:
        """The line as JSON-ready data, with the keys a reader needs and no others."""

        return {
            "bundle_digest": self.bundle_digest,
            "accepted_on": self.accepted_on,
            "commit": self.commit,
            "page_count": self.page_count,
            "link_count": self.link_count,
            "claim_count": self.claim_count,
            "tier0_tokens": self.tier0_tokens,
            "rows": dict(self.rows),
            "expected_regressions": [
                regression.as_json() for regression in self.expected_regressions
            ],
        }


@dataclass(frozen=True)
class VerdictMove:
    """One row's verdict between two revisions."""

    item: str
    was: str
    now: str


@dataclass(frozen=True)
class HistoryDelta:
    """What the measured score changed since the last recorded entry."""

    since: HistoryEntry
    digest: str
    page_delta: int
    link_delta: int
    claim_delta: int
    tier0_token_delta: int
    verdict_moves: tuple[VerdictMove, ...]
    rows_added: tuple[str, ...] = ()
    rows_removed: tuple[str, ...] = ()

    @property
    def unchanged(self) -> bool:
        """Same revision *and* nothing moved: a hand-built entry can differ in its rows."""

        return (
            self.since.bundle_digest == self.digest
            and not self.verdict_moves
            and not self.rows_added
            and not self.rows_removed
        )

    def render(self) -> str:
        """One line: the entry it is measured against, then each count and row that moved."""

        head = (
            f"since {self.since.accepted_on} ({_short_digest(self.since.bundle_digest)}, "
            f"commit {self.since.commit})"
        )
        if self.unchanged:
            return f"{head}: unchanged"
        moves = [f"{move.item} {move.was}->{move.now}" for move in self.verdict_moves]
        moves.extend(f"+{item} (new row)" for item in self.rows_added)
        moves.extend(f"-{item} (row gone)" for item in self.rows_removed)
        return (
            f"{head}: pages {self.page_delta:+d}, links {self.link_delta:+d}, "
            f"claims {self.claim_delta:+d}, tier 0 tokens {self.tier0_token_delta:+d}, "
            f"rows {', '.join(moves) or 'unchanged'}"
        )

    def payload(self) -> dict[str, Any]:
        return {
            "since": {
                "bundle_digest": self.since.bundle_digest,
                "accepted_on": self.since.accepted_on,
                "commit": self.since.commit,
            },
            "bundle_digest": self.digest,
            "unchanged": self.unchanged,
            "page_delta": self.page_delta,
            "link_delta": self.link_delta,
            "claim_delta": self.claim_delta,
            "tier0_token_delta": self.tier0_token_delta,
            "verdict_moves": [
                {"item": move.item, "was": move.was, "now": move.now}
                for move in self.verdict_moves
            ],
            "rows_added": list(self.rows_added),
            "rows_removed": list(self.rows_removed),
        }


def history_path(client: str) -> Path:
    """Where the recorded history for ``client`` lives, or would live."""

    return FIXTURE_ROOT / client / f"{HISTORY_FIXTURE_NAME}{HISTORY_SUFFIX}"


def load_history(client: str, *, path: str | Path | None = None) -> tuple[HistoryEntry, ...]:
    """Every recorded revision for one client, oldest first.

    A client with no file has no recorded revision, which is an empty tuple and never a pass:
    :func:`check_history` refuses to certify a bundle that nothing recorded.
    """

    source = Path(path) if path else history_path(client)
    if not source.is_file():
        return ()
    entries: list[HistoryEntry] = []
    for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            raise Level1HistoryError(f"{source} line {number} is blank; one line per revision")
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise Level1HistoryError(f"{source} line {number} is not JSON: {exc}") from exc
        entries.append(_parse_entry(raw, where=f"{source} line {number}"))
    digests = [entry.bundle_digest for entry in entries]
    repeated = next((digest for digest in digests if digests.count(digest) > 1), "")
    if repeated:
        raise Level1HistoryError(
            f"{source} records the bundle {repeated} more than once; one line per revision"
        )
    return tuple(entries)


def entry_from_report(
    report: "ReadinessReport",
    *,
    accepted_on: str,
    commit: str,
    previous: HistoryEntry | None = None,
    expected_regressions: Sequence[tuple[str, str]] = (),
) -> HistoryEntry:
    """The line that records ``report``, refusing a regression nobody wrote down.

    ``expected_regressions`` is a sequence of ``(item, reason)``: the rows a person accepted
    turning from PASS to FAIL. A regression that is not named here raises, because the record
    is where a reviewer sees the decision — deriving the reason from the verdict would record
    nothing a reader could disagree with.
    """

    if not commit.strip():
        raise Level1HistoryError("a history line records the commit that carries the revision")
    entry = HistoryEntry(
        bundle_digest=report.digest,
        accepted_on=accepted_on,
        commit=commit.strip(),
        page_count=report.page_count,
        link_count=report.link_count,
        claim_count=report.claim_count,
        tier0_tokens=report.cross_cutting.tier0.estimated_tokens,
        rows={row.item: row.verdict for row in report.rows},
        expected_regressions=tuple(
            ExpectedRegression(item=item, reason=reason) for item, reason in expected_regressions
        ),
    )
    if previous is not None:
        _verify_step(previous, entry, client=report.client)
    return entry


def append_entry(
    client: str, entry: HistoryEntry, *, path: str | Path | None = None
) -> Path:
    """Append one line to the client's history and return the file written."""

    source = Path(path) if path else history_path(client)
    entries = load_history(client, path=source)
    if any(recorded.bundle_digest == entry.bundle_digest for recorded in entries):
        raise Level1HistoryError(
            f"{source} already records {entry.bundle_digest}; a revision is recorded once"
        )
    line = json.dumps(entry.as_json(), sort_keys=True)
    if len(line) > MAX_LINE_LENGTH:
        raise Level1HistoryError(
            f"the recorded line is {len(line)} characters; a record a reviewer reads in the "
            f"diff stays under {MAX_LINE_LENGTH}"
        )
    source.parent.mkdir(parents=True, exist_ok=True)
    with source.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    return source


def history_delta(entry: HistoryEntry, report: "ReadinessReport") -> HistoryDelta:
    """What ``report`` measures relative to one recorded entry."""

    measured = {row.item: row.verdict for row in report.rows}
    return HistoryDelta(
        since=entry,
        digest=report.digest,
        page_delta=report.page_count - entry.page_count,
        link_delta=report.link_count - entry.link_count,
        claim_delta=report.claim_count - entry.claim_count,
        tier0_token_delta=(
            report.cross_cutting.tier0.estimated_tokens - entry.tier0_tokens
        ),
        verdict_moves=tuple(
            VerdictMove(item=item, was=entry.rows[item], now=measured[item])
            for item in _ordered_items(report)
            if item in entry.rows and entry.rows[item] != measured[item]
        ),
        rows_added=tuple(item for item in measured if item not in entry.rows),
        rows_removed=tuple(item for item in entry.rows if item not in measured),
    )


def check_history(
    entries: Sequence[HistoryEntry], report: "ReadinessReport", *, client: str
) -> None:
    """Refuse a history that does not describe ``report``, or a silent regression.

    Three questions, in the order a reviewer asks them: is there a record at all, does the
    last line describe the bundle in the tree, and did any row that passed stop passing
    without someone saying so.
    """

    if not entries:
        raise Level1HistoryError(
            f"no history for {client!r}: the score is unrecorded. Append one line with "
            f"`{_record_command(client)}`"
        )
    last = entries[-1]
    if last.bundle_digest != report.digest:
        raise Level1HistoryError(
            f"the committed bundle hashes to {report.digest} but the last history line "
            f"({last.accepted_on}, commit {last.commit}) records {last.bundle_digest}: a "
            f"bundle change must append one history line in the same change. Run "
            f"`{_record_command(client)}` and keep the line it appends"
        )
    measured = {row.item: row.verdict for row in report.rows}
    if dict(last.rows) != measured:
        raise Level1HistoryError(
            f"the last history line records rows {dict(last.rows)} but the bundle scores "
            f"{measured}: re-record the revision with `{_record_command(client)}`"
        )
    for field in ("page_count", "link_count", "claim_count", "tier0_tokens"):
        recorded, current = getattr(last, field), _measured_value(report, field)
        if recorded != current:
            raise Level1HistoryError(
                f"the last history line records {field} {recorded} but the bundle measures "
                f"{current}: re-record the revision with `{_record_command(client)}`"
            )
    if len(entries) > 1:
        _verify_step(entries[-2], last, client=client)


def _measured_value(report: "ReadinessReport", field: str) -> int:
    if field == "tier0_tokens":
        return report.cross_cutting.tier0.estimated_tokens
    return int(getattr(report, field))


_WAS_PASS = "PASS"
_NOW_FAIL = "FAIL"


def _verify_step(previous: HistoryEntry, entry: HistoryEntry, *, client: str) -> None:
    """One revision against the one before it: a fall to FAIL needs a recorded reason."""

    declared = {regression.item: regression for regression in entry.expected_regressions}
    for item, was in previous.rows.items():
        now = entry.rows.get(item)
        if was == _WAS_PASS and now == _NOW_FAIL and item not in declared:
            raise Level1HistoryError(
                f"row {item!r} passed on {previous.accepted_on} ({previous.bundle_digest}) "
                f"and fails now, and the new line records no expectation for it. If the "
                f"failure is intended, record it and why: "
                f"`{_record_command(client)} --expect-regression {item}:'<why>'`"
            )
    for item, regression in declared.items():
        moved = previous.rows.get(item) == _WAS_PASS and entry.rows.get(item) == _NOW_FAIL
        if not moved:
            raise Level1HistoryError(
                f"the new line records an expected regression for {item!r} "
                f"({previous.rows.get(item)}->{entry.rows.get(item)}) that did not happen: "
                f"remove it from the recorded line"
            )
        if not regression.reason.strip():
            raise Level1HistoryError(
                f"the expected regression for {item!r} records no reason; a reviewer reads "
                f"the reason, not the verdict"
            )


def _ordered_items(report: "ReadinessReport") -> tuple[str, ...]:
    return tuple(row.item for row in report.rows)


def _record_command(client: str) -> str:
    return (
        f"python manage.py brain_level1_readiness --client {client} --record --commit <sha>"
    )


def _short_digest(digest: str) -> str:
    return digest.split(":", 1)[-1][:8]


def _parse_entry(raw: Any, *, where: str) -> HistoryEntry:
    if not isinstance(raw, Mapping):
        raise Level1HistoryError(f"{where} must be a JSON object")
    missing = _ENTRY_KEYS - frozenset(raw)
    if missing:
        raise Level1HistoryError(f"{where} is missing {sorted(missing)}")
    rows = raw["rows"]
    if not isinstance(rows, Mapping) or not rows:
        raise Level1HistoryError(f"{where} must record at least one row verdict")
    for item, verdict in rows.items():
        if verdict not in (_WAS_PASS, _NOW_FAIL):
            raise Level1HistoryError(
                f"{where} records verdict {verdict!r} for {item!r}; expected PASS or FAIL"
            )
    counts: dict[str, int] = {}
    for field in ("page_count", "link_count", "claim_count", "tier0_tokens"):
        value = raw[field]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise Level1HistoryError(f"{where} records {field} {value!r}; expected a count")
        counts[field] = value
    for field in ("bundle_digest", "accepted_on", "commit"):
        if not isinstance(raw[field], str) or not raw[field].strip():
            raise Level1HistoryError(f"{where} must record a non-empty {field}")
    if not _DIGEST.fullmatch(str(raw["bundle_digest"])):
        raise Level1HistoryError(
            f"{where} records bundle_digest {raw['bundle_digest']!r}; expected sha256:<64 hex>"
        )
    accepted_on = str(raw["accepted_on"])
    try:
        if not _ISO_DATE.match(accepted_on):
            raise ValueError(accepted_on)
        date.fromisoformat(accepted_on)
    except ValueError as exc:
        raise Level1HistoryError(
            f"{where} records accepted_on {accepted_on!r}; expected an ISO YYYY-MM-DD date"
        ) from exc
    return HistoryEntry(
        bundle_digest=str(raw["bundle_digest"]),
        accepted_on=str(raw["accepted_on"]),
        commit=str(raw["commit"]),
        page_count=counts["page_count"],
        link_count=counts["link_count"],
        claim_count=counts["claim_count"],
        tier0_tokens=counts["tier0_tokens"],
        rows={str(item): str(verdict) for item, verdict in rows.items()},
        expected_regressions=tuple(
            _parse_regression(entry, where=where)
            for entry in _regressions(raw["expected_regressions"], where=where)
        ),
    )


def _regressions(raw: Any, *, where: str) -> Iterable[Any]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise Level1HistoryError(f"{where} expected_regressions must be a list")
    return raw


def _parse_regression(raw: Any, *, where: str) -> ExpectedRegression:
    if not isinstance(raw, Mapping) or not _REGRESSION_KEYS <= frozenset(raw):
        raise Level1HistoryError(
            f"{where} expected_regressions entries record {sorted(_REGRESSION_KEYS)}"
        )
    item, reason = str(raw["item"]).strip(), str(raw["reason"]).strip()
    if not item or not reason:
        raise Level1HistoryError(
            f"{where} expected_regressions entries name the row and why it is expected to fail"
        )
    return ExpectedRegression(item=item, reason=reason)
