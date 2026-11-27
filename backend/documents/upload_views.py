"""Ordinary Django upload adapters. Native results never issue storage URLs."""
import time
from django.shortcuts import get_object_or_404
from rest_framework.response import Response
from rest_framework.views import APIView
from core.workspace_scope import WorkspaceScopedMixin, scoped_duplicate_counts
from core.lifecycle import LifecycleContentionMixin
from .models import Document, UploadBatch
from .serializers import DocumentSerializer, DocumentUploadSerializer
from .upload_validation import UploadError
from . import upload_service as service


def location(workspace, batch_id):
    return f'/api/workspaces/{workspace.pk}/operations/uploads/{batch_id}/'


def accept_request(request, workspace, application_id, *, legacy=False):
    key = request.headers.get('Idempotency-Key')
    if not key:
        raise UploadError('upload_identity_required')
    items = request.data.lists() if hasattr(request.data, 'lists') else ((k, [v]) for k, v in request.data.items())
    if sum(len(str(k).encode()) + len(str(v).encode()) for k, values in items
           for v in values if not hasattr(v, 'read')) > 65536:
        raise UploadError('request_fields_limit', 413)
    serializer = DocumentUploadSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    deadline = time.monotonic() + 45
    result = service.accept_upload(actor=request.user, workspace=workspace, application_id=application_id,
                                   key=key, files=serializer.validated_data['files'])
    if legacy and result['state'] not in {'succeeded', 'cancelled', 'failed'} and result['phase'] != 'receiving' and time.monotonic() < deadline:
        result = service.advance_batch(actor=request.user, workspace=workspace, batch_id=result['id'], budget_seconds=min(20, deadline - time.monotonic()))
    headers = {'Location': location(workspace, result['id'])}
    if result['state'] in {'cancelled', 'failed'}:
        return Response({'code': 'upload_state_conflict', 'operation': result}, status=409, headers=headers)
    if result['phase'] == 'receiving':
        return Response({'code': 'upload_incomplete', 'operation': result}, status=503, headers=headers)
    if legacy:
        if result['state'] != 'succeeded':
            return Response({'code': 'upload_pending', 'operation': result}, status=503, headers=headers)
        ids = [e['document']['id'] for e in result['entries'] if e['document']]
        docs_by_id = {d.pk: d for d in Document.objects.filter(pk__in=ids, workspace=workspace, application_id=application_id)}
        docs = [docs_by_id[pk] for pk in ids if pk in docs_by_id]
        counts = scoped_duplicate_counts(workspace, [d.content_hash for d in docs])
        try:
            data = DocumentSerializer(docs, many=True, context={'duplicate_counts': counts}).data
        except Exception:
            return Response({'code': 'upload_result_unavailable', 'operation': result}, status=503, headers=headers)
        return Response({'ok': True, 'documents': data}, status=201, headers=headers)
    return Response(result, status=200 if result['state'] == 'succeeded' else 202, headers=headers)


class UploadExceptionMixin:
    def handle_exception(self, exc):
        if isinstance(exc, UploadError):
            return Response({'code': exc.upload_code, 'detail': 'Read upload status before retrying.'}, status=exc.status_code)
        return super().handle_exception(exc)


class UploadView(UploadExceptionMixin, LifecycleContentionMixin, WorkspaceScopedMixin, APIView):
    def post(self, request, workspace_id, application_id):
        return accept_request(request, self.get_workspace(), application_id)


class UploadOperationView(UploadExceptionMixin, LifecycleContentionMixin, WorkspaceScopedMixin, APIView):
    def get(self, request, workspace_id, batch_id=None):
        workspace = self.get_workspace()
        if batch_id:
            result = service.read_batch(actor=request.user, workspace=workspace, batch_id=batch_id)
        else:
            batches = UploadBatch.objects.filter(request_intent__actor=request.user,
                request_intent__workspace=workspace, application__workspace=workspace).order_by('-created_at')
            key = request.headers.get('Idempotency-Key')
            if key:
                batch = get_object_or_404(batches, request_intent__key=key)
                result = service.read_batch(actor=request.user, workspace=workspace, batch_id=batch.pk)
            else:
                application_id = request.query_params.get('application_id')
                if application_id is None or not application_id.isdecimal():
                    raise UploadError('application_scope_required')
                result = [service.read_batch(actor=request.user, workspace=workspace, batch_id=b.pk)
                          for b in batches.filter(application_id=application_id)[:20]]
        return Response(result)

    def post(self, request, workspace_id, batch_id, transition):
        fn = {'retry': service.retry_batch, 'cancel': service.cancel_batch}[transition]
        result = fn(actor=request.user, workspace=self.get_workspace(), batch_id=batch_id,
                    expected_revision=request.data.get('expected_revision'))
        return Response(result, status=202, headers={'Location': location(self.get_workspace(), batch_id)})
