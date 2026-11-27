"""Durable private upload ledger. Imported by documents.models for registration."""
import uuid
from django.db import models


class UploadBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    request_intent = models.OneToOneField('core.ApplicationRequestIntent', on_delete=models.PROTECT)
    application = models.ForeignKey('applications.Application', on_delete=models.PROTECT)
    policy_version = models.PositiveIntegerField(default=1)
    state = models.CharField(max_length=24, default='awaiting_action')
    phase = models.CharField(max_length=24, default='receiving')
    revision = models.PositiveBigIntegerField(default=0)
    cancellation_requested = models.BooleanField(default=False)
    lease_owner = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    fence = models.PositiveBigIntegerField(default=0)
    heartbeat_at = models.DateTimeField(null=True)
    next_action_at = models.DateTimeField(null=True, db_index=True)
    retry_count = models.PositiveIntegerField(default=0)
    receiving_expires_at = models.DateTimeField()
    published_at = models.DateTimeField(null=True)
    prepared_facts = models.JSONField(default=dict)
    source_fingerprint = models.CharField(max_length=64, blank=True)
    cleanup_state = models.CharField(max_length=24, default='none')
    error_code = models.CharField(max_length=48, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['state', 'next_action_at'], name='upload_due_idx')]


class UploadEntry(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    batch = models.ForeignKey(UploadBatch, on_delete=models.PROTECT, related_name='entries')
    ordinal = models.PositiveIntegerField()
    filename = models.CharField(max_length=255)
    ext = models.CharField(max_length=16)
    size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default='missing')
    first_received_at = models.DateTimeField()
    selected_attempt = models.ForeignKey('UploadAttempt', null=True, on_delete=models.PROTECT, related_name='+')
    document = models.OneToOneField('documents.Document', null=True, on_delete=models.SET_NULL)
    result_id = models.PositiveBigIntegerField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['batch', 'ordinal'], name='upload_entry_ordinal')]


class UploadAttempt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entry = models.ForeignKey(UploadEntry, on_delete=models.PROTECT, related_name='attempts')
    generation = models.PositiveIntegerField()
    object_key = models.CharField(max_length=100, unique=True)
    temporary_key = models.CharField(max_length=110, unique=True)
    size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    fence = models.PositiveBigIntegerField()
    state = models.CharField(max_length=24, default='writing')
    receipt = models.JSONField(default=dict)
    cleanup_count = models.PositiveIntegerField(default=0)
    cleanup_state = models.CharField(max_length=24, default='none')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['entry', 'generation'], name='upload_attempt_generation')]
