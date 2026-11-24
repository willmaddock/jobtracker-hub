"""Native owned workspace metadata/forms. Existing workspace APIs own all writes."""
import re
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from accounts.serializers import WorkspaceSerializer

from .views import _owned_workspace, _shell
from .workspace_forms import WorkspaceNameForm


def _selected(request):
    value = request.GET.get('workspace')
    if value is None:
        return None
    if not re.fullmatch(r'[1-9][0-9]{0,18}', value):
        raise Http404
    return _owned_workspace(request, int(value))


def _context(request, selected, target=None):
    context = _shell(request, selected, 'workspaces')
    query = '?' + urlencode({'workspace':selected.pk}) if selected else ''
    overview = reverse('web:workspaces') + query
    # Gateway retains only the Django workspace collection API. Its rename URL
    # belongs to the legacy proxy; native pages must never fall back to that writer.
    available = target is None or not settings.JTH_GATEWAY
    context.update(workspace_management=True, workspace_rename=target is not None,
        workspace_write_available=available,
        workspace_overview_href=overview, workspace_selection_query=query,
        target_workspace=target, form_title='Rename workspace' if target else 'Create workspace',
        form=WorkspaceNameForm(initial={'name':target.name if target else ''}),
        form_action=reverse('web:workspace-rename',args=[target.pk])+query if target else overview,
        workspace_config={'actor':str(request.user.pk),'selected':str(selected.pk) if selected else None,
            'target':str(target.pk) if target else None, 'overview_href':overview, 'available':available})
    return context


@login_required
@require_safe
@never_cache
def library(request):
    selected = _selected(request)
    context = _context(request, selected)
    # Same owner-filtered queryset/read serializer as WorkspaceViewSet. No child
    # record counts, credentials, document projections or global selection state.
    records = WorkspaceSerializer(request.user.workspaces.all(),many=True).data
    context['workspace_records'] = [{**row,
        'selected':selected is not None and row['id']==selected.pk,
        'select_href':reverse('web:pipeline',args=[row['id']]),
        'rename_href':None if settings.JTH_GATEWAY else reverse('web:workspace-rename',args=[row['id']])+context['workspace_selection_query']}
        for row in records]
    return render(request, 'web/workspaces/library.html', context)


@login_required
@require_safe
@never_cache
def rename(request, workspace_id):
    target = _owned_workspace(request, workspace_id)
    return render(request, 'web/workspaces/manage.html', _context(request, _selected(request), target))
