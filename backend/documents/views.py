"""Document workflows. Native categories live in category_views/category_services."""
from __future__ import annotations

from django.db import transaction
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from core.workspace_scope import WorkspaceScopedMixin, scoped_duplicate_counts

from .models import Document
from .serializers import DocumentSerializer
from .services import correct_document_classification, rename_document
from core.lifecycle import LifecycleContentionMixin

class DocumentViewSet(LifecycleContentionMixin, WorkspaceScopedMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Metadata / rename / override for a single Document, all reached
    by its real id (see serializers.py's module docstring on why this
    drops the original's relpath identity). No list route here --
    listing is always scoped to one application, so it lives on
    ApplicationViewSet.documents (applications/views.py) instead of
    needing a redundant workspace-wide list here too.
    """

    serializer_class = DocumentSerializer

    def get_queryset(self):
        return Document.objects.filter(workspace=self.get_workspace(), application__workspace=self.get_workspace()).select_related(
            "override", "application"
        )

    def _serialize(self, document: Document) -> dict:
        counts = scoped_duplicate_counts(document.workspace, [document.content_hash])
        return DocumentSerializer(document, context={"duplicate_counts": counts}).data

    @action(detail=True, methods=["post"])
    def rename(self, request, pk=None, **kwargs):
        """Keep the legacy response, including the unchanged-name shortcut."""
        # Keep serialization inside the original response-wide transaction.
        # The shared service owns the Workspace gate for API and native callers.
        with transaction.atomic():
            result = rename_document(actor=request.user, workspace=self.get_workspace(),
                                     document_id=pk, data=request.data)
            if result.unchanged:
                return Response({"ok": True, "id": result.document.pk, "unchanged": True})
            return Response(self._serialize(result.document))

    @action(detail=True, methods=["post"])
    def override(self, request, pk=None, **kwargs):
        """The API still serializes a full Document even for a no-op correction."""
        with transaction.atomic():
            result = correct_document_classification(actor=request.user, workspace=self.get_workspace(),
                                                     document_id=pk, data=request.data)
            return Response(self._serialize(result.document))


class LegacyDocumentDeletionViewSet(viewsets.GenericViewSet):
    """Retired; never delete a retained row or storage object."""
    def delete(self, request, **kwargs):
        return Response({"code": "endpoint_retired", "detail": "Use workspace-scoped Trash."}, status=410)
