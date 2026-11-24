"""Revision-required native editing, delegating every write to the shared service."""
from django.contrib.auth.decorators import login_required
from django.db import OperationalError, connection
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from rest_framework.exceptions import APIException, NotFound, ValidationError

from applications.editing import StaleEdit, edit_overrides
from applications.models import Application
from core.services import load_applications
from gateway.session_context import FORM_FIELD

from .application_edit_forms import ApplicationEditForm
from .query_state import PipelineQuery
from .views import _activity_labels, _owned_workspace, _shell


def _record(workspace, application_id):
    rows = Application.objects.live().filter(workspace=workspace, section='applications')
    application = get_object_or_404(rows.select_related('override'), pk=application_id)
    projected = load_applications(rows.filter(pk=application_id))
    if not projected:
        raise Http404
    projection = projected[0]
    _activity_labels(projection)
    return application, projection


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
@never_cache
def edit(request, workspace_id, application_id):
    workspace = _owned_workspace(request, workspace_id)
    application, projection = _record(workspace, application_id)
    state = PipelineQuery.parse(request.GET, allow_browse=True).updated(selected=application.pk)
    detail_href = reverse('web:application-detail', args=[workspace.pk, application.pk]) + state.url()
    form = ApplicationEditForm(request.POST if request.method == 'POST' else None,
        application=application, projection=projection)
    attention = state.origin == 'attention'
    browse = state.origin == 'browse'
    context = _shell(request, workspace, state.origin or 'pipeline')
    context.update(application_edit=True, application=projection, form=form,
        attention_context=attention, browse_context=browse,
        return_context_label='Browse by Section' if browse else 'Follow-ups' if attention else 'Applications',
        query_state=state, detail_href=detail_href,
        return_href=(reverse('web:browse', args=[workspace.pk]) + state.for_browse().url()) if browse
            else (reverse('web:attention', args=[workspace.pk]) + state.url(selected=None)) if attention
            else reverse('web:pipeline', args=[workspace.pk]) + state.url())
    status = 200
    if request.method == 'POST':
        status = 400
        allowed = set(form.fields) | {'csrfmiddlewaretoken', 'action', FORM_FIELD}
        if request.FILES or set(request.POST) - allowed or any(len(request.POST.getlist(k)) != 1 for k in request.POST):
            form.add_error(None, 'Unsupported or repeated edit fields. Nothing was saved.')
        elif request.POST.get('action') == 'review':
            form.is_valid()
            context.update(conflict=True, current=projection)
            status = 409
        elif form.is_valid():
            action = request.POST.get('action', 'save')
            if action == 'prepare':
                if not form.cleaned_data['review_confirmed']:
                    form.add_error('review_confirmed', 'Review the saved values and confirm before preparing another save.')
                    context['conflict'] = True
                else:
                    # Read-only, deliberate preparation. Preserve all entered values;
                    # a separate Save action is still required. Never auto-replay.
                    data = request.POST.copy()
                    data['expected_revision'] = str(application.edit_revision)
                    data['review_confirmed'] = ''
                    form = ApplicationEditForm(data, application=application, projection=projection)
                    form.is_valid()
                    context.update(form=form, prepared=True, current=projection)
                    status = 200
            elif action != 'save':
                form.add_error(None, 'Choose Save changes or an explicit review action. Nothing was saved.')
            else:
                try:
                    edit_overrides(actor=request.user, workspace=workspace,
                        application_id=application.pk, fields=form.override_fields,
                        expected_revision=form.loaded_revision)
                except NotFound as exc:
                    raise Http404 from exc
                except StaleEdit:
                    _, current = _record(workspace, application_id)
                    context.update(conflict=True, current=current)
                    form.add_error(None, 'This application changed after you loaded the form. Nothing from this submission was saved. Your entered values and original revision remain below.')
                    status = 409
                except ValidationError as exc:
                    form.add_backend_errors(exc.detail)
                except APIException as exc:
                    if exc.default_code == 'resource_trashed':
                        raise Http404 from exc
                    status = exc.status_code
                    form.add_error(None, str(exc.detail))
                except OperationalError as exc:
                    if connection.vendor != 'sqlite' or 'locked' not in str(exc).lower():
                        raise
                    context.update(uncertain=True, current=projection)
                    form.add_error(None, 'The save outcome could not be confirmed. Do not replay this request. Review the saved information before deliberately preparing another save.')
                    status = 503
                else:
                    return HttpResponseRedirect(detail_href, status=303)
        if request.POST.get('action') == 'prepare' and form.errors:
            context.update(conflict=True, current=projection)
        form = context['form']
        if form.errors:
            for field in form:
                if field.errors and not field.is_hidden:
                    field.field.widget.attrs['aria-invalid'] = 'true'
    response = render(request, 'web/applications/edit.html', context, status=status)
    if status == 409 and context.get('conflict'):
        response['X-JTH-Error-Code'] = 'stale_revision'
    return response
