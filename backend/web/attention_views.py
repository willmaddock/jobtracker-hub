"""Read-only Applications queue; membership and date flags stay in core.services."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from applications.models import Application
from core.services import load_applications, needs_attention

from .query_state import ATTENTION_SORTS, STATUSES, PipelineQuery
from .views import _activity_labels, _owned_workspace, _shell, _sort


@login_required
@require_safe
@never_cache
def attention(request, workspace_id):
    workspace = _owned_workspace(request, workspace_id)
    queryset = Application.objects.live().filter(workspace=workspace, section='applications').order_by('pk')
    queue = needs_attention(load_applications(queryset))
    state = PipelineQuery.parse(request.GET, origin='attention').updated(archived=False, selected=None)
    rows = queue
    if state.q:
        needle = state.q.lower()
        rows = [r for r in rows if needle in r['effective_company'].lower() or needle in r['role_label'].lower()]
    if state.status:
        rows = [r for r in rows if r['effective_status'] in state.status]
    if state.attention:
        flag = 'next_action_due' if state.attention == 'due' else 'is_stale'
        rows = [r for r in rows if r[flag]]
    if state.sort != 'priority':
        rows = _sort(rows, state.sort)
    for row in rows:
        _activity_labels(row)
        row['detail_href'] = reverse('web:application-detail', args=[workspace.pk, row['id']]) + state.url(selected=row['id'])
        row['edit_href'] = reverse('web:application-edit', args=[workspace.pk, row['id']]) + state.url(selected=row['id'])
    context = _shell(request, workspace, 'attention', len(queue))
    context.update(attention_page=True, attention_context=True, rows=rows, total=len(queue),
        shown_count=len(rows), query_state=state, statuses=STATUSES, sorts=ATTENTION_SORTS,
        due_count=sum(r['next_action_due'] for r in queue), stale_count=sum(r['is_stale'] for r in queue),
        filters_active=bool(state.q or state.status or state.attention or state.sort != 'priority'),
        clear_filters_href=state.url(q='', status=(), attention='', sort='priority', selected=None),
        pipeline_href=reverse('web:pipeline', args=[workspace.pk]) + state.for_pipeline().url())
    return render(request, 'web/attention.html', context)
