"""Read-only Document metadata. No FileField, storage or delivery serialization."""
import unicodedata
from django.conf import settings

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from applications.models import Application
from documents.models import Document
from documents.services import effective_doc_type

from .document_query import DocumentQuery
from .views import _owned_workspace, _shell


def _documents(workspace, state):
    # Same redundant ownership agreement as DocumentViewSet. live() excludes
    # both direct Document Trash and parent Application Trash. Category state
    # does not own or hide these records. Do not fetch the file column at all.
    rows = Document.objects.live().filter(workspace=workspace, application__workspace=workspace)
    if not state.personal:
        rows = rows.exclude(application__section='personal')
    return rows.select_related('override', 'application__override').only(
        'id', 'workspace_id', 'application_id', 'filename', 'doc_type', 'size', 'uploaded_at',
        'evidence_event_at', 'evidence_event_date', 'original_upload_at',
        'override__document_id', 'override__doc_type_override',
        'application__id', 'application__workspace_id', 'application__company',
        'application__role_label', 'application__section',
        'application__override__application_id', 'application__override__archived',
    ).order_by('doc_type', 'filename', 'pk')


def _display_filename(filename):
    # Filename is authorized metadata, never identity. Legacy path-like names
    # display only their final component; never derive a name from storage.
    name = filename.replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(c for c in name if not unicodedata.category(c).startswith('C')).strip()
    return name if name not in {'', '.', '..'} else 'Unnamed document'


def _metadata(document, workspace, state):
    application = document.application
    override = getattr(application, 'override', None)
    correction = getattr(document, 'override', None)
    kind = effective_doc_type(document)
    types = dict(Document.DOC_TYPE_CHOICES)
    label = application.company or 'Company not provided'
    if application.role_label and application.role_label != '(root)':
        label += ' — ' + application.role_label
    return {
        'id': document.pk, 'filename': _display_filename(document.filename),
        'type_key': kind if kind in types else '',
        'type_label': types.get(kind, 'Unrecognized classification'),
        'detected_type_label': types.get(document.doc_type, 'Unrecognized classification'),
        'classification_origin': 'Manual correction' if correction and correction.doc_type_override else 'Automatic classification',
        'size': document.size, 'uploaded_at': document.uploaded_at,
        'original_upload_at': document.original_upload_at,
        'evidence_event_at': document.evidence_event_at, 'evidence_event_date': document.evidence_event_date,
        'application_label': label,
        'section_label': dict(Application.SECTION_CHOICES).get(application.section, 'Section not available'),
        'application_href': reverse('web:application-detail', args=[workspace.pk, application.pk])
            if application.section == 'applications' else None,
        'archived': bool(override and override.archived),
        'detail_href': reverse('web:document-detail', args=[workspace.pk, document.pk]) + state.url(),
    }


def _context(request, workspace, state):
    context = _shell(request, workspace, 'documents')
    context.update(document_page=True, query_state=state,
                   library_href=reverse('web:documents', args=[workspace.pk]) + state.url(),
                   document_workspaces=[{'pk': w.pk, 'name': w.name,
                       'href': reverse('web:documents', args=[w.pk]) + state.url()} for w in context['workspaces']])
    return context


@login_required
@require_safe
@never_cache
def library(request, workspace_id):
    workspace = _owned_workspace(request, workspace_id)
    state = DocumentQuery.parse(request.GET)
    eligible = [_metadata(document, workspace, state) for document in _documents(workspace, state)]
    visible = [row for row in eligible if state.archived or not row['archived']]
    term = state.q.casefold()
    rows = [row for row in visible if (not state.doc_type or row['type_key'] == state.doc_type)
            and (not term or term in row['filename'].casefold() or term in row['application_label'].casefold())]
    context = _context(request, workspace, state)
    context.update(documents=rows, document_types=Document.DOC_TYPE_CHOICES,
        upload_href=(reverse('web:document-upload-choose', args=[workspace.pk]) + state.url()) if not settings.JTH_GATEWAY else None,
        empty_state='filters' if visible else 'archived' if eligible else 'workspace',
        clear_href=reverse('web:documents', args=[workspace.pk]),
        include_archived_href=reverse('web:documents', args=[workspace.pk]) + state.url(archived=True))
    return render(request, 'web/documents/library.html', context)


@login_required
@require_safe
@never_cache
def detail(request, workspace_id, document_id):
    workspace = _owned_workspace(request, workspace_id)
    state = DocumentQuery.parse(request.GET)
    # Archive/search/type are discovery filters, not authorization. Known owned
    # archived records remain inspectable; Personal still needs explicit inclusion.
    document = _documents(workspace, state).filter(pk=document_id).first()
    context = _context(request, workspace, state)
    context.update(document_metadata=True, document=_metadata(document, workspace, state) if document else None)
    return render(request, 'web/documents/detail.html', context, status=200 if document else 404)
