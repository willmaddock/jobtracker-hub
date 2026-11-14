"""Read-only authentication presentation. Existing APIs and middleware own access."""
from functools import wraps

from django.conf import settings
from django.http import HttpResponseNotFound
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe

from .auth_state import project_auth_state


def ordinary_page(view):
    @csrf_exempt  # Read-only routes always reject unsafe methods with 405; APIs retain CSRF.
    @never_cache
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        # Refuse before resolving identity or projecting session state. These pages
        # neither bootstrap nor consume gateway lineage/context.
        if settings.JTH_GATEWAY or getattr(request, 'gateway_lineage', None) is not None:
            response = HttpResponseNotFound()
        else:
            response = require_safe(view)(request, *args, **kwargs)
        response['Referrer-Policy'] = 'no-referrer'
        response['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self'; base-uri 'none'; form-action 'self'; object-src 'none'; frame-ancestors 'none'"
        )
        return response
    return wrapped


def presentation(request):
    # Resolve Django's lazy identity through its existing authority before calling
    # the non-authoritative projection. The projection never grants /app/ access.
    bool(request.user.is_authenticated)
    return project_auth_state(request)


def destination(state):
    if state.state == 'verified':
        return 'web:home'
    if state.state == 'enrollment_required':
        return 'auth:enrollment-required'
    if state.state in ('pending_mfa', 'verification_required'):
        return 'auth:verify' if 'totp' in state.factors else 'auth:help'
    return 'auth:sign-in'


@ordinary_page
def sign_in(request):
    state = presentation(request)
    if state.state not in ('anonymous', 'invalid'):
        return redirect(destination(state))
    return render(request, 'web/auth/sign_in.html', {'restart': state.state == 'invalid'})


@ordinary_page
def continue_auth(request):
    return redirect(destination(presentation(request)))


@ordinary_page
def verify(request):
    state = presentation(request)
    if state.state not in ('pending_mfa', 'verification_required') or 'totp' not in state.factors:
        return redirect(destination(state))
    return render(request, 'web/auth/verify.html')


@ordinary_page
def enrollment_required(request):
    state = presentation(request)
    if state.state != 'enrollment_required':
        return redirect(destination(state))
    return render(request, 'web/auth/help.html', {'enrollment': True})


@ordinary_page
def help_page(request):
    state = presentation(request)
    return render(request, 'web/auth/help.html', {'unavailable': state.state in ('pending_mfa', 'verification_required')
                                                and 'totp' not in state.factors})
