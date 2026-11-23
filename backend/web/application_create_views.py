"""Native HTML creation; existing creation service remains the only writer."""
import secrets
from types import SimpleNamespace

from django.contrib.auth.decorators import login_required
from django.db import OperationalError, connection
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from rest_framework.exceptions import APIException, NotFound, ValidationError

from applications.creation import request_creation
from applications.models import Application
from applications.serializers import ApplicationCreateSerializer
from gateway.session_context import FORM_FIELD

from .application_forms import ApplicationCreationForm
from .query_state import PipelineQuery
from .views import _owned_workspace, _shell


CONFLICTS = {
    "idempotency_key_reused": "This submission reference already belongs to different details. No new application was created. Return to Applications to reconcile the earlier submission before starting another.",
    "stale_challenge": "The matching applications changed. Review the matches again before deciding to create a separate application.",
    "challenge_expired": "The duplicate review expired. Review the matches again before continuing.",
    "invalid_challenge": "This duplicate confirmation is no longer valid. Review the matches again before continuing.",
}


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def create(request, workspace_id):
    workspace = _owned_workspace(request, workspace_id)
    state = PipelineQuery.parse(request.GET)
    # A return selection is navigation only and must belong to this live workspace.
    if state.selected and not Application.objects.live().filter(
            workspace=workspace, section="applications", pk=state.selected).exists():
        state = state.updated(selected=None)
    back = reverse("web:pipeline", args=[workspace.pk]) + state.url()
    form = ApplicationCreationForm(request.POST if request.method == "POST" else None,
        workspace=workspace, initial={"request_key": secrets.token_urlsafe(32)})
    context = _shell(request, workspace, "pipeline")
    context.update(application_create=True, return_href=back, query_state=state, form=form)
    status = 200
    if request.method == "POST":
        status = 400
        permitted = set(form.fields) | {"csrfmiddlewaretoken", "action", "challenge", FORM_FIELD}
        # Reject ambiguous repeated fields and attempts to supply route-owned scope.
        if set(request.POST) - permitted or any(len(request.POST.getlist(k)) != 1 for k in request.POST):
            form.add_error(None, "Unsupported or repeated form fields. Review this submission.")
        elif form.is_valid():
            action = request.POST.get("action", "create")
            challenge = request.POST.get("challenge") if action == "confirm" else None
            if action not in {"create", "confirm", "refresh", "reconcile"} or (
                    action == "confirm" and not challenge) or (
                    action in {"create", "reconcile"} and request.POST.get("challenge")):
                form.add_error(None, "Choose an explicit creation or duplicate-review action.")
            else:
                try:
                    payload = dict(form.payload)
                    if challenge is not None:
                        payload["challenge"] = challenge
                    # Retain the existing HTTP-level key/challenge validation as well
                    # as its transaction service. The actor is the authenticated request.
                    submission = SimpleNamespace(user=request.user, data=payload,
                        headers={"Idempotency-Key": form.cleaned_data["request_key"]})
                    outcome = request_creation(submission, workspace,
                        ApplicationCreateSerializer(data=payload))
                except NotFound as exc:
                    raise Http404 from exc
                except ValidationError as exc:
                    form.add_backend_errors(exc.detail)
                except APIException as exc:
                    status = exc.status_code
                    form.add_error(None, str(exc.detail))
                except OperationalError as exc:
                    if connection.vendor != "sqlite" or "locked" not in str(exc).lower():
                        raise
                    # Never silently replay or allocate under a new key after uncertainty.
                    status = 503
                    context.update(frozen=True, reconcile=True)
                    form.add_error(None, "The database could not complete this submission. Check this same submission deliberately before starting another application.")
                else:
                    status = outcome.status_code
                    result = outcome.data
                    if status in {200, 201}:
                        app_id = result.get("id")
                        if app_id and not result.get("effective_trashed"):
                            target = reverse("web:application-detail", args=[workspace.pk, app_id])
                            return HttpResponseRedirect(target + state.url(selected=app_id), status=303)
                        status = 410
                        context["unavailable_result"] = True
                        form.add_error(None, "The earlier application is no longer available. No replacement was created.")
                    elif result.get("code") == "new_attempt_confirmation_required":
                        context.update(frozen=True, duplicate_review=True,
                            candidates=result["candidates"], challenge=result["challenge"])
                    else:
                        code = result.get("code")
                        context.update(frozen=True, refresh_review=code in {
                            "stale_challenge", "challenge_expired", "invalid_challenge"})
                        form.add_error(None, CONFLICTS.get(code, "Creation could not complete. Reconcile this submission before starting another application."))
        if form.errors:
            for field in form:
                if field.errors and not field.is_hidden:
                    field.field.widget.attrs["aria-invalid"] = "true"
    return render(request, "web/applications/create.html", context, status=status)
