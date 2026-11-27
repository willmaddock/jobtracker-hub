"""Bounded recovery using existing Celery/Beat, never broker-result authority."""
from celery import shared_task
from .upload_service import reconcile_due_uploads


@shared_task(name='documents.tasks.reconcile_document_uploads', ignore_result=True)
def reconcile_document_uploads():
    return reconcile_due_uploads(limit=20)
