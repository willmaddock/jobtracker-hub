from django.test import SimpleTestCase
from core.frontend import FRONTEND


class FrontendEntryTests(SimpleTestCase):
    def test_ordinary_setup_delegates_before_issuance_without_changing_gateway_bootstrap(self):
        for path in ('/', '/auth/existing/'):
            page = self.client.get(path)
            self.assertContains(page, 'function openOrdinaryDisclosure()')
            self.assertContains(page, 'if (ordinaryDisclosure) { setPhase("disclosure"); return; }')
            self.assertContains(page, 'if (ordinaryDisclosure) { openOrdinaryDisclosure(); return; }')
            self.assertContains(page, 'const ordinaryDisclosure = window.JTH_DJANGO === true && window.JTH_GATEWAY !== true && window.JTH_GATEWAY_LOGIN !== true && !window.jthGatewaySession;')
            self.assertNotContains(page, 'src="/static/web/auth_disclosure.js"')

    def test_compatibility_renderer_is_explicit_passive_and_keeps_root_unchanged(self):
        root = self.client.get('/')
        expected = (FRONTEND / 'index.html').read_text().replace(
            '<!-- DJANGO_FOUNDATION_BOOTSTRAP -->', '<script>window.JTH_DJANGO = true;</script>')
        # Remove only ordinary injected privacy regions to preserve the source/render contract.
        import re
        rendered = re.sub(r'<!-- ORDINARY_HISTORY_(HEAD|STATUS) -->.*?<!-- /ORDINARY_HISTORY_\1 -->', '', root.content.decode())
        self.assertEqual(rendered.replace(' data-ordinary-private-history="starting"', ''), expected)
        page = self.client.get('/auth/existing/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="compatibility-start"')
        self.assertContains(page, 'compatibilityStart.addEventListener("click"')
        self.assertContains(page, 'id="compatibility-return" href="/auth/continue/"')
        self.assertContains(page, 'src="/api-client.js"')
        self.assertContains(page, 'https://cdnjs.cloudflare.com/')
        self.assertNotIn('Content-Security-Policy', page)
        self.assertIn("script-src 'self'", self.client.get('/auth/sign-in/')['Content-Security-Policy'])
        self.assertIn('no-store', page['Cache-Control'])
        self.assertEqual(page['Referrer-Policy'], 'no-referrer')
        self.assertEqual(self.client.head('/auth/existing/').content, b'')

    def test_ordinary_privacy_guard_is_early_and_compatibility_stays_deliberate(self):
        for path in ('/', '/auth/existing/'):
            response = self.client.get(path)
            html = response.content.decode()
            self.assertIn('data-private-legacy="true"', html)
            self.assertIn('data-ordinary-private-history="starting"', html)
            self.assertLess(html.index('/static/web/private_history.js'), html.index('id="root"'))
            self.assertIn('id="ordinary-private-status"', html)
            self.assertIn('/auth/continue/', html)
            self.assertIn('no-store', response['Cache-Control'])
        source = (FRONTEND / 'index.html').read_text()
        self.assertIn('jthOrdinaryPrivacy', source)
        self.assertIn('applicationRoot.unmount()', source)

    def test_explicit_django_entry_and_legacy_source(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "window.JTH_DJANGO = true;")
        self.assertContains(response, "<DjangoFoundation /> : <App />")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn("window.JTH_DJANGO = true;", (FRONTEND / "index.html").read_text())

    def test_only_public_assets(self):
        for name in ("api-client.js", "workspace-context.js", "favicon.svg"):
            response = self.client.get("/" + name)
            self.assertEqual(response.status_code, 200)
            response.close()
        self.assertEqual(self.client.get("/api.py").status_code, 404)
        self.assertEqual(self.client.get("/../api.py").status_code, 404)

    def test_security_panel_can_set_up_the_authenticator_app(self):
        """Passkeys and emailed codes need an authenticator app, so the Security dialog must offer to
        set one up (users who sign in by emailed code are never prompted at login)."""
        html = (FRONTEND / "index.html").read_text()
        panel = html[html.index("function SecurityPanel("):html.index("function CodeBoxes(")]
        self.assertIn("/api/auth/mfa/status", panel)
        self.assertIn("/api/auth/mfa/enroll/begin", panel)
        self.assertIn("/api/auth/mfa/enroll/confirm", panel)
        self.assertIn("Set up authenticator app", panel)
        self.assertNotIn("is not available from this screen yet", panel)
        # "Two-step verification is on" is only shown for an enrolled account, never unconditionally.
        self.assertEqual(panel.count("Two-step verification is on"), 2)
        self.assertEqual(panel.count("enrolled ? <p>Two-step verification is on"), 2)
