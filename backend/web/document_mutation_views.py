"""Native metadata forms over the authoritative document mutation services."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import OperationalError
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from rest_framework.exceptions import APIException, NotFound, ValidationError

from documents import services
from documents.models import Document
from gateway.session_context import FORM_FIELD

from .document_forms import DocumentClassificationForm, DocumentRenameForm
from .document_query import DocumentQuery
from .document_views import _context, _documents, _metadata
from .views import _owned_workspace


def _manage(request, workspace_id, document_id, *, classification):
    workspace = _owned_workspace(request, workspace_id)
    state = DocumentQuery.parse(request.GET)
    document = _documents(workspace, state).filter(pk=document_id).first()
    context = _context(request, workspace, state)
    context.update(document_metadata=True)

    def unavailable():
        context['document'] = None
        return render(request, 'web/documents/detail.html', context, status=404)

    if document is None:
        return unavailable()
    metadata = _metadata(document, workspace, state)
    correction = getattr(document, 'override', None)
    current = correction.doc_type_override if correction else None
    form_class = DocumentClassificationForm if classification else DocumentRenameForm
    initial = {'doc_type_override': current if current in dict(Document.DOC_TYPE_CHOICES)
               else '' if current else DocumentClassificationForm.AUTOMATIC} if classification else {
                   'new_filename': metadata['filename']}
    form = form_class(request.POST if request.method == 'POST' else None, initial=initial)
    route = 'web:document-classification' if classification else 'web:document-rename'
    context.update(document=metadata, document_management=True, form=form,
        form_title='Correct classification' if classification else 'Rename document',
        classification=classification, unknown_correction=bool(current and current not in dict(Document.DOC_TYPE_CHOICES)),
        form_action=reverse(route, args=[workspace.pk, document.pk]) + state.url())
    status = 200
    if request.method == 'POST':
        status = 400
        allowed = set(form.fields) | {'csrfmiddlewaretoken', FORM_FIELD}
        if request.FILES or set(request.POST) - allowed or any(len(request.POST.getlist(k)) != 1 for k in request.POST):
            form.add_error(None, 'Unsupported or repeated fields. Nothing was saved.')
        elif form.is_valid():
            try:
                mutation = services.correct_document_classification if classification else services.rename_document
                result = mutation(actor=request.user, workspace=workspace, document_id=document.pk, data=form.payload)
            except NotFound:
                return unavailable()
            except ValidationError as exc:
                form.add_backend_errors(exc.detail)
            except APIException as exc:
                if exc.default_code == 'resource_trashed':
                    return unavailable()
                status = exc.status_code
                form.add_error(None, 'The change could not be saved. Review the saved document before trying again.')
            except OperationalError:
                # Do not infer rollback/commit from a transport/locking failure or
                # replay a mutation. A fresh, deliberate form is required.
                status = 503
                context['uncertain'] = True
                for field in form.fields.values():
                    field.widget.attrs['disabled'] = True
                form.add_error(None, 'The save outcome could not be confirmed. Do not resubmit this request. Review the saved metadata, then open a new form if another change is needed.')
            else:
                messages.success(request, 'No changes were needed.' if result.unchanged else
                    'Classification updated.' if classification else 'Document renamed.')
                return HttpResponseRedirect(metadata['detail_href'], status=303)
        for field in form:
            if field.errors:
                field.field.widget.attrs['aria-invalid'] = 'true'
    return render(request, 'web/documents/manage.html', context, status=status)


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
@never_cache
def rename(request, workspace_id, document_id):
    return _manage(request, workspace_id, document_id, classification=False)


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
@never_cache
def classification(request, workspace_id, document_id):
    return _manage(request, workspace_id, document_id, classification=True)
