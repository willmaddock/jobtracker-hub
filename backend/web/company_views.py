"""Owned, visibility-filtered company metadata. Alias APIs remain the sole writers."""
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from applications.models import Application, CompanyAlias
from core.serializers import MergeSerializer
from core.services import load_applications, suggest_duplicate_companies

from .browse_query import BrowseQuery
from .category_query import CategoryQuery
from .company_forms import CompanyAliasForm
from .company_query import CompanyQuery
from .query_state import PipelineQuery
from .views import _owned_workspace, _shell


def _records(workspace, state):
    query = Application.objects.live().filter(workspace=workspace, section__in=dict(Application.SECTION_CHOICES))
    if not state.personal:
        query = query.exclude(section='personal')
    if not state.archived:
        query = query.exclude(override__archived=True)
    # Existing enrichment supplies the exact one-level effective-company rule.
    # Keep its larger internal projection out of native template contexts.
    return [{key:row[key] for key in ('id','company','effective_company','role_label','section','archived')}
            for row in load_applications(query.order_by('company','role_label','pk'))]


def _context(request, workspace, state):
    context = _shell(request, workspace, 'companies')
    context.update(company_page=True, company_state=state,
        companies_href=reverse('web:companies', args=[workspace.pk])+state.url(),
        browse_href=reverse('web:browse', args=[workspace.pk])+BrowseQuery(archived=state.archived, personal=state.personal).url(),
        categories_href=reverse('web:categories', args=[workspace.pk])+CategoryQuery(archived=state.archived, personal=state.personal).url(),
        company_workspaces=[{'pk':w.pk,'name':w.name,'href':reverse('web:companies',args=[w.pk])+state.url()}
                            for w in context['workspaces']])
    return context


def _href(workspace, record, state):
    # There is no Company entity/PK. An existing, included Application is only a
    # locator for its current display group, never invented permanent company identity.
    return reverse('web:company-detail', args=[workspace.pk, record['id']])+state.url()


def _group(workspace, state, application_id):
    records = _records(workspace, state)
    anchor = next((row for row in records if row['id']==application_id), None)
    if anchor is None:
        raise Http404
    members = [row for row in records if row['effective_company']==anchor['effective_company']]
    for row in members:
        row['section_label'] = dict(Application.SECTION_CHOICES)[row['section']]
        row['detail_href'] = (reverse('web:application-detail', args=[workspace.pk,row['id']])+
            PipelineQuery(origin='browse',section=row['section'],archived=state.archived,personal=state.personal).url()
            if row['section']=='applications' else None)
        row['browse_href'] = reverse('web:browse',args=[workspace.pk])+BrowseQuery(
            section=row['section'],archived=state.archived,personal=state.personal).url()
        row['alias_href'] = reverse('web:company-alias',args=[workspace.pk,row['id']])+state.url()
    return anchor, members


@login_required
@require_safe
@never_cache
def library(request, workspace_id):
    workspace = _owned_workspace(request, workspace_id)
    state = CompanyQuery.parse(request.GET)
    records = _records(workspace, state)
    aliases = dict(CompanyAlias.objects.filter(workspace=workspace).values_list('alias','canonical'))
    groups = {}
    for row in records:
        groups.setdefault(row['effective_company'], []).append(row)
    term = state.q.casefold()
    shown = [{'name':name,'raw_names':sorted({r['company'] for r in rows}), 'count':len(rows),
              'href':_href(workspace,rows[0],state)}
             for name,rows in sorted(groups.items(),key=lambda item:(item[0].casefold(),item[0]))
             if not term or term in name.casefold() or any(term in r['company'].casefold() for r in rows)]
    raw_rows = {row['company']:row for row in records}
    suggestions = [names for names in suggest_duplicate_companies(records).values()
                   if len({aliases.get(name,name) for name in names})>1]
    context = _context(request,workspace,state)
    context.update(companies=shown,
        aliases=[{'alias':name,'canonical':aliases[name], 'href':reverse('web:company-alias',args=[workspace.pk,row['id']])+state.url()}
                 for name,row in sorted(raw_rows.items()) if name in aliases and
                 (not term or term in name.casefold() or term in aliases[name].casefold())],
        suggestions=[{'labels':names,'links':[{'name':name,'href':_href(workspace,raw_rows[name],state)} for name in names]}
                     for names in suggestions if not term or any(term in name.casefold() for name in names)])
    return render(request,'web/companies/library.html',context)


@login_required
@require_safe
@never_cache
def detail(request, workspace_id, application_id):
    workspace = _owned_workspace(request,workspace_id)
    state = CompanyQuery.parse(request.GET)
    anchor, members = _group(workspace,state,application_id)
    context = _context(request,workspace,state)
    context.update(company_detail=True, company_name=anchor['effective_company'], members=members,
                   group_href=_href(workspace,anchor,state))
    return render(request,'web/companies/detail.html',context)


@login_required
@require_safe
@never_cache
def alias(request, workspace_id, application_id):
    workspace = _owned_workspace(request,workspace_id)
    state = CompanyQuery.parse(request.GET)
    anchor, _ = _group(workspace,state,application_id)
    source = anchor['company']
    existing = CompanyAlias.objects.filter(workspace=workspace,alias=source).first()
    serializer = MergeSerializer(data={'names':[source], 'canonical':source})
    supported = serializer.is_valid() and serializer.validated_data['names']==[source] and (
        len(source)<=CompanyAlias._meta.get_field('alias').max_length)
    context = _context(request,workspace,state)
    context.update(company_manage=True, source_name=source, company_name=anchor['effective_company'],
        alias_exists=existing is not None, alias_supported=supported,
        form=CompanyAliasForm(initial={'canonical':existing.canonical if existing else source}),
        group_href=_href(workspace,anchor,state), form_action=reverse('web:company-alias',args=[workspace.pk,application_id])+state.url(),
        company_config={'workspace':str(workspace.pk),'actor':str(request.user.pk),'source':source,
                        'remove_allowed':existing is not None,'supported':bool(supported),
                        'review_href':_href(workspace,anchor,state)})
    return render(request,'web/companies/manage.html',context)
