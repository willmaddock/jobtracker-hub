"""Read-only authentication presentation. Existing APIs and middleware own access."""
from functools import partial, wraps
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.http import HttpResponseNotFound, QueryDict
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe
from accounts import email_signin, mfa_session
from core.frontend import compatibility_index

from .auth_state import project_auth_state
from .query_state import PipelineQuery, SORTS, STATUSES

AUTH_LINKS = {'sign_in': 'sign-in', 'email_sign_in': 'email-sign-in', 'continue_url': 'continue',
              'verify': 'verify', 'recovery': 'recovery', 'email_mfa': 'email-mfa', 'help': 'help',
              'enrollment_required': 'enrollment-required', 'existing': 'existing', 'disclosure': 'disclosure'}


def _positive_id(value):
    return (value.isascii() and value.isdigit() and len(value) <= 19
            and 0 < int(value) <= 2**63 - 1)


def _unsafe_text(value):
    return '\\' in value or any(unicodedata.category(char) == 'Cc' for char in value)


def safe_return(request):
    """Canonical navigation intent only; destination guards still authorize access.

    Decode query fields once, rejecting remaining escapes rather than guessing at
    nested encodings. No session state, private-object lookup or auth secrets.
    """
    values = request.GET.getlist('next')
    if len(values) != 1:
        return ''
    raw = values[0]
    if not raw or len(raw) > 4096 or '#' in raw or _unsafe_text(raw) or not raw.startswith('/app/'):
        return ''
    try:
        parsed = urlsplit(raw)
        if parsed.scheme or parsed.netloc or parsed.fragment or '%' in parsed.path:
            return ''
        match = resolve(parsed.path)
        if match.view_name not in {'web:home', 'web:pipeline', 'web:profile', 'web:preferences'}:
            return ''
        kwargs = match.kwargs
        if match.view_name == 'web:pipeline':
            if set(kwargs) != {'workspace_id'} or not _positive_id(str(kwargs['workspace_id'])):
                return ''
        elif kwargs:
            return ''
        path = reverse(match.view_name, kwargs=kwargs)
        if path != parsed.path or re.search(r'%(?![0-9a-fA-F]{2})', parsed.query):
            return ''
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True,
                          encoding='utf-8', errors='strict', max_num_fields=40)
    except (ValueError, UnicodeError, Resolver404):
        return ''
    allowed = ({'q', 'status', 'view', 'sort', 'archived', 'selected'} if match.view_name == 'web:pipeline'
               else {'workspace'} if match.view_name in {'web:profile', 'web:preferences'} else set())
    query = QueryDict('', mutable=True)
    for key, value in pairs:
        if (key not in allowed or _unsafe_text(key + value) or re.search(r'%[0-9a-fA-F]{2}', key + value)
                or (key != 'status' and key in query)):
            return ''
        if ((key in {'selected', 'workspace'} and not _positive_id(value))
                or (key == 'status' and value not in STATUSES)
                or (key == 'view' and value not in {'list', 'kanban'})
                or (key == 'sort' and value not in dict(SORTS))
                or (key == 'archived' and value not in {'0', '1'})):
            return ''
        query.appendlist(key, value)
    if not pairs:
        return path
    items = PipelineQuery.parse(query).items() if match.view_name == 'web:pipeline' else list(query.items())
    target = path + '?' + urlencode(items)
    return target if len(target) <= 4096 else ''


def _with_return(path, target):
    return path + '?' + urlencode({'next': target}) if target else path


def navigation(request):
    target = safe_return(request)
    return {key: _with_return(reverse('auth:' + name), target) for key, name in AUTH_LINKS.items()}


def auth_render(request, template, context=None):
    return render(request, template, {**(context or {}), 'auth_links': navigation(request)})


def ordinary_page(view, *, native_csp=True):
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
        if native_csp:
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


def phase_redirect(request, state):
    name = destination(state)
    if name == 'web:home':
        return redirect(safe_return(request) or reverse(name))
    return redirect(_with_return(reverse(name), safe_return(request)))


def methods(state):
    return {'can_totp': 'totp' in state.factors, 'can_recovery': 'recovery' in state.factors,
            'can_email': 'email' in state.factors}


@ordinary_page
def sign_in(request):
    state = presentation(request)
    if state.state not in ('anonymous', 'invalid'):
        return phase_redirect(request, state)
    return auth_render(request, 'web/auth/sign_in.html', {'restart': state.state == 'invalid',
                                                   'can_primary_email': email_signin.available()})


@ordinary_page
def email_sign_in(request):
    if not email_signin.available():
        return HttpResponseNotFound()
    state = presentation(request)
    if state.state not in ('anonymous', 'invalid'):
        return phase_redirect(request, state)
    return auth_render(request, 'web/auth/email_signin.html', {'restart': state.state == 'invalid'})


@ordinary_page
def continue_auth(request):
    state = presentation(request)
    # Routing compatibility with existing optional-MFA application admission only.
    # Presence of ANY pending marker wins; never create proof or alter the projection.
    if (not settings.MFA_REQUIRED and mfa_session.PENDING_KEY not in request.session
            and request.user.is_authenticated and request.user.is_active
            and request.session.get(SESSION_KEY) == str(request.user.pk)):
        return redirect(safe_return(request) or reverse('web:home'))
    return phase_redirect(request, state)


@partial(ordinary_page, native_csp=False)
def existing(request):
    # Existing renderer needs its established inline/CDN policy, not the native CSP.
    # The outer ordinary guard refuses gateway mode before any identity resolution.
    return compatibility_index(request, navigation(request)['continue_url'])


@ordinary_page
def verify(request):
    state = presentation(request)
    if state.state not in ('pending_mfa', 'verification_required') or 'totp' not in state.factors:
        return phase_redirect(request, state)
    return auth_render(request, 'web/auth/verify.html', methods(state))


def alternative(request, factor, template):
    state = presentation(request)
    if state.state not in ('pending_mfa', 'verification_required'):
        return phase_redirect(request, state)
    context = methods(state)
    if factor not in state.factors:
        return auth_render(request, 'web/auth/help.html', {**context, 'unavailable': True})
    return auth_render(request, template, context)


@ordinary_page
def recovery(request):
    return alternative(request, 'recovery', 'web/auth/recovery.html')


@ordinary_page
def email_mfa(request):
    return alternative(request, 'email', 'web/auth/email_mfa.html')


@ordinary_page
def disclosure(request):
    state = presentation(request)
    if state.state not in ('enrollment_required', 'verified'):
        return phase_redirect(request, state)
    # Non-sensitive shell only. Mutations and eligibility stay in existing APIs.
    return auth_render(request, 'web/auth/disclosure.html', {'disclosure_actor': request.user.pk})


@ordinary_page
def enrollment_required(request):
    state = presentation(request)
    if state.state != 'enrollment_required':
        return phase_redirect(request, state)
    return auth_render(request, 'web/auth/help.html', {'enrollment': True})


@ordinary_page
def help_page(request):
    state = presentation(request)
    return auth_render(request, 'web/auth/help.html', {**methods(state), 'unavailable': state.state in ('pending_mfa', 'verification_required')
                                                and 'totp' not in state.factors,
                                                'can_primary_email': state.state in ('anonymous', 'invalid')
                                                and email_signin.available()})
