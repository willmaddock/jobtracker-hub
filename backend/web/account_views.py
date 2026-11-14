"""Read-only account pages; authentication and MFA remain with the existing guards."""
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .views import _shell


def _account_page(request, page):
    # This context only chooses sidebar links. Identity always comes from request.user.
    raw_workspace = request.GET.get("workspace")
    if raw_workspace is None:
        workspace = request.user.workspaces.first()
    else:
        if (not raw_workspace.isascii() or not raw_workspace.isdigit() or len(raw_workspace) > 19
                or not 0 < int(raw_workspace) <= 2**63 - 1):
            raise Http404
        workspace = get_object_or_404(request.user.workspaces, pk=int(raw_workspace))
    context = _shell(request, workspace, None)
    query = "?" + urlencode({"workspace": workspace.pk}) if workspace else ""
    context.update(
        account_page=page,
        account_page_title="My profile" if page == "profile" else "Preferences",
        profile_href=reverse("web:profile") + query,
        preferences_href=reverse("web:preferences") + query,
        profile_full_name=request.user.get_full_name().strip(),
    )
    return render(request, f"web/account/{page}.html", context)


@login_required
@require_safe
@never_cache
def profile(request):
    return _account_page(request, "profile")


@login_required
@require_safe
@never_cache
def preferences(request):
    return _account_page(request, "preferences")
