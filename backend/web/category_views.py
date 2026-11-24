"""Native organization UI; existing services alone own category/membership writes."""
import secrets
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import OperationalError
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe
from rest_framework.exceptions import APIException, NotFound, ValidationError

from applications.models import Application
from documents import category_services
from documents.category_views import CategoryCreateInput, CategoryUpdateInput
from documents.models import Category, CATEGORY_SECTIONS
from gateway.session_context import FORM_FIELD

from .browse_query import BrowseQuery
from .category_forms import CategoryForm, CategoryMembershipForm
from .category_query import CategoryQuery
from .query_state import PipelineQuery
from .views import _owned_workspace, _shell


def _categories(workspace, state):
    rows = Category.objects.live().filter(workspace=workspace)
    return rows if state.personal else rows.exclude(section='personal')


def _category(workspace, state, category_id):
    return get_object_or_404(_categories(workspace, state), pk=category_id)


def _metadata(category, workspace, state):
    return {'id':category.pk, 'name':category.name, 'section':category.section,
            'section_label':dict(Application.SECTION_CHOICES)[category.section],
            'archived':category.archived, 'revision':category.revision,
            'href':reverse('web:category-detail', args=[workspace.pk, category.pk]) + state.url()}


def _records(workspace, state):
    rows = Application.objects.live().filter(workspace=workspace, section__in=dict(Application.SECTION_CHOICES))
    if not state.personal:
        rows = rows.exclude(section='personal')
    return rows.select_related('override').only('pk', 'workspace_id', 'section', 'company', 'role_label',
        'category_revision', 'override__application_id', 'override__archived').order_by('company', 'role_label', 'pk')


def _context(request, workspace, state):
    context = _shell(request, workspace, 'categories')
    context.update(category_page=True, category_state=state,
        categories_href=reverse('web:categories', args=[workspace.pk]) + state.url(),
        category_sections=[(key, label) for key, label in Application.SECTION_CHOICES if key in CATEGORY_SECTIONS],
        category_workspaces=[{'pk':w.pk, 'name':w.name,
            'href':reverse('web:categories', args=[w.pk])+state.url()} for w in context['workspaces']],
        browse_href=reverse('web:browse', args=[workspace.pk])+BrowseQuery(
            section=state.section or 'applications', archived=state.archived, personal=state.personal).url())
    return context


def _unsupported(request, form, extra=()):
    allowed = set(form.fields) | {'csrfmiddlewaretoken', FORM_FIELD, *extra}
    if request.FILES or set(request.POST)-allowed or any(len(request.POST.getlist(k)) != 1 for k in request.POST):
        form.add_error(None, 'Unsupported or repeated fields. Nothing was saved.')
        return True
    return False


def _errors(form):
    for field in form:
        if field.errors and not field.is_hidden:
            field.field.widget.attrs['aria-invalid'] = 'true'


@login_required
@require_safe
@never_cache
def library(request, workspace_id):
    workspace = _owned_workspace(request, workspace_id)
    state = CategoryQuery.parse(request.GET)
    context = _context(request, workspace, state)
    try:
        rows = _categories(workspace, state)
        if not state.archived:
            rows = rows.filter(archived=False)
        if state.section:
            rows = rows.filter(section=state.section)
        context['categories'] = [_metadata(c, workspace, state) for c in category_services.ordered_categories(rows)]
    except OperationalError:
        context['unavailable'] = True
    return render(request, 'web/categories/library.html', context, status=503 if context.get('unavailable') else 200)


@login_required
@require_safe
@never_cache
def detail(request, workspace_id, category_id):
    workspace = _owned_workspace(request, workspace_id)
    state = CategoryQuery.parse(request.GET)
    category = _category(workspace, state, category_id)
    context = _context(request, workspace, state)
    members = []
    if state.archived or not category.archived:
        for app in _records(workspace, state).filter(category_membership__category=category,
                                                    category_membership__category__workspace=workspace):
            archived = bool(getattr(app, 'override', None) and app.override.archived)
            if archived and not state.archived:
                continue
            browse = BrowseQuery(section=app.section, archived=state.archived, personal=state.personal)
            members.append({'id':app.pk, 'company':app.company, 'role_label':app.role_label,
                'section_label':dict(Application.SECTION_CHOICES)[app.section], 'archived':archived,
                'detail_href':reverse('web:application-detail', args=[workspace.pk, app.pk])+
                    PipelineQuery(origin='browse',section=app.section,archived=state.archived,personal=state.personal).url()
                    if app.section == 'applications' else None,
                'browse_href':reverse('web:browse', args=[workspace.pk])+browse.url(),
                'organize_href':reverse('web:category-member', args=[workspace.pk, category.pk, app.pk])+state.url()})
    context.update(category=_metadata(category, workspace, state), members=members, category_detail=True)
    return render(request, 'web/categories/detail.html', context)


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
@never_cache
def manage(request, workspace_id, category_id=None):
    workspace = _owned_workspace(request, workspace_id)
    state = CategoryQuery.parse(request.GET)
    category = _category(workspace, state, category_id) if category_id is not None else None
    context = _context(request, workspace, state)
    back = _metadata(category, workspace, state)['href'] if category else context['categories_href']
    form = CategoryForm(request.POST if request.method == 'POST' else None,
        category=category, personal=state.personal, initial={
            'name':category.name if category else '', 'section':category.section if category else (state.section if state.personal or state.section != 'personal' else '') or 'misc',
            'archived':category.archived if category else False, 'expected_revision':category.revision if category else None,
            'request_key':secrets.token_urlsafe(32)})
    context.update(form=form, category_manage=True, category=_metadata(category, workspace, state) if category else None,
        form_title='Edit category' if category else 'New category', return_href=back,
        form_action=reverse('web:category-edit', args=[workspace.pk, category.pk]) + state.url() if category
            else reverse('web:category-create', args=[workspace.pk]) + state.url())
    status = 200
    if request.method == 'POST':
        status = 400
        if not _unsupported(request, form, ('action', 'challenge')) and form.is_valid():
            action = request.POST.get('action', 'save')
            challenge = request.POST.get('challenge')
            if action not in {'save', 'confirm'} or (action == 'confirm' and not challenge) or (action == 'save' and challenge):
                form.add_error(None, 'Choose an explicit save or duplicate-name confirmation.')
            else:
                try:
                    serializer = (CategoryUpdateInput if category else CategoryCreateInput)(
                        data={**form.payload, **({'challenge':challenge} if challenge else {})})
                    serializer.is_valid(raise_exception=True)
                    outcome = category_services.mutate_category(actor=request.user, workspace=workspace,
                        key=form.cleaned_data['request_key'], supplied=form.payload, values=serializer.validated_data,
                        category_id=category.pk if category else None, challenge=serializer.validated_data.get('challenge'))
                except NotFound as exc:
                    raise Http404 from exc
                except ValidationError as exc:
                    form.add_backend_errors(exc.detail)
                except APIException as exc:
                    if exc.default_code == 'resource_trashed':
                        raise Http404 from exc
                    status = exc.status_code
                    form.add_error(None, 'This category change is unavailable. Review the saved category before continuing.')
                except OperationalError:
                    status = 503
                    context['frozen'] = True
                    form.add_error(None, 'The save outcome is uncertain. Do not repeat this submission or start a replacement. Review saved categories first.')
                else:
                    result = outcome.data
                    if outcome.status_code in {200, 201}:
                        saved = _categories(workspace, state).filter(pk=result.get('id')).first()
                        if saved:
                            messages.success(request, 'Category saved.')
                            return HttpResponseRedirect(_metadata(saved, workspace, state)['href'], status=303)
                        status = 410
                        context['frozen'] = True
                        form.add_error(None, 'The recorded result is no longer available. No replacement was created.')
                    else:
                        status = outcome.status_code
                        context['frozen'] = True
                        if result.get('code') == 'duplicate_category_name':
                            # Service candidates may include hidden Personal/Trash or
                            # provenance. Present only currently included live metadata.
                            visible = {c.pk:c for c in _categories(workspace, state)
                                       if state.archived or not c.archived}
                            context.update(duplicate_review=True, challenge=result['challenge'],
                                candidates=[_metadata(visible[row['id']], workspace, state)
                                            for row in result['candidates'] if row['id'] in visible])
                        else:
                            labels = {'stale_revision':'This category changed after the form was loaded.',
                                'idempotency_key_reused':'This submission reference belongs to different values.',
                                'stale_challenge':'The duplicate-name review changed.',
                                'challenge_expired':'The duplicate-name review expired.',
                                'invalid_challenge':'This duplicate-name confirmation is invalid.'}
                            form.add_error(None, labels.get(result.get('code'), 'The change was not confirmed.')+
                                           ' Review saved categories before opening a fresh form. No automatic retry was made.')
        _errors(form)
    return render(request, 'web/categories/manage.html', context, status=status)


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
@never_cache
def membership(request, workspace_id, application_id, category_id=None):
    workspace = _owned_workspace(request, workspace_id)
    state = CategoryQuery.parse(request.GET)
    app = get_object_or_404(_records(workspace, state), pk=application_id)
    source = _category(workspace, state, category_id) if category_id is not None else None
    context = _context(request, workspace, state)
    destinations = [_metadata(c, workspace, state) for c in category_services.ordered_categories(_categories(workspace, state))
                    if state.archived or not c.archived]
    current = app.category_membership.category if hasattr(app, 'category_membership') else None
    visible_current = next((c for c in destinations if current and c['id']==current.pk), None)
    navigation = PipelineQuery.parse(request.GET, allow_browse=True).updated(selected=app.pk)
    if source:
        back = _metadata(source, workspace, state)['href']
        action = reverse('web:category-member', args=[workspace.pk, source.pk, app.pk])+state.url()
    else:
        back = (reverse('web:application-detail', args=[workspace.pk, app.pk])+navigation.url() if app.section == 'applications'
                else reverse('web:browse', args=[workspace.pk])+navigation.for_browse().url())
        # Preserve existing Application/Pipeline/Attention/Browse state while the
        # category chooser also needs its explicit Personal and Archive inclusion.
        values = [(key,value) for key,value in navigation.items() if key not in {'archived','personal'}]
        values += [('archived','1')] if state.archived else []
        values += [('personal','1')] if state.personal else []
        action = reverse('web:application-category' if app.section == 'applications' else 'web:record-category',
                         args=[workspace.pk, app.pk])+'?'+urlencode(values)
    initial = {'expected_revision':app.category_revision,
               'category_id':str(current.pk) if visible_current else 'clear' if current is None else ''}
    form = CategoryMembershipForm(request.POST if request.method == 'POST' else None,
                                  initial=initial, categories=destinations)
    context.update(form=form, membership_page=True, return_href=back, form_action=action,
        visibility_fields=[(key,value) for key,value in ([("section",state.section)] if source else navigation.items())
                           if key not in {'archived','personal'} and value != ''],
        record={'company':app.company, 'role_label':app.role_label, 'section_label':dict(Application.SECTION_CHOICES)[app.section]},
        current=visible_current, has_membership=current is not None)
    status = 200
    if request.method == 'POST':
        status = 400
        if not _unsupported(request, form) and form.is_valid():
            try:
                outcome = category_services.assign_category(actor=request.user, workspace=workspace,
                    application_id=app.pk, **form.payload)
            except NotFound as exc:
                raise Http404 from exc
            except APIException as exc:
                if exc.default_code == 'resource_trashed':
                    raise Http404 from exc
                status = exc.status_code
                context['frozen'] = True
                form.add_error(None, 'Membership could not be confirmed. Review the current record before continuing.')
            except OperationalError:
                status = 503
                context['frozen'] = True
                form.add_error(None, 'The membership outcome is uncertain. Do not resubmit. Review current membership before opening a new form.')
            else:
                if outcome.status_code == 200:
                    messages.success(request, 'Category membership saved.')
                    return HttpResponseRedirect(back, status=303)
                status = outcome.status_code
                context['frozen'] = True
                form.add_error(None, 'Membership changed after this form loaded. Review current membership and deliberately open a new form. Nothing from this submission was applied.')
        _errors(form)
    return render(request, 'web/categories/membership.html', context, status=status)
