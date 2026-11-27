"""Read-only application presentation using the existing Pipeline projection."""
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from applications.models import Application
from core.services import load_applications

from .query_state import PipelineQuery
from .views import _activity_labels, _owned_workspace, _shell
from .document_query import DocumentQuery
from .document_views import _documents, _metadata


@login_required
@require_safe
@never_cache
def detail(request, workspace_id, application_id):
    workspace = _owned_workspace(request, workspace_id)
    queryset = Application.objects.live().filter(workspace=workspace, section="applications")
    state = PipelineQuery.parse(request.GET, allow_browse=True)
    context = _shell(request, workspace, state.origin or "pipeline")
    try:
        application = get_object_or_404(queryset, pk=application_id)
        rows = load_applications(queryset.filter(pk=application.pk))
        if not rows:  # The record may have moved to Trash since the first read.
            raise Http404
    except Http404:
        # Missing, trashed and foreign records have the same non-disclosing state.
        application = None
        state = state.updated(selected=None)
    else:
        row = rows[0]
        _activity_labels(row)
        row["history"] = list(application.status_history.order_by("-changed_at", "-id"))
        application = row
        # The authorized route identifies this record, never a supplied selection.
        state = state.updated(selected=application["id"])

    pipeline = reverse("web:pipeline", args=[workspace.pk])
    attention = state.origin == 'attention'
    browse = state.origin == 'browse'
    return_url = reverse('web:browse' if browse else 'web:attention', args=[workspace.pk]) if state.origin else pipeline
    context.update(
        application_detail=True,
        attention_context=attention,
        browse_context=browse,
        return_context_label='Browse by Section' if browse else 'Follow-ups' if attention else 'Applications',
        application=application,
        query_state=state,
        return_href=return_url + (state.for_browse().url() if browse else state.url(selected=None) if attention else state.url()),
        return_label='Back to Browse' if browse else 'Back to follow-ups' if attention else "Back to Kanban" if state.view == "kanban" else "Back to applications",
        list_href=pipeline + state.for_pipeline().url(view="list"),
        kanban_href=pipeline + state.for_pipeline().url(view="kanban"),
    )
    if application:
        document_state = DocumentQuery(archived=True)
        context['application_documents'] = [_metadata(doc, workspace, document_state) for doc in
            _documents(workspace, document_state).filter(application_id=application['id'])]
        if not settings.JTH_GATEWAY:
            context['upload_href'] = reverse('web:document-upload', args=[workspace.pk, application['id']]) + state.url() + '&return_to=application'
    return render(request, "web/applications/detail.html", context, status=200 if application else 404)
