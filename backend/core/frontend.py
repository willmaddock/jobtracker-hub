"""Explicit same-origin entry; only allowlisted public frontend assets are served."""
from pathlib import Path

from django.http import FileResponse, Http404, HttpResponse
from django.utils.html import format_html
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

FRONTEND = Path(__file__).resolve().parents[2] / "_app" / "frontend"
ASSETS = {"api-client.js", "workspace-context.js", "gateway-session.js", "document-preview.js", "favicon.svg", "favicon.ico",
          "apple-touch-icon.png", "manifest.json", "icon-192.png", "icon-512.png"}


def _ordinary_html():
    return (FRONTEND / "index.html").read_text().replace(
        "<!-- DJANGO_FOUNDATION_BOOTSTRAP -->", '<script>window.JTH_DJANGO = true;</script>')


@require_GET
@never_cache
def index(request):
    return HttpResponse(_ordinary_html())


def compatibility_index(request, continue_url):
    """Existing ordinary interface, mounted only by an explicit user action.

    Required-enrollment bootstrapping in DjangoFoundation can POST on mount. Defer
    that existing component so GET/HEAD never starts it. Do not change the shared
    source, API transport, enrollment flow or gateway renderer.
    """
    html = _ordinary_html()
    mount = 'if (!window.jthGatewaySession?.ended) applicationRoot.render(<ErrorBoundary>{window.JTH_DJANGO === true ? <DjangoFoundation /> : <App />}</ErrorBoundary>);'
    if html.count(mount) != 1 or html.count('<body>') != 1:
        raise RuntimeError('Existing interface mount boundary changed.')
    gate = '''const compatibilityStart = document.getElementById("compatibility-start");
compatibilityStart.disabled = false;
compatibilityStart.addEventListener("click", () => {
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
