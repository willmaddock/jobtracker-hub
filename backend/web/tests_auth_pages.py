"""Native auth presentation uses disposable cookies and the unchanged native APIs."""
from copy import deepcopy
import time
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.functional import SimpleLazyObject
from rest_framework.test import APIClient

from accounts import mfa, totp
from accounts.models import MfaDevice, SignInCode, EmailCode, User, Workspace
from accounts.tests_mfa_login import make_enrolled
from . import auth_views

ROUTES = ('sign-in', 'continue', 'verify', 'help', 'enrollment-required')


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=True, AUTH_THROTTLE_RATES={},
                   MAILERS={'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}})
class AuthPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient(enforce_csrf_checks=True)
        self.user, self.secret, self.codes = make_enrolled('native-auth')
        self.plain = User.objects.create_user('needs-setup', password='fixture-password')
        self.workspace = Workspace.objects.create(owner=self.user, name='PRIVATE WORKSPACE CANARY')

    def post(self, route, data):
        csrf = self.client.get('/api/auth/csrf').json()['csrfToken']
        return self.client.post(route, data, format='json', HTTP_X_CSRFTOKEN=csrf)

    def login(self, user=None):
        user = user or self.user
        return self.post('/api/auth/login', {'username': user.username,
                         'password': 'pw123456' if user.pk == self.user.pk else 'fixture-password'})

    def test_named_routes_and_anonymous_navigation(self):
        targets = {'sign-in': 200, 'continue': 302, 'verify': 302, 'help': 200, 'enrollment-required': 302}
        for name, status in targets.items():
            url = reverse('auth:' + name)
            self.assertEqual(url, '/auth/' + name + '/')
            response = self.client.get(url)
            self.assertEqual(response.status_code, status)
            if status == 302:
                self.assertEqual(response['Location'], reverse('auth:sign-in'))
            self.assertIn('no-store', response['Cache-Control'])
            head = self.client.head(url)
            self.assertEqual((head.status_code, head.content), (status, b''))
        self.assertEqual(self.client.get('/auth/existing/').status_code, 404)

    def test_only_get_and_head_are_supported_without_mutations(self):
        for name in ROUTES:
            for method in ('post', 'put', 'patch', 'delete', 'options'):
                response = getattr(self.client, method)(reverse('auth:' + name))
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response['Allow'], 'GET, HEAD')
        self.assertFalse(SignInCode.objects.exists())
        self.assertFalse(EmailCode.objects.exists())
        self.assertFalse(MfaDevice.objects.filter(user=self.plain).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_lazy_identity_is_resolved_before_projection(self):
        request = RequestFactory().get('/auth/sign-in/')
        request.session = {}
        request.user = SimpleLazyObject(lambda: AnonymousUser())
        original = auth_views.project_auth_state
        def inspect(req):
            self.assertFalse(req.user.is_authenticated)
            from django.utils.functional import empty
            self.assertIsNot(req.user._wrapped, empty)
            return original(req)
        with mock.patch.object(auth_views, 'project_auth_state', side_effect=inspect) as projection:
            self.assertEqual(auth_views.sign_in(request).status_code, 200)
        projection.assert_called_once()

    def test_pending_totp_and_refresh_do_not_touch_authority_or_read_workspaces(self):
        self.assertEqual(self.login().json(), {'mfa_required': True, 'passkey_available': False, 'email_code_available': False})
        before = dict(self.client.session)
        key = self.client.session.session_key
        for _ in range(2):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(reverse('auth:verify'))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'PRIVATE WORKSPACE CANARY')
            self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])
            self.assertEqual(dict(self.client.session), before)
            self.assertEqual(self.client.session.session_key, key)
        self.assertEqual(self.client.get(reverse('auth:sign-in'))['Location'], reverse('auth:verify'))
        self.assertEqual(self.client.get(reverse('auth:continue'))['Location'], reverse('auth:verify'))
        self.assertEqual(self.client.get('/app/').status_code, 302)
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 401)

    def test_required_enrollment_handoff_is_read_only_and_points_to_ordinary_root(self):
        self.assertTrue(self.login(self.plain).json()['mfa_enrollment_required'])
        before = dict(self.client.session)
        for name in ('sign-in', 'continue', 'verify'):
            response = self.client.get(reverse('auth:' + name))
            self.assertEqual(response['Location'], reverse('auth:enrollment-required'))
        response = self.client.get(reverse('auth:enrollment-required'))
        self.assertContains(response, 'Open existing setup interface')
        self.assertContains(response, 'href="/"')
        self.assertNotContains(response, 'auth-form')
        self.assertEqual(dict(self.client.session), before)
        self.assertFalse(MfaDevice.objects.filter(user=self.plain).exists())
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)
        self.assertEqual(self.client.get('/app/account/profile/').status_code, 302)

    def test_authenticated_unverified_identity_reaches_verification_without_application_access(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('auth:continue'))['Location'], reverse('auth:verify'))
        self.assertEqual(self.client.get(reverse('auth:verify')).status_code, 200)
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)
        self.assertNotIn('workspaces', self.client.get('/api/auth/me').json())

    def test_invalid_and_expired_attempts_have_restart_guidance_without_redirect_loops(self):
        self.login()
        original = dict(self.client.session['mfa_pending'])
        for marker in (None, {}, {**original, 'ts': int(time.time()) - 301}, {**original, 'uid': self.plain.pk}):
            session = self.client.session
            session['mfa_pending'] = deepcopy(marker)
            session.save()
            response = self.client.get(reverse('auth:verify'), follow=True)
            self.assertEqual(len(response.redirect_chain), 1)
            self.assertContains(response, 'Start a fresh sign-in')
            self.assertContains(response, 'expired or the session changed')
            self.assertEqual(self.client.session['mfa_pending'], marker)
            self.assertIsNot(self.client.session.get('mfa_verified'), True)

    def test_contradictory_or_cross_account_state_does_not_render_verification(self):
        self.login()
        session = self.client.session
        session['mfa_verified'] = True
        session.save()
        self.assertContains(self.client.get(reverse('auth:sign-in')), 'Start a fresh sign-in')
        # A remains authenticated while ordinary Django accepts B's primary credentials.
        self.client = APIClient(enforce_csrf_checks=True)
        self.login()
        self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        other, _, _ = make_enrolled('other-native')
        self.post('/api/auth/login', {'username': other.username, 'password': 'pw123456'})
        response = self.client.get(reverse('auth:continue'), follow=True)
        self.assertContains(response, 'Start a fresh sign-in')
        self.assertContains(response, 'switching accounts')
        self.assertNotContains(response, 'name="code"')
        self.assertNotIn('workspaces', self.client.get('/api/auth/me').json())

    def test_locked_device_has_help_not_an_unavailable_totp_form(self):
        self.login()
        from django.utils import timezone
        MfaDevice.objects.filter(user=self.user).update(locked_at=timezone.now())
        response = self.client.get(reverse('auth:verify'), follow=True)
        self.assertContains(response, 'Verification is unavailable')
        self.assertNotContains(response, 'auth-form')

    def test_verified_navigation_is_fixed_and_foreign_workspace_stays_private(self):
        self.login()
        old_key = self.client.session.session_key
        done = self.post('/api/auth/mfa/verify', {'code': totp.totp_at(self.secret, time.time())})
        self.assertEqual(done.status_code, 200)
        self.assertNotEqual(self.client.session.session_key, old_key)
        for name in ('sign-in', 'continue', 'verify', 'enrollment-required'):
            response = self.client.get(reverse('auth:' + name) + '?next=https://evil.example/&state=anonymous')
            self.assertEqual(response['Location'], '/app/')
        self.assertEqual(self.client.get(f'/app/w/{self.workspace.pk}/pipeline/').status_code, 200)
        foreign = Workspace.objects.create(owner=self.plain, name='FOREIGN')
        self.assertEqual(self.client.get(f'/app/w/{foreign.pk}/pipeline/').status_code, 404)

    @override_settings(MFA_REQUIRED=False)
    def test_optional_password_completion_uses_existing_policy_marker(self):
        self.assertEqual(self.login(self.plain).status_code, 200)
        self.assertIs(self.client.session['mfa_verified'], True)
        self.assertEqual(self.client.get(reverse('auth:continue'))['Location'], '/app/')

    def test_password_and_totp_failures_preserve_api_contracts_and_counters(self):
        response = self.client.post('/api/auth/login', {'username': self.user.username, 'password': 'pw123456'}, format='json')
        self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        bad = self.post('/api/auth/login', {'username': self.user.username, 'password': 'wrong'})
        self.assertEqual((bad.status_code, bad.json()['code']), (401, 'invalid_credentials'))
        self.login()
        pending = dict(self.client.session['mfa_pending'])
        bad = self.post('/api/auth/mfa/verify', {'code': 'invalid'})
        self.assertEqual((bad.status_code, bad.json()['code']), (401, 'mfa_invalid_code'))
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 1)
        self.assertEqual(self.client.session['mfa_pending'], pending)
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 10)

    def test_auth_shell_has_no_workspace_navigation_or_unsafe_form_fallback(self):
        response = self.client.get(reverse('auth:sign-in'))
        for fragment in ('web/shell.js', 'web/app.css', 'PRIVATE WORKSPACE', 'app-sidebar', 'password/reset', '/auth/existing/'):
            self.assertNotContains(response, fragment)
        for fragment in ('web/theme.js', 'web/tokens.css', 'web/auth_client.js', 'disabled', 'autocomplete="current-password"',
                         'autocomplete="username"', 'aria-pressed="false"', 'role="alert"', 'role="status"', 'require JavaScript'):
            self.assertContains(response, fragment)
        self.assertIn("frame-ancestors 'none'", response['Content-Security-Policy'])
        self.assertEqual(response['Referrer-Policy'], 'no-referrer')
        self.assertNotIn('csrftoken', response.cookies)  # CSRF acquisition waits for deliberate submission.

    @override_settings(JTH_GATEWAY=True)
    def test_gateway_refusal_precedes_private_identity_and_projection(self):
        def forbidden():
            raise AssertionError('Gateway private identity resolved by native auth page')
        request = RequestFactory().get('/auth/sign-in/')
        request.user = SimpleLazyObject(forbidden)
        with mock.patch.object(auth_views, 'project_auth_state', side_effect=AssertionError('Gateway projection')):
            for view in (auth_views.sign_in, auth_views.continue_auth, auth_views.verify, auth_views.help_page, auth_views.enrollment_required):
                self.assertEqual(view(request).status_code, 404)
        client = Client()
        for name in ROUTES:
            response = client.get(reverse('auth:' + name))
            self.assertEqual(response.status_code, 404)
            self.assertNotIn('X-JTH-Context', response)
            self.assertFalse(response.cookies)
        self.assertFalse(EmailCode.objects.exists())
