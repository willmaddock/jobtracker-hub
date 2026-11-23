"""applications serializers.

Phase 8 (docs/DJANGO_MIGRATION_PLAN.md) -- DRF shapes for the
"applications" section of the Phase 0 endpoint inventory, minus the
two document-heavy routes (GET .../documents, GET .../dossier) and the
upload route (POST .../documents) -- those move together into the
Documents slice, since they need Document/DocumentOverride wiring
this module has no reason to duplicate.

The actual field-diffing rules for override/bulk-override live in
applications/services.py (ported unchanged in Phase 5, written
specifically to take a plain fields_set/values pair from whatever
framework sits on top of it) -- these serializers exist only to turn
request bodies into that fields_set/values shape, not to reimplement
any of the override logic themselves.
"""
from __future__ import annotations

from rest_framework import serializers

from .models import Application, Override


class OverrideSerializer(serializers.ModelSerializer):
    class Meta:
        model = Override
        fields = [
            "manual_status", "notes", "date_applied", "date_applied_source",
            "next_action", "next_action_date", "archived", "snoozed_until",
            "activity_override", "date_applied_mode",
        ]
        read_only_fields = fields


class ApplicationSerializer(serializers.ModelSerializer):
    category_id = serializers.SerializerMethodField()
    override = OverrideSerializer(read_only=True)
    effective_status = serializers.SerializerMethodField()
    effective_date_applied = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields = [
            "id", "portable_id", "workspace", "section", "company", "role_label", "source_relpath", "edit_revision",
            "status", "effective_status", "last_activity", "first_activity",
            "first_activity_date", "last_activity_date", "activity_provenance",
            "automatic_date_applied", "effective_date_applied", "date_candidate",
            "derivation_state", "derivation_version", "derivation_fingerprint", "derived_at",
            "created_at", "override", "category_id", "category_revision",
            "is_trashed", "trashed_at", "effective_trashed", "lifecycle_revision",
        ]
        read_only_fields = fields

    def get_effective_date_applied(self, obj):
        from .derivation import effective_date
        return effective_date(obj)

    def get_category_id(self, obj):
        membership = getattr(obj, "category_membership", None)
        if membership and membership.category.workspace_id == obj.workspace_id:
            return membership.category_id
        return None

    def get_effective_status(self, obj) -> str:
        override = getattr(obj, "override", None)
        if override is not None and override.manual_status:
            return override.manual_status
        return obj.status


class ApplicationCreateSerializer(serializers.ModelSerializer):
    """POST /api/applications body. `status`, if given, is written as
    an Override.manual_status once the Application exists -- it's not
    a real Application field, same as the original's Form(...)
    `status` parameter (see _app/api.py's create_application).

    `section` defaults to "applications" (a real job application) but
    accepts any of Application.SECTION_CHOICES -- this is also how a
    category now comes into being (see documents/views.py's module
    docstring): there's no separate "create category" call anymore,
    just an item created with a non-default section.
    """

    status = serializers.CharField(required=False, allow_blank=True, default="")
    category_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)

    class Meta:
        model = Application
        fields = ["company", "role_label", "status", "section", "category_id"]
        extra_kwargs = {
            "role_label": {"required": False, "allow_blank": True, "default": ""},
            "section": {"required": False, "default": "applications"},
        }

class ImmutableIdentityInput(serializers.Serializer):
    def validate(self, attrs):
        forbidden = {"portable_id", "source_relpath", "id", "category_id", "category_revision"} & set(self.initial_data)
        if forbidden:
            raise serializers.ValidationError({field: "Application identity is read-only." for field in forbidden})
        return super().validate(attrs)


class EditRevisionField(serializers.IntegerField):
    def __init__(self, **kwargs):
        super().__init__(min_value=0, max_value=2**63-2, **kwargs)

    def to_internal_value(self, data):
        if isinstance(data, bool):
            raise serializers.ValidationError("Expected an integer revision, not a boolean.")
        return super().to_internal_value(data)


class OverrideWriteSerializer(ImmutableIdentityInput):
    """POST /api/applications/{id}/override body. Every field left
    deliberately without a `default=` (reset_status is the one
    exception) so a field the caller didn't send is simply absent from
    validated_data -- that absence is exactly the `fields_set`
    semantics compute_override_fields() (applications/services.py)
    needs to tell "not sent" apart from "sent as null/blank".
    """

    expected_revision = EditRevisionField(required=False)
    manual_status = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    reset_status = serializers.BooleanField(required=False, default=False)
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    reset_date_applied = serializers.BooleanField(required=False)
    date_applied = serializers.DateField(required=False, allow_null=True)
    date_applied_source = serializers.ChoiceField(
        choices=Override.DATE_APPLIED_SOURCE_CHOICES, required=False, allow_null=True,
    )
    next_action = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    next_action_date = serializers.DateField(required=False, allow_null=True)
    archived = serializers.BooleanField(required=False, allow_null=True)
    snoozed_until = serializers.DateField(required=False, allow_null=True)
    activity_override = serializers.DateField(required=False, allow_null=True)


class BulkOverrideWriteSerializer(ImmutableIdentityInput):
    """POST /api/applications/bulk-override body -- deliberately a
    smaller field set than OverrideWriteSerializer above, mirroring
    compute_bulk_override_fields()'s own smaller set (no notes,
    date_applied, or date_applied_source for a bulk action).
    """

    item_ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=False, max_length=1000)
    expected_revisions = serializers.DictField(
        child=EditRevisionField(), required=False)
    manual_status = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    reset_status = serializers.BooleanField(required=False, default=False)
    archived = serializers.BooleanField(required=False, allow_null=True)
    snoozed_until = serializers.DateField(required=False, allow_null=True)
    next_action = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    next_action_date = serializers.DateField(required=False, allow_null=True)
    activity_override = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "expected_revision" in self.initial_data:
            raise serializers.ValidationError({"expected_revision": "Use expected_revisions keyed by application ID for bulk edits."})
        if "expected_revisions" in attrs and set(attrs["expected_revisions"]) != {str(pk) for pk in attrs["item_ids"]}:
            raise serializers.ValidationError({"expected_revisions": "Supply exactly one revision for each selected application ID."})
        return attrs


class BulkDeleteSerializer(serializers.Serializer):
    item_ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)


class StrictCreationText(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class StrictCreationIdentity(serializers.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int or not 0 < data <= 9223372036854775807:
            self.fail("invalid")
        return data


class ReviewCreateSerializer(serializers.Serializer):
    """Explicit semantic input only; no candidate defaults or inferred status."""
    company = StrictCreationText(max_length=255)
    role_label = StrictCreationText(required=False, allow_blank=True, max_length=255)
    status = StrictCreationText(required=False, allow_blank=True, max_length=16)
    category_id = StrictCreationIdentity(required=False, allow_null=True)
    candidate_id = StrictCreationIdentity(required=False, allow_null=True)

    def validate_status(self, value):
        if value and value not in dict(Application.STATUS_CHOICES):
            raise serializers.ValidationError("Unknown status.")
        return value
