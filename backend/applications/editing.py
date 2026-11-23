"""Shared edit-state maintenance and atomic preconditions, not authorization.

Callers still own authentication, workspace ownership and lifecycle checks.
Model saves participate so admin and derivation cannot miss invalidation.
Raw SQL/QuerySet.update of business fields is not a supported writer.
"""
from django.db import connections
from django.db.models import F
from rest_framework.exceptions import APIException, ValidationError

UNVERSIONED = object()
APPLICATION_EDIT_FIELDS = (
    "company", "role_label", "section", "status", "automatic_date_applied",
    "first_activity", "last_activity", "first_activity_date", "last_activity_date",
    "activity_provenance", "date_candidate", "derivation_state",
)
OVERRIDE_EDIT_FIELDS = (
    "manual_status", "notes", "date_applied", "date_applied_mode", "date_applied_source",
    "next_action", "next_action_date", "archived", "snoozed_until", "activity_override",
)


class StaleEdit(APIException):
    status_code = 409
    default_code = "stale_revision"
    default_detail = "The application changed. Reload its current values before editing again."


def validate_revision(value):
    if type(value) is not int or not 0 <= value < 2**63 - 1:
        raise ValidationError({"expected_revision": "Supply a non-negative edit revision below the signed-bigint limit."})


def claim_revision(application_id, revision, using):
    """Conditional SQL update acquires the write lock without incrementing a no-op.

    PostgreSQL rechecks the predicate after a competing updater commits. SQLite
    callers take their write gate before reads; the condition is still enforced
    by SQL. The surrounding transaction retains this lock through the real write.
    """
    from .models import Application
    validate_revision(revision)
    if not Application.objects.using(using).filter(pk=application_id, edit_revision=revision).update(
            edit_revision=F("edit_revision")):
        raise StaleEdit()


def locked_application(application_id, using):
    from .models import Application
    rows = Application.objects.using(using).filter(pk=application_id)
    if connections[using].vendor == "sqlite":
        rows.update(edit_revision=F("edit_revision"))
    return rows.select_for_update().first()


def advance_revision(application, using):
    from .models import Application
    validate_revision(application.edit_revision)
    if not Application.objects.using(using).filter(pk=application.pk,
            edit_revision=application.edit_revision).update(edit_revision=F("edit_revision") + 1):
        raise StaleEdit()
    application.edit_revision += 1
    return application.edit_revision


def edit_state(instance, model, names):
    return tuple(model._meta.get_field(name).get_prep_value(
        getattr(instance, name) if instance is not None else model._meta.get_field(name).get_default())
        for name in names)


def edit_overrides(*, actor, workspace, application_id, fields, expected_revision):
    """Required-version entry point for the future native form; no fallback."""
    from .derivation import apply_overrides
    validate_revision(expected_revision)
    return apply_overrides(actor=actor, workspace=workspace, application_id=application_id,
                           fields=fields, expected_revision=expected_revision)
