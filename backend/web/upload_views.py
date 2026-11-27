"""Read-only native upload workspace. All mutations use committed upload APIs."""
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from applications.models import Application
from core.services import load_applications
from .document_query import DocumentQuery
from .document_views import _context, _documents, _metadata
from .query_state import PipelineQuery
from .views import _owned_workspace


def _ordinary():
    if settings.JTH_GATEWAY:
        raise Http404


@login_required
@require_safe
@never_cache
def choose(request, workspace_id):
    _ordinary()
    workspace = _owned_workspace(request, workspace_id)
    state = DocumentQuery.parse(request.GET)
    if request.GET.get('application_id'):
        values = request.GET.getlist('application_id')
        value = values[0] if len(values) == 1 else ''
        if not value.isascii() or not value.isdecimal() or len(value) > 19 or not 0 < int(value) <= 2**63-1:
            raise Http404
        application = get_object_or_404(Application.objects.live(), pk=int(value), workspace=workspace)
        return redirect(reverse('web:document-upload', args=[workspace.pk, application.pk]) + state.url())
    applications = Application.objects.live().filter(workspace=workspace).select_related('override').order_by('company', 'role_label', 'pk')
    choices = []
    for app in applications:
        if app.section == 'personal' and not state.personal:
            continue
        if app.section not in dict(Application.SECTION_CHOICES):
            continue
        archived = bool(getattr(getattr(app, 'override', None), 'archived', False))
        if archived and not state.archived:
            continue
        choices.append({'id': app.pk, 'label': (app.company or 'Company not provided') +
            (' — ' + app.role_label if app.role_label and app.role_label != '(root)' else ''),
            'section': app.get_section_display(), 'archived': archived})
    context = _context(request, workspace, state)
    context.update(upload_chooser=True, choices=choices, choose_href=reverse('web:document-upload-choose', args=[workspace.pk]))
    return render(request, 'web/documents/upload.html', context)


@login_required
@require_safe
@never_cache
def upload(request, workspace_id, application_id):
    _ordinary()
    workspace = _owned_workspace(request, workspace_id)
    application = Application.objects.live().filter(pk=application_id, workspace=workspace).first()
    state = DocumentQuery.parse(request.GET)
    context = _context(request, workspace, state)
    context.update(upload_page=True, upload_application=application)
    if application is None:
        return render(request, 'web/documents/upload.html', context, status=404)
    # Direct owned routes are authorized independently of discovery visibility.
    document_state = DocumentQuery(archived=True, personal=application.section == 'personal')
    documents = [_metadata(doc, workspace, document_state) for doc in
                 _documents(workspace, document_state).filter(application=application)]
    summary = load_applications(Application.objects.live().filter(workspace=workspace, pk=application.pk))
    if not summary:
        raise Http404
    if request.headers.get('Accept') == 'application/json':
        row = summary[0]
        return JsonResponse({'actor': str(request.user.pk), 'workspace': str(workspace.pk),
            'application': str(application.pk), 'status': row['effective_status'],
            'date_applied': row['date_applied'],
            'documents': [{key: doc[key] for key in ['id', 'filename', 'type_label', 'size', 'detail_href']} for doc in documents]})
    review = reverse('web:documents', args=[workspace.pk]) + document_state.url()
    if request.GET.get('return_to') == 'application' and application.section == 'applications':
        review = reverse('web:application-detail', args=[workspace.pk, application.pk]) + PipelineQuery.parse(request.GET, allow_browse=True).url()
    context.update(upload_documents=documents, review_href=review, upload_summary=summary[0],
        upload_config={'actor': str(request.user.pk), 'workspace': str(workspace.pk),
            'application': str(application.pk), 'available': all(0 < pk <= 2**53-1 for pk in [request.user.pk, workspace.pk, application.pk]),
            'review_href': review, 'library_href': reverse('web:documents', args=[workspace.pk]) + document_state.url(),
            'page_path': request.path})
    return render(request, 'web/documents/upload.html', context)
