"""Serializers for Context Profiles."""

from rest_framework import serializers

from .models import ContextProfile, default_launch_requirements
from .launch_contracts import (
    ContextProfileWriteAdmissionError,
    collaborative_authoring_enabled,
    launch_schema_version,
    parse_launch_contract,
    require_profile_write_admission,
)
from .provisioning import context_profile_write_unit, require_default_transfer_admission
from .selectors import (
    ContextProfileSelectionError,
    normalize_conflict_policy,
    normalize_dimension_filters,
    normalize_knowledge_context_contract,
    normalize_source_rules,
)


class ContextProfileSelectionSerializer(serializers.Serializer):
    """Safe, read-only projection used by Sequence Builder profile selection."""

    id = serializers.UUIDField(read_only=True)
    slug = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    profile_type = serializers.CharField(read_only=True)
    is_active = serializers.BooleanField(read_only=True)
    outbound_eligible = serializers.SerializerMethodField()
    contract_revision = serializers.IntegerField(source="contract_version", read_only=True)

    def get_outbound_eligible(self, obj):
        return bool(getattr(obj, "is_active", False))


class ContextProfileSerializer(serializers.ModelSerializer):
    """Serializer for org-scoped agent context profiles."""

    class Meta:
        model = ContextProfile
        fields = [
            "id",
            "organization",
            "name",
            "slug",
            "description",
            "profile_type",
            "applies_to_surfaces",
            "applies_to_engines",
            "launch_requirements",
            "contract_version",
            "dimension_filters",
            "source_rules",
            "conflict_policy",
            "instructions",
            "constraints",
            "source_overrides",
            "metadata",
            "is_default",
            "is_active",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
            "contract_version",
        ]

    @staticmethod
    def _admit(stored, attrs):
        stored_policy = stored.launch_requirements if stored is not None else None
        effective = attrs.get(
            "launch_requirements",
            stored_policy if stored is not None else default_launch_requirements(),
        )
        try:
            require_profile_write_admission(
                stored_schema_version=launch_schema_version(stored_policy),
                effective_schema_version=launch_schema_version(effective),
                authoring_enabled=collaborative_authoring_enabled(),
            )
        except ContextProfileWriteAdmissionError as exc:
            raise serializers.ValidationError({"launch_requirements": exc.reason_code}) from exc

    def validate(self, attrs):
        attrs = super().validate(attrs)
        self._admit(self.instance, attrs)
        return attrs

    def create(self, validated_data):
        organization = validated_data["organization"]
        with context_profile_write_unit(organization_id=organization.pk) as using:
            self._admit(None, validated_data)
            if validated_data.get("is_default", False):
                self._admit_default_transfer(organization.pk, using)
            return super().create(validated_data)

    def update(self, instance, validated_data):
        with context_profile_write_unit(organization_id=instance.organization_id) as using:
            # Refresh only authority, not the caller's optimistic edit snapshot.
            stored = (
                ContextProfile._base_manager.using(using)
                .select_for_update()
                .get(
                    pk=instance.pk,
                    organization_id=instance.organization_id,
                )
            )
            self._admit(stored, validated_data)
            if validated_data.get("is_default", instance.is_default):
                self._admit_default_transfer(instance.organization_id, using)
            return super().update(instance, validated_data)

    @staticmethod
    def _admit_default_transfer(organization_id, using):
        try:
            require_default_transfer_admission(organization_id=organization_id, using=using)
        except ContextProfileWriteAdmissionError as exc:
            raise serializers.ValidationError({"is_default": exc.reason_code}) from exc

    @staticmethod
    def _validate_binding_list(value, *, label):
        if value in (None, ""):
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError(f"{label} must be a list.")
        if len(value) > 100:
            raise serializers.ValidationError(f"{label} can contain at most 100 entries.")
        normalized = []
        for item in value:
            if not isinstance(item, str):
                raise serializers.ValidationError(f"{label} entries must be strings.")
            key = item.strip()
            if not key:
                continue
            if len(key) > 80:
                raise serializers.ValidationError(f"{label} names must be 80 characters or fewer.")
            if key not in normalized:
                normalized.append(key)
        return normalized

    def validate_applies_to_surfaces(self, value):
        return self._validate_binding_list(value, label="Surfaces")

    def validate_applies_to_engines(self, value):
        return self._validate_binding_list(value, label="Engines")

    def validate_launch_requirements(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Launch requirements must be an object.")
        allowed = {
            "schema_version",
            "required_context_source_keys",
            "knowledge_context",
        }
        if value.get("schema_version") == "context-profile-launch.v3":
            try:
                return parse_launch_contract(value).model_dump()
            except ContextProfileSelectionError as exc:
                raise serializers.ValidationError(
                    "Launch requirements must use the closed v3 schema."
                ) from exc
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise serializers.ValidationError(
                f"Unknown launch requirement keys: {', '.join(unknown)}."
            )
        if value.get("schema_version") != "context-profile-launch.v2":
            raise serializers.ValidationError("schema_version must be context-profile-launch.v2.")
        source_keys = self._validate_binding_list(
            value.get("required_context_source_keys", []),
            label="Context source keys",
        )
        try:
            knowledge_context = normalize_knowledge_context_contract(value.get("knowledge_context"))
        except ContextProfileSelectionError as exc:
            raise serializers.ValidationError(
                "knowledge_context must be a closed accepted-only v1 platform-service binding."
            ) from exc
        normalized = {
            "schema_version": value["schema_version"],
            "required_context_source_keys": source_keys,
            "knowledge_context": knowledge_context,
        }
        return parse_launch_contract(normalized).model_dump()

    @staticmethod
    def _validate_lens_part(value, *, normalizer, label):
        try:
            return normalizer(value)
        except ContextProfileSelectionError as exc:
            raise serializers.ValidationError(
                f"{label} must use the closed Context Profile lens schema."
            ) from exc

    def validate_dimension_filters(self, value):
        return self._validate_lens_part(
            value,
            normalizer=normalize_dimension_filters,
            label="Dimension filters",
        )

    def validate_source_rules(self, value):
        return self._validate_lens_part(
            value,
            normalizer=normalize_source_rules,
            label="Source rules",
        )

    def validate_conflict_policy(self, value):
        return self._validate_lens_part(
            value,
            normalizer=normalize_conflict_policy,
            label="Conflict policy",
        )

    def validate_constraints(self, value):
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError("Constraints must be an object.")
        return value

    def validate_source_overrides(self, value):
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError("Source overrides must be an object.")
        return value

    def validate_metadata(self, value):
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError("Metadata must be an object.")
        return value
