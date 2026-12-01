"""Explicit same-origin entry; only allowlisted public frontend assets are served."""
from pathlib import Path

from django.conf import settings
from django.contrib.auth import SESSION_KEY, get_user_model
from django.http import FileResponse, Http404, HttpResponse
from django.utils.html import format_html, json_script
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

FRONTEND = Path(__file__).resolve().parents[2] / "_app" / "frontend"
ASSETS = {"api-client.js", "workspace-context.js", "gateway-session.js", "document-preview.js", "favicon.svg", "favicon.ico",
          "apple-touch-icon.png", "manifest.json", "icon-192.png", "icon-512.png"}


def _ordinary_presentation(request):
    """Rejection-only HTML context, from one current ordinary request.

    Reuse AUTH-01.2 and SEC-AUTH-02 without changing their policy or APIs. Never
    confuse a pending actor with the authenticated identity. The optional-MFA
    exception matches existing ordinary application admission, not MFA proof.
    """
    from accounts import mfa, mfa_session
    from accounts.serializers import authentication_user_data
    from web.auth_state import project_auth_state

    snapshot = {"v": 2, "actor": None, "phase": "invalid", "application_admitted": False,
                "enrollment_disclosure_binding": None}
    if settings.JTH_GATEWAY or getattr(request, 'gateway_lineage', None) is not None:
        return snapshot
    user = request.user
    bool(user.is_authenticated)  # Resolve through Django's existing authority, as native auth pages do.
    state = project_auth_state(request)
    snapshot['phase'] = state.state
    if (user.is_authenticated and user.is_active and type(user.pk) is int and user.pk > 0
            and request.session.get(SESSION_KEY) == str(user.pk)
            and get_user_model().objects.filter(pk=user.pk, is_active=True).exists()):
        snapshot['actor'] = user.pk
        pending = mfa_session.PENDING_KEY in request.session
        # 01.2 intentionally reports invalid for optional unenrolled/unverified
        # sessions; the existing ordinary/API policy still admits application GETs.
        optional = not settings.MFA_REQUIRED and not pending
        if not pending and state.state in ('enrollment_required', 'verified'):
            snapshot['enrollment_disclosure_binding'] = mfa.current_enrollment_disclosure(user, request.session.session_key)
        if not pending and (state.state in ('verified', 'verification_required') or optional):
            snapshot['application_admitted'] = 'workspaces' in authentication_user_data(request, user)
    return snapshot


def _ordinary_html(request):
    html = (FRONTEND / "index.html").read_text().replace(
        "<!-- DJANGO_FOUNDATION_BOOTSTRAP -->", '<script>window.JTH_DJANGO = true;</script>')
    # Ordinary renderer only: desktop/gateway retain their own bootstrap/guards.
    projection = json_script(_ordinary_presentation(request), 'ordinary-auth-presentation')
    head = ('<!-- ORDINARY_HISTORY_HEAD -->' + str(projection) +
            '<style>html{--jth-ordinary-history-css:ready}'
            '#ordinary-private-status{position:fixed;inset:0;box-sizing:border-box;'
            'width:100%;height:100%;max-width:none;max-height:none;margin:0;border:0;'
            'padding:clamp(24px,6vw,72px);overflow:auto;background:#111827;color:#fff;'
            'z-index:2147483647;isolation:isolate;contain:paint}'
            '#ordinary-private-status a{color:#bfdbfe;text-decoration:underline}'
            '#ordinary-private-status::backdrop{background:#111827}'
            'html[data-ordinary-private-history]:not([data-ordinary-private-history="live"]) '
            '#ordinary-private-status{display:block!important}'
            'html[data-ordinary-private-history]:not([data-ordinary-private-history="live"]) '
            'body>:not(#ordinary-private-status){display:none!important}'
            'html[data-ordinary-private-history="live"] #ordinary-private-status{display:none!important}</style>'
            '<script src="/static/web/private_history.js" data-private-legacy="true"></script>'
            '<!-- /ORDINARY_HISTORY_HEAD -->')
    status = ('<!-- ORDINARY_HISTORY_STATUS -->'
              '<dialog id="ordinary-private-status" aria-label="Session privacy">'
              '<p role="status" aria-live="polite">This interface requires JavaScript. Private content is concealed until it is ready.</p>'
              '<p><a href="/auth/continue/">Check session and continue</a> '
              '<a href="/auth/sign-in/">Sign-in guidance</a></p></dialog>'
              '<!-- /ORDINARY_HISTORY_STATUS -->')
    return html.replace('<html lang="en">', '<html lang="en" data-ordinary-private-history="starting">', 1).replace(
        '<head>', '<head>' + head, 1).replace('<body>', '<body>' + status, 1)


@require_GET
@never_cache
def index(request):
    return HttpResponse(_ordinary_html(request))


def compatibility_index(request, continue_url):
    """Existing ordinary interface, mounted only by an explicit user action.

    Required-enrollment bootstrapping in DjangoFoundation can POST on mount. Defer
    that existing component so GET/HEAD never starts it. Do not change the shared
    source, API transport, enrollment flow or gateway renderer.
    """
    html = _ordinary_html(request)
    mount = 'if (!window.jthGatewaySession?.ended && !window.jthOrdinaryPrivacy?.retired) applicationRoot.render(<ErrorBoundary>{window.JTH_DJANGO === true ? <DjangoFoundation /> : <App />}</ErrorBoundary>);'
    if html.count(mount) != 1 or html.count('<body>') != 1:
        raise RuntimeError('Existing interface mount boundary changed.')
    gate = '''const compatibilityStart = document.getElementById("compatibility-start");
compatibilityStart.disabled = false;
compatibilityStart.addEventListener("click", () => {
  if (window.jthOrdinaryPrivacy?.retired) return;
  compatibilityStart.disabled = true;
  compatibilityStart.hidden = true;
  document.getElementById("compatibility-status").textContent = "Existing interface opened. Complete its workflow before returning.";
  %s
}, {once:true});''' % mount
    banner = format_html(
        '<section class="auth-card" aria-label="Existing Django interface" style="margin:16px auto;width:calc(100% - 32px);max-width:640px">'
        '<h1>Existing Django interface</h1>'
        '<p>Open the existing interface to complete setup, use account security or create a workspace. '
        'Save any recovery codes before returning. Leaving does not cancel a pending sign-in.</p>'
        '<button id="compatibility-start" class="btn" type="button" disabled>Open existing interface</button>'
        '<p id="compatibility-status" role="status" aria-live="polite"></p>'
        '<p><a id="compatibility-return" href="{}">Check state and return to Django application</a></p>'
        '<noscript><p>The existing interface requires JavaScript. Use the return link for native sign-in guidance.</p></noscript>'
        '</section>', continue_url)
    return HttpResponse(html.replace(mount, gate).replace('<body>', '<body>' + str(banner), 1))


@require_GET
def asset(request, name):
    if name not in ASSETS:
        raise Http404
    return FileResponse((FRONTEND / name).open("rb"))
