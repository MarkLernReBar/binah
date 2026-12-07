"""Consume ``ContentEdit`` rows and maintain ``AIPreference`` rows.

Ported from ``ai_learning/services/learning_services.py::PreferenceLearningService``
in the source tree. The learning loop is unchanged:

1. read unprocessed edits above a magnitude floor, in creation order;
2. infer preferences from each edit (length change, tone signals, subject-line
   length, CTA style, plus any explicit preferences the producer stamped on the
   edit);
3. upsert one ``AIPreference`` per (scope, category, key) and bump its
   confidence from the sample count;
4. log a ``PreferenceLearningEvent`` per upsert, then mark the edit processed.

TWO DELIBERATE DIFFERENCES FROM THE SOURCE, BOTH STRUCTURAL
-----------------------------------------------------------
* ``DataSourceWeightOptimizationService`` is NOT ported. It reads
  ``content.models.DataSourceWeight`` and per-sequence open/reply performance —
  neither is in this slice, and the trainer never calls it. Weight optimization
  for the trainer comes from the pairwise session tally in ``trainer.apply``,
  which is a different mechanism with different inputs.
* Worker and operator calls bind the named workspace for each database unit.

The per-edit transaction boundary is the source's and is load-bearing: one bad
edit must roll back alone and not take the batch with it.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional

from django.db import transaction
from django.utils import timezone

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import tenant_database_unit_if_unbound

from .models import AIPreference, ContentEdit, PreferenceLearningEvent

logger = logging.getLogger(__name__)


class PreferenceLearningService:
    """The learning loop for one organization."""

    #: Sample counts at which a preference's confidence LEVEL steps up.
    MIN_SAMPLES_MEDIUM = 5
    MIN_SAMPLES_HIGH = 20

    #: Categories the edit heuristics can produce, with their vocabulary. Kept
    #: for callers that need to know which keys this service may create.
    INFERABLE_CATEGORIES = {
        "tone": ["casual", "friendly", "formal"],
        "length": ["concise", "moderate", "detailed"],
        "cta": ["soft", "direct", "question"],
        "personalization": ["minimal", "moderate", "heavy"],
        "subject_line": ["short", "medium", "long"],
        "opening": ["question", "statement", "personalized"],
        "closing": ["soft", "direct", "scheduled"],
    }

    def __init__(self, organization):
        self.organization = organization

    def process_content_edits(
        self,
        sequence_id=None,
        user=None,
        batch_size: int = 50,
        min_edit_magnitude: float = 0.1,
    ) -> Dict[str, Any]:
        """Process unprocessed edits and update preferences.

        Returns ``{"edits_processed", "preferences_created",
        "preferences_updated", "events_logged"}``.

        ``sequence_id`` / ``user`` narrow the batch. Both are optional because a
        trainer-only organization has no sequence anchor yet (see
        :mod:`learning_support.sequences`), and user-scoped learning is the
        correct outcome in that case.
        """

        logger.info(
            "Processing content edits for %s (sequence=%s, user=%s)",
            self.organization_id,
            sequence_id,
            user,
        )

        with tenant_database_unit_if_unbound(self.organization_id, using=current_tenant_db_alias()):
            query = ContentEdit.objects.filter(
                organization=self.organization,
                is_processed=False,
                edit_magnitude__gte=min_edit_magnitude,
            ).select_related("edited_by")

            if sequence_id:
                query = query.filter(sequence_id=sequence_id)
            if user:
                query = query.filter(edited_by=user)
            edits = list(query.order_by("created_at")[:batch_size])

        stats = {
            "edits_processed": 0,
            "preferences_created": 0,
            "preferences_updated": 0,
            "events_logged": 0,
        }

        for edit in edits:
            try:
                result = self.process_edit(edit)
                for key, value in result.items():
                    stats[key] += value
            except Exception as error:  # noqa: BLE001 - one bad edit must not stop the batch
                # Logged with the traceback and the edit id, and the loop
                # continues: the batch is a queue, not a unit. A caller that
                # needs all-or-nothing does not get it here, and the source does
                # not offer it either.
                logger.error("Error processing edit %s: %s", edit.id, error, exc_info=True)
                continue

        logger.info(
            "Processed %s edits: %s created, %s updated",
            stats["edits_processed"],
            stats["preferences_created"],
            stats["preferences_updated"],
        )
        return stats

    def process_edit(self, edit: ContentEdit) -> Dict[str, int]:
        """Learn from this exact edit once, within its own workspace and transaction."""
        using = current_tenant_db_alias()
        with tenant_database_unit_if_unbound(self.organization_id, using=using), transaction.atomic(using=using):
            edit = ContentEdit.objects.select_for_update().get(pk=edit.pk, organization=self.organization)
            stats = {"edits_processed": 0, "preferences_created": 0, "preferences_updated": 0, "events_logged": 0}
            if edit.is_processed:
                return stats

            for preference_data in self._infer_preferences_from_edit(edit):
                preference, created = self._update_or_create_preference(
                    edit=edit,
                    category=preference_data["category"],
                    preference_key=preference_data["key"],
                    preference_value=preference_data["value"],
                    reasoning=preference_data["reasoning"],
                )

                if created:
                    stats["preferences_created"] += 1
                    event_type = "created"
                else:
                    stats["preferences_updated"] += 1
                    event_type = "updated" if preference.sample_count > 1 else "confidence_increased"

                PreferenceLearningEvent.objects.create(
                    organization=self.organization,
                    preference=preference,
                    event_type=event_type,
                    triggered_by_edit=edit,
                    triggered_by_user=edit.edited_by,
                    new_value=preference.preference_value,
                    new_confidence=preference.confidence_score,
                    reasoning=preference_data["reasoning"],
                )
                stats["events_logged"] += 1

            stats["edits_processed"] = 1
            edit.is_processed = True
            edit.processed_at = timezone.now()
            edit.save(update_fields=["is_processed", "processed_at"])

            return stats

    def _infer_preferences_from_edit(self, edit: ContentEdit) -> List[Dict[str, Any]]:
        preferences: List[Dict[str, Any]] = []

        explicit_preferences = self._extract_explicit_preferences_from_edit(edit)
        if explicit_preferences:
            preferences.extend(explicit_preferences)

        if edit.word_count_delta != 0:
            original_words = len(edit.original_body.split())
            edited_words = len(edit.edited_body.split())

            if edited_words > 0:
                change_pct = (edited_words - original_words) / max(original_words, 1)

                if change_pct < -0.2:
                    preferences.append(
                        {
                            "category": "length",
                            "key": "preferred_word_count",
                            "value": {"target": edited_words, "preference": "concise"},
                            "reasoning": (
                                f"User shortened content from {original_words} "
                                f"to {edited_words} words"
                            ),
                        }
                    )
                elif change_pct > 0.2:
                    preferences.append(
                        {
                            "category": "length",
                            "key": "preferred_word_count",
                            "value": {"target": edited_words, "preference": "detailed"},
                            "reasoning": (
                                f"User lengthened content from {original_words} "
                                f"to {edited_words} words"
                            ),
                        }
                    )

        tone_signals = self._detect_tone_changes(edit.original_body, edit.edited_body)
        if tone_signals:
            preferences.append(
                {
                    "category": "tone",
                    "key": "preferred_tone",
                    "value": tone_signals,
                    "reasoning": "Detected tone adjustments in edit",
                }
            )

        if edit.original_subject != edit.edited_subject and edit.edited_subject:
            original_len = len(edit.original_subject)
            edited_len = len(edit.edited_subject)

            preferences.append(
                {
                    "category": "subject_line",
                    "key": "preferred_subject_length",
                    "value": {
                        "target_length": edited_len,
                        "preference": (
                            "short" if edited_len < 40 else "medium" if edited_len < 60 else "long"
                        ),
                    },
                    "reasoning": (
                        f"User changed subject line length from {original_len} "
                        f"to {edited_len} chars"
                    ),
                }
            )

        cta_change = self._detect_cta_changes(edit.original_body, edit.edited_body)
        if cta_change:
            preferences.append(
                {
                    "category": "cta",
                    "key": "preferred_cta_style",
                    "value": cta_change,
                    "reasoning": "Detected CTA style change in edit",
                }
            )

        return preferences

    def _extract_explicit_preferences_from_edit(self, edit: ContentEdit) -> List[Dict[str, Any]]:
        """Preferences the producer already named, from ``ai_inferred_preference``.

        Validated against the category vocabulary rather than trusted: the blob
        is written by ingestion, and an off-vocabulary category would create a
        preference no reader can ever select.
        """

        payload = (
            edit.ai_inferred_preference if isinstance(edit.ai_inferred_preference, dict) else {}
        )
        explicit = payload.get("explicit_preferences") or []
        if not isinstance(explicit, list):
            return []

        valid_categories = {choice[0] for choice in AIPreference.PREFERENCE_CATEGORIES}
        normalized: List[Dict[str, Any]] = []
        for entry in explicit:
            if not isinstance(entry, dict):
                continue
            category = str(entry.get("category") or "").strip()
            key = str(entry.get("key") or "").strip()
            value = entry.get("value")
            reasoning = str(entry.get("reasoning") or "").strip()
            if (
                not category
                or category not in valid_categories
                or not key
                or not isinstance(value, dict)
            ):
                continue
            normalized.append(
                {
                    "category": category,
                    "key": key,
                    "value": value,
                    "reasoning": reasoning
                    or "Derived from explicit feedback on generated content",
                }
            )
        return normalized

    def _detect_tone_changes(self, original: str, edited: str) -> Optional[Dict[str, Any]]:
        tone_signals: Dict[str, Any] = {}

        original_exclaim = original.count("!")
        edited_exclaim = edited.count("!")
        if edited_exclaim < original_exclaim:
            tone_signals["avoid_exclamations"] = True
            tone_signals["formality"] = "formal"
        elif edited_exclaim > original_exclaim:
            tone_signals["use_exclamations"] = True
            tone_signals["formality"] = "casual"

        original_questions = original.count("?")
        edited_questions = edited.count("?")
        if edited_questions > original_questions:
            tone_signals["use_questions"] = True

        contractions = ["I'm", "you're", "we're", "it's", "don't", "can't", "won't"]
        original_contractions = sum(1 for c in contractions if c.lower() in original.lower())
        edited_contractions = sum(1 for c in contractions if c.lower() in edited.lower())

        if edited_contractions < original_contractions:
            tone_signals["avoid_contractions"] = True
            tone_signals["formality"] = "formal"
        elif edited_contractions > original_contractions:
            tone_signals["use_contractions"] = True
            tone_signals["formality"] = "casual"

        return tone_signals if tone_signals else None

    def _detect_cta_changes(self, original: str, edited: str) -> Optional[Dict[str, Any]]:
        question_cta = [
            "would you be open",
            "are you available",
            "can we schedule",
            "interested in",
        ]
        direct_cta = ["let's schedule", "book a call", "set up a time", "reply with"]
        soft_cta = ["if you're interested", "feel free", "no pressure", "when you have time"]

        original_lower = original.lower()
        edited_lower = edited.lower()

        def style_of(text: str) -> str | None:
            if any(phrase in text for phrase in question_cta):
                return "question"
            if any(phrase in text for phrase in direct_cta):
                return "direct"
            if any(phrase in text for phrase in soft_cta):
                return "soft"
            return None

        cta_style = style_of(edited_lower)
        if cta_style and cta_style != style_of(original_lower):
            return {"preferred_style": cta_style}

        return None

    def _update_or_create_preference(
        self,
        edit: ContentEdit,
        category: str,
        preference_key: str,
        preference_value: Dict[str, Any],
        reasoning: str,
    ) -> tuple[AIPreference, bool]:
        sequence_id = edit.sequence_id or None
        user = edit.edited_by if edit.edited_by else None

        preference, created = AIPreference.objects.select_for_update().get_or_create(
            organization=self.organization,
            sequence_id=sequence_id,
            user=user,
            category=category,
            preference_key=preference_key,
            defaults={
                "preference_value": preference_value,
                "description": reasoning,
                "sample_count": 1,
                "confidence_score": Decimal("0.1"),
                "confidence_level": "low",
                "last_updated_from_learning": timezone.now(),
            },
        )

        if not created:
            preference.sample_count += 1
            preference.preference_value = preference_value
            preference.description = reasoning
            preference.confidence_score = min(
                Decimal("1.0"), Decimal(str(0.1 + (preference.sample_count * 0.05)))
            )
            preference.update_confidence()
            preference.last_updated_from_learning = timezone.now()
            preference.save()

        return preference, created

    def reset_preferences(
        self, sequence_id=None, user=None, category=None
    ) -> int:
        """Deactivate preferences in the given scope. Returns how many changed."""

        with tenant_database_unit_if_unbound(self.organization_id, using=current_tenant_db_alias()):
            query = AIPreference.objects.filter(organization=self.organization, is_active=True)

            if sequence_id:
                query = query.filter(sequence_id=sequence_id)
            if user:
                query = query.filter(user=user)
            if category:
                query = query.filter(category=category)

            count = query.update(is_active=False, updated_at=timezone.now())

        logger.info("Reset %s preferences for %s", count, self.organization_id)
        return count

    @property
    def organization_id(self):
        return getattr(self.organization, "id", self.organization)
