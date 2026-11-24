"""System-section record metadata only. Never reads documents or storage."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from applications.models import Application
from core.services import load_applications

from .browse_query import BrowseQuery
from .query_state import PipelineQuery
from .views import _owned_workspace, _shell


@login_required
@require_safe
@never_cache
def browse(request, workspace_id):
    workspace = _owned_workspace(request, workspace_id)
    state = BrowseQuery.parse(request.GET)
    detail_query = PipelineQuery.parse(request.GET, origin='browse', allow_browse=True).url()
    queryset = Application.objects.live().filter(
        workspace=workspace, section__in=dict(Application.SECTION_CHOICES)).order_by('company', 'role_label', 'pk')
    if not state.personal:
        queryset = queryset.exclude(section='personal')
    # Existing enrichment reads application/override/category/alias metadata only.
    # Project explicitly: never pass its broader data or any document serializer on.
    eligible = [{'id': row['id'], 'section': row['section'], 'company': row['company'],
                 'role_label': row['role_label'], 'archived': row['archived']}
                for row in load_applications(queryset)]
    visible = [row for row in eligible if state.archived or not row['archived']]
    rows = [dict(row, detail_href=reverse('web:application-detail', args=[workspace.pk, row['id']]) + detail_query
                 if row['section'] == 'applications' else None)
            for row in visible if row['section'] == state.section]
    withheld = state.section == 'personal' and not state.personal
    sections = [{'key': key, 'label': label, 'active': state.section == key,
                 'href': state.url(section=key), 'withheld': key == 'personal' and not state.personal,
                 'count': None if key == 'personal' and not state.personal else
                 sum(row['section'] == key for row in visible)}
                for key, label in Application.SECTION_CHOICES]
    selected_eligible = [row for row in eligible if row['section'] == state.section]
    empty_state = ('personal' if withheld else 'workspace' if not eligible else
                   'archived' if selected_eligible and not rows else 'section')
    context = _shell(request, workspace, 'browse')
    context.update(browse_page=True, query_state=state, sections=sections, rows=rows,
                   section_label=dict(Application.SECTION_CHOICES)[state.section],
                   shown_count=None if withheld else len(rows), empty_state=empty_state,
                   include_archived_href=state.url(archived=True),
                   browse_workspaces=[{'pk': w.pk, 'name': w.name,
                                       'href': reverse('web:browse', args=[w.pk]) + state.url()}
                                      for w in context['workspaces']])
    return render(request, 'web/browse.html', context)
