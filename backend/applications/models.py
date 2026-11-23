"""
applications models.

Phase 3 (see docs/DJANGO_MIGRATION_PLAN.md) -- consolidates the
`items` identity concept from _app/build_index.py (jobtracker.db, the
disposable index) with `item_overrides` and `status_history` from
_app/overrides_store.py (overrides.db, the durable store).

The old app's item_key (a string: "section|company|role_label|
source_relpath") was the join key across item_overrides, status_
history, account_matches, thread_identifiers, and job_postings.
applied_item_key. Application.id replaces it everywhere: every table
that used to carry a loosely-matched item_key string now carries a
real ForeignKey(Application), giving referential integrity and
cascade deletes the old string-keyed joins never had.

Automatic fields are maintained by applications.derivation after explicit
eligible-evidence mutations. Historical rows remain pending until individually
reconciled; no model signal or migration backfills their business state.
"""
import uuid

from core.lifecycle_models import RetainedLifecycle
from django.core.exceptions import ValidationError
from django.db import models, router, transaction

from accounts.models import Workspace


class Application(RetainedLifecycle):
    """One tracked item -- an application, a credential, a network
    contact, etc. Replaces a jobtracker.db `items` row plus its
    item_key. Everything else in this app (and in email_sync/
    postings) hangs off this via FK instead of a string join.
    """

    SECTION_CHOICES = [
        ("applications", "Applications"),
        ("credentials", "Credentials"),
        ("network", "Network"),
        ("resume_library", "Resume library"),
        ("leads", "Leads"),
        ("personal", "Personal"),
        ("compliance", "Compliance"),
        ("misc", "Misc"),
    ]

    STATUS_CHOICES = [
        ("applied", "Applied"),
        ("interviewing", "Interviewing"),
        ("rejected", "Rejected"),
        ("drafted", "Drafted"),
        ("unknown", "Unknown"),
        ("n/a", "N/A"),
    ]

    workspace = models.ForeignKey(
        Workspace, on_delete=models.PROTECT, related_name="applications"
    )
    portable_id = models.UUIDField(default=uuid.uuid4, editable=False)
    category_revision = models.PositiveBigIntegerField(default=0, editable=False)
    edit_revision = models.PositiveBigIntegerField(default=0, editable=False)
    section = models.CharField(max_length=32, choices=SECTION_CHOICES)
    company = models.CharField(max_length=255)
    role_label = models.CharField(max_length=255)
    # Transitional provenance only; never used to allocate or identify attempts.
    source_relpath = models.CharField(max_length=1024, blank=True, default="")
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default="unknown"
    )
    last_activity = models.DateTimeField(null=True, blank=True)
    first_activity = models.DateTimeField(null=True, blank=True)
    # Date-only bounds never masquerade as midnight instants. Empty provenance
    # on existing rows means historical semantics have not been reconciled.
    first_activity_date = models.DateField(null=True, blank=True, editable=False)
    last_activity_date = models.DateField(null=True, blank=True, editable=False)
    activity_provenance = models.JSONField(default=dict, editable=False)
    automatic_date_applied = models.DateField(null=True, blank=True, editable=False)
    date_candidate = models.JSONField(default=dict, editable=False)
    derivation_version = models.CharField(max_length=16, blank=True, editable=False)
    derivation_fingerprint = models.CharField(max_length=64, blank=True, editable=False)
    derived_at = models.DateTimeField(null=True, editable=False)
    derivation_state = models.CharField(max_length=24, default="pending", editable=False,
        choices=[(s, s) for s in ("pending", "current", "incomplete", "needs_reconciliation")])
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(first_activity__isnull=True) | models.Q(first_activity_date__isnull=True),
                                   name="application_first_one_precision"),
            models.CheckConstraint(condition=models.Q(last_activity__isnull=True) | models.Q(last_activity_date__isnull=True),
                                   name="application_last_one_precision"),
            models.UniqueConstraint(
                fields=["workspace", "portable_id"],
                name="unique_application_portable_id_per_workspace",
            )
        ]
        indexes = [
            models.Index(fields=["workspace", "section"], name="app_workspace_section_idx")
        ]

    def save(self, *args, **kwargs):
        from .editing import APPLICATION_EDIT_FIELDS, advance_revision, edit_state, locked_application
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            original = locked_application(self.pk, using) if self.pk else None
            if original:
                if original.portable_id != self.portable_id or original.workspace_id != self.workspace_id:
                    raise ValidationError("Application identity and workspace are immutable.")
                names = tuple(n for n in APPLICATION_EDIT_FIELDS
                              if kwargs.get("update_fields") is None or n in kwargs["update_fields"])
                self.edit_revision = original.edit_revision
                if edit_state(self, type(self), names) != edit_state(original, type(self), names):
                    self.edit_revision = advance_revision(original, using)
                    if kwargs.get("update_fields") is not None:
                        kwargs["update_fields"] = set(kwargs["update_fields"]) | {"edit_revision"}
            else:
                self.edit_revision = 0
            return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.company} / {self.role_label}"


class Override(models.Model):
    """User-entered corrections layered on top of an Application's
    auto-detected fields. One-to-one, mirroring item_overrides'
    `item_key TEXT PRIMARY KEY` design -- at most one override row per
    Application, created lazily on first save the same way the old
    store did.
    """

    DATE_APPLIED_SOURCE_CHOICES = [
        ("confirmation", "Confirmation"),
        ("posting", "Posting"),
    ]

    application = models.OneToOneField(
        Application,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="override",
    )
    manual_status = models.CharField(max_length=16, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    date_applied = models.DateField(blank=True, null=True)
    date_applied_mode = models.CharField(max_length=24, default="automatic",
        choices=[(s, s) for s in ("automatic", "manual", "legacy_preserved", "suppressed")])
    # How date_applied got its value -- "confirmation"/"posting" when
    # accepted from a detected-date suggestion, NULL when typed
    # manually. Display-only provenance; cleared whenever date_applied
    # is set without this field also being sent (mirrors api.py's
    # save_override behavior).
    date_applied_source = models.CharField(
        max_length=16, choices=DATE_APPLIED_SOURCE_CHOICES, blank=True, null=True
    )
    next_action = models.CharField(max_length=255, blank=True, null=True)
    next_action_date = models.DateField(blank=True, null=True)
    archived = models.BooleanField(default=False)
    snoozed_until = models.DateField(blank=True, null=True)
    # "Reset activity clock" -- takes priority over date_applied/
    # last_activity for the staleness countdown, without rewriting
    # date_applied itself.
    activity_override = models.DateField(blank=True, null=True)

    def save(self, *args, **kwargs):
        from .editing import OVERRIDE_EDIT_FIELDS, advance_revision, edit_state, locked_application
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            application = locked_application(self.application_id, using)
            original = type(self).objects.using(using).filter(pk=self.pk).first()
            names = tuple(n for n in OVERRIDE_EDIT_FIELDS
                          if kwargs.get("update_fields") is None or n in kwargs["update_fields"])
            changed = edit_state(self, type(self), names) != edit_state(original, type(self), names)
            result = super().save(*args, **kwargs)
            if application and changed:
                advance_revision(application, using)
            return result

    def delete(self, *args, **kwargs):
        from .editing import OVERRIDE_EDIT_FIELDS, advance_revision, edit_state, locked_application
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            application = locked_application(self.application_id, using)
            original = type(self).objects.using(using).filter(pk=self.pk).first()
            changed = edit_state(original, type(self), OVERRIDE_EDIT_FIELDS) != edit_state(None, type(self), OVERRIDE_EDIT_FIELDS)
            result = super().delete(*args, **kwargs)
            if application and changed:
                advance_revision(application, using)
            return result

    def __str__(self) -> str:
        return f"Override for {self.application}"


class StatusHistory(models.Model):
    """Append-only log of effective-status transitions for an
    Application. Rows are only ever inserted, never updated -- see
    the source file's append_status_history no-op-on-repeat-save
    behavior, which still applies at the service-layer, not here.
    """

    application = models.ForeignKey(
        Application, on_delete=models.CASCADE, related_name="status_history"
    )
    status = models.CharField(max_length=16)
    changed_at = models.DateTimeField()
    source = models.CharField(max_length=32, default="manual")

    class Meta:
        verbose_name_plural = "status histories"
        indexes = [
            models.Index(fields=["application", "changed_at"], name="applications_app_changed_idx")
        ]

    def __str__(self) -> str:
        return f"{self.application} -> {self.status} ({self.changed_at})"


class CompanyAlias(models.Model):
    """Maps a raw company/folder name to the canonical display name
    it should be grouped under. Workspace-scoped equivalent of
    company_aliases (`alias TEXT PRIMARY KEY`).
    """

    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="company_aliases"
    )
    alias = models.CharField(max_length=255)
    canonical = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "alias"], name="unique_company_alias_per_workspace"
            )
        ]
        verbose_name_plural = "company aliases"

    def __str__(self) -> str:
        return f"{self.alias} -> {self.canonical}"


class ApplicationMessage(models.Model):
    """Immutable manual link; message_relationships.attach_message owns writes.

    Application owns this relationship, never the retained source. QuerySet/raw
    SQL are privileged maintenance surfaces, as for retained evidence itself.
    """
    class Origin(models.TextChoices):
        MANUAL = "manual", "Explicit manual attachment"

    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    application = models.ForeignKey(Application, on_delete=models.PROTECT, related_name="message_relationships")
    retained_message = models.ForeignKey("email_sync.RetainedMessage", on_delete=models.PROTECT,
                                        related_name="application_relationships")
    portable_id = models.UUIDField(default=uuid.uuid4, editable=False)
    origin = models.CharField(max_length=16, choices=Origin.choices, default=Origin.MANUAL, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["application", "retained_message"], name="application_message_pair"),
            models.UniqueConstraint(fields=["workspace", "portable_id"], name="application_message_portable"),
            models.CheckConstraint(condition=models.Q(origin="manual"), name="application_message_origin"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding or (self.pk and type(self).objects.filter(pk=self.pk).exists()):
            raise ValidationError("Application message relationships are immutable.")
        if (self.application.workspace_id != self.workspace_id
                or self.retained_message.workspace_id != self.workspace_id
                or self.retained_message.mailbox.workspace_id != self.workspace_id):
            raise ValidationError("Application message workspace mismatch.")
        if self.origin != self.Origin.MANUAL:
            raise ValidationError("Unknown Application message origin.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Application message deletion is not implemented.")


class ReviewProvenance(models.Model):
    """Ordinary writes are insert-only; queryset/raw SQL are maintenance surfaces."""
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding or (self.pk and type(self).objects.filter(pk=self.pk).exists()):
            raise ValidationError("Application review provenance is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Application review deletion is not implemented.")


class RetainedApplicationReview(ReviewProvenance):
    """One Application-association review per source; no user decision state."""
    class Classification(models.TextChoices):
        MATCH = "match", "Single candidate"
        AMBIGUOUS = "ambiguous", "Multiple candidates"
        APPLICATION = "application", "No candidate"

    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    retained_message = models.OneToOneField("email_sync.RetainedMessage", on_delete=models.PROTECT,
                                           related_name="application_review")
    portable_id = models.UUIDField(default=uuid.uuid4, editable=False)
    originating_observation = models.ForeignKey("email_sync.RetainedObservation", on_delete=models.PROTECT)
    initial_classification = models.CharField(max_length=16, choices=Classification.choices, editable=False)
    snapshot_version = models.PositiveSmallIntegerField(default=1, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "portable_id"], name="application_review_portable"),
            models.CheckConstraint(condition=models.Q(initial_classification__in=["match", "ambiguous", "application"]),
                                   name="application_review_class"),
        ]

    def save(self, *args, **kwargs):
        observation = self.originating_observation
        if (self.retained_message.workspace_id != self.workspace_id
                or self.retained_message.mailbox.workspace_id != self.workspace_id
                or observation.workspace_id != self.workspace_id
                or observation.key.workspace_id != self.workspace_id
                or observation.message_id != self.retained_message_id
                or observation.mailbox_id != self.retained_message.mailbox_id):
            raise ValidationError("Application review workspace/source mismatch.")
        if self.initial_classification not in self.Classification.values:
            raise ValidationError("Unknown Application review classification.")
        return super().save(*args, **kwargs)


class RetainedApplicationReviewCandidate(ReviewProvenance):
    """Suggestion identity survives target removal; never a relationship or owner."""
    review = models.ForeignKey(RetainedApplicationReview, on_delete=models.PROTECT, related_name="candidates")
    application = models.ForeignKey(Application, null=True, on_delete=models.SET_NULL,
                                    related_name="retained_review_candidates")
    application_portable_id = models.UUIDField(editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["review", "application_portable_id"],
                                              name="application_review_candidate")]

    def save(self, *args, **kwargs):
        if self.application_id is not None and (
                self.application.workspace_id != self.review.workspace_id
                or self.application.portable_id != self.application_portable_id):
            raise ValidationError("Application candidate workspace/identity mismatch.")
        return super().save(*args, **kwargs)


class RetainedApplicationReviewDisposition(models.Model):
    """Mutable whole-review state; retained_reviews.set_review_dismissal owns writes.

    No ordinary reparenting/deletion or admin mutation. QuerySet/bulk/raw SQL
    remain privileged maintenance surfaces, as for review provenance itself.
    """
    review = models.OneToOneField(RetainedApplicationReview, primary_key=True,
        related_name="disposition", on_delete=models.PROTECT)
    dismissed_at = models.DateTimeField(null=True, blank=True, default=None, editable=False)
    revision = models.PositiveBigIntegerField(default=0, editable=False)

    def save(self, *args, **kwargs):
        if not self._state.adding and self.pk != self._loaded_review_id:
            raise ValidationError("Review disposition identity is immutable.")
        result = super().save(*args, **kwargs)
        self._loaded_review_id = self.pk
        return result

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded_review_id = instance.pk
        return instance

    def delete(self, *args, **kwargs):
        raise ValidationError("Review disposition deletion is not implemented.")


class RetainedReviewCreationResult(ReviewProvenance):
    """Immutable successful creation provenance, not disposition or replay authority."""
    review = models.ForeignKey(RetainedApplicationReview, on_delete=models.PROTECT,
                               related_name="creation_results")
    request_intent = models.OneToOneField("core.ApplicationRequestIntent", on_delete=models.PROTECT,
                                         related_name="review_creation_result")
    candidate = models.ForeignKey(RetainedApplicationReviewCandidate, null=True, blank=True,
                                  on_delete=models.PROTECT)
    application_message = models.OneToOneField(ApplicationMessage, on_delete=models.PROTECT,
                                              related_name="review_creation_result")
    created_at = models.DateTimeField(auto_now_add=True)
    snapshot_version = models.PositiveSmallIntegerField(default=1, editable=False)
    input_snapshot = models.JSONField(editable=False)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(snapshot_version=1),
                                              name="review_creation_snapshot_version")]

    def save(self, *args, **kwargs):
        from .serializers import ReviewCreateSerializer
        snapshot = self.input_snapshot
        serializer = ReviewCreateSerializer(data=snapshot)
        if (not isinstance(snapshot, dict) or set(snapshot) - set(serializer.fields)
                or not serializer.is_valid() or dict(serializer.validated_data) != snapshot
                or self.snapshot_version != 1):
            raise ValidationError("Invalid review creation input snapshot.")
        review, intent, link = self.review, self.request_intent, self.application_message
        if (intent.kind != "review_create" or intent.workspace_id != review.workspace_id
                or link.workspace_id != review.workspace_id
                or link.application.workspace_id != review.workspace_id
                or link.retained_message_id != review.retained_message_id
                or link.retained_message.workspace_id != review.workspace_id
                or link.retained_message.mailbox.workspace_id != review.workspace_id
                or intent.application_id != link.application_id
                or intent.result_portable_id != link.application.portable_id
                or snapshot.get("candidate_id") != self.candidate_id
                or (self.candidate_id and self.candidate.review_id != review.pk)):
            raise ValidationError("Review creation result identity/scope mismatch.")
        # Intent identity is populated in memory before insertion. Completion is
        # persisted last by the same transaction, never required before this insert.
        return super().save(*args, **kwargs)
