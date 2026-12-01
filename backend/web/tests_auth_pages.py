"""Native auth presentation uses disposable cookies and the unchanged native APIs."""
from copy import deepcopy
from datetime import timedelta
import re
import time
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import SimpleLazyObject
from rest_framework.test import APIClient

from accounts import mfa, totp
from accounts.models import MfaDevice, SignInCode, EmailCode, MfaRecoveryCode, User, Workspace
from accounts.tests_mfa_login import make_enrolled
from . import auth_views

ROUTES = {name: '/auth/' + name + '/' for name in ('sign-in', 'continue', 'verify', 'help', 'enrollment-required', 'recovery')}
ROUTES['email-mfa'] = '/auth/verify/email/'
ROUTES['email-sign-in'] = '/auth/email/'
ROUTES['existing'] = '/auth/existing/'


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

    def test_disclosure_document_is_non_sensitive_and_read_only(self):
        self.login(self.plain)
        before = deepcopy(dict(self.client.session))
        for method in ('get', 'head', 'get'):
            response = getattr(self.client, method)('/auth/disclosure/?next=%2Fapp%2Faccount%2Fpreferences%2F')
            self.assertEqual(response.status_code, 200)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertIn("script-src 'self'", response['Content-Security-Policy'])
            self.assertNotIn('unsafe-inline', response['Content-Security-Policy'])
            if method != 'head':
                self.assertContains(response, 'id="disclosure-begin" disabled')
                self.assertContains(response, 'id="disclosure-material" hidden')
                self.assertContains(response, '/auth/continue/?next=%2Fapp%2Faccount%2Fpreferences%2F')
                self.assertNotContains(response, 'otpauth://')
                self.assertNotContains(response, 'recovery_codes')
                self.assertNotContains(response, 'window.JTH_DJANGO')
        self.assertEqual(dict(self.client.session), before)
        self.assertFalse(MfaDevice.objects.filter(user=self.plain).exists())
        self.assertFalse(MfaRecoveryCode.objects.filter(device__user=self.plain).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_disclosure_route_rejects_unsupported_and_inconsistent_states(self):
        self.assertRedirects(self.client.get('/auth/disclosure/'), '/auth/sign-in/', fetch_redirect_response=False)
        self.login(self.plain)
        for method in ('post', 'put', 'patch', 'delete', 'options'):
            self.assertEqual(getattr(self.client, method)('/auth/disclosure/').status_code, 405)
        self.login()  # Pending account B must not reuse authenticated setup account A.
        self.assertRedirects(self.client.get('/auth/disclosure/'), '/auth/sign-in/', fetch_redirect_response=False)
        with override_settings(JTH_GATEWAY=True):
            for method in ('get', 'head', 'post'):
                self.assertEqual(getattr(self.client, method)('/auth/disclosure/').status_code, 404)

    @override_settings(MFA_REQUIRED=False)
    def test_disclosure_optional_verified_identity_and_safe_return(self):
        self.login(self.plain)
        response = self.client.get('/auth/disclosure/?next=https://evil.example/')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'evil.example')
        self.assertFalse(MfaDevice.objects.filter(user=self.plain).exists())

    def test_legacy_resume_identity_probe_is_read_only_and_does_not_enroll_or_issue_codes(self):
        self.login(self.plain)
        before = dict(self.client.session)
        for _ in range(2):
            identity = self.client.get('/api/auth/me')
            self.assertEqual(identity.status_code, 200)
            self.assertEqual(identity.json()['id'], self.plain.pk)
            self.assertNotIn('workspaces', identity.json())
            self.assertIn('no-store', identity['Cache-Control'])
        self.assertEqual(dict(self.client.session), before)
        self.assertFalse(MfaDevice.objects.filter(user=self.plain).exists())
        self.assertFalse(MfaRecoveryCode.objects.filter(device__user=self.plain).exists())
        self.assertFalse(EmailCode.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def ordinary_snapshot(self, path='/auth/existing/'):
        import json
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        match = re.search(r'<script id="ordinary-auth-presentation" type="application/json">(.*?)</script>', response.content.decode())
        self.assertIsNotNone(match, 'Ordinary HTML must carry the current read-only server projection.')
        return json.loads(match.group(1))

    def test_conflicting_pending_actor_has_me_identity_but_invalid_fresh_presentation(self):
        self.login(self.plain)
        self.assertEqual(self.client.get('/api/auth/me').json()['id'], self.plain.pk)
        accepted = self.login()
        self.assertTrue(accepted.json()['mfa_required'])
        identity = self.client.get('/api/auth/me')
        self.assertEqual(identity.status_code, 200)
        self.assertEqual(identity.json()['id'], self.plain.pk)
        self.assertNotIn('workspaces', identity.json())
        self.assertEqual(self.client.session['mfa_pending']['uid'], self.user.pk)
        self.assertContains(self.client.get('/auth/sign-in/'), 'id="restart-guidance"')
        before = deepcopy(dict(self.client.session))
        key = self.client.session.session_key
        for path in ('/', '/auth/existing/'):
            snapshot = self.ordinary_snapshot(path)
            self.assertEqual(snapshot, {'v': 2, 'actor': self.plain.pk, 'phase': 'invalid', 'application_admitted': False, 'enrollment_disclosure_binding': None})
        self.assertEqual(dict(self.client.session), before)
        self.assertEqual(self.client.session.session_key, key)
        self.assertFalse(MfaDevice.objects.filter(user=self.plain).exists())
        self.assertFalse(MfaRecoveryCode.objects.filter(device__user=self.plain).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_ordinary_projection_rejects_bad_pending_without_cleanup_or_workspace_queries(self):
        self.login(self.plain)
        for marker in (None, 'malformed', {}, {'uid': self.plain.pk, 'ts': 0, 'primary_method': 'password'},
                       {'uid': self.user.pk, 'ts': int(time.time()), 'primary_method': 'password'}):
            session = self.client.session
            session['mfa_pending'] = marker
            session.save()
            before = deepcopy(dict(self.client.session))
            with self.subTest(marker=marker), CaptureQueriesContext(connection) as queries:
                snapshot = self.ordinary_snapshot()
                self.assertEqual(snapshot['phase'], 'invalid')
                self.assertFalse(snapshot['application_admitted'])
                self.assertEqual(snapshot['actor'], self.plain.pk)
            self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])
            self.assertEqual(dict(self.client.session), before)

    def test_fresh_ordinary_projection_tracks_enrollment_then_verified_without_issuing_material(self):
        self.login(self.plain)
        before = deepcopy(dict(self.client.session))
        for _ in range(2):
            snapshot = self.ordinary_snapshot()
            self.assertEqual(snapshot['phase'], 'enrollment_required')
            self.assertEqual(snapshot['actor'], self.plain.pk)
            self.assertFalse(snapshot['application_admitted'])
        self.assertEqual(dict(self.client.session), before)
        self.assertFalse(MfaDevice.objects.filter(user=self.plain).exists())
        self.client.force_login(self.user)
        session = self.client.session
        session['mfa_verified'] = True
        session.save()
        snapshot = self.ordinary_snapshot()
        self.assertEqual(snapshot['phase'], 'verified')
        self.assertTrue(snapshot['application_admitted'])
        self.assertEqual(snapshot['actor'], self.user.pk)

    @override_settings(MFA_REQUIRED=False)
    def test_optional_existing_admission_does_not_fabricate_verification(self):
        self.client.force_login(self.plain)
        before = dict(self.client.session)
        snapshot = self.ordinary_snapshot()
        self.assertEqual(snapshot['phase'], 'invalid')  # Existing projection intentionally has no invented enrollment phase.
        self.assertTrue(snapshot['application_admitted'])  # Existing optional-MFA admission remains supported.
        self.assertEqual(snapshot['actor'], self.plain.pk)
        self.assertNotIn('mfa_verified', self.client.session)
        self.assertEqual(dict(self.client.session), before)

    @override_settings(MFA_REQUIRED=False)
    def test_optional_admission_never_overrides_any_pending_marker(self):
        self.client.force_login(self.plain)
        for marker in (None, {}, {'uid': self.user.pk, 'ts': int(time.time()), 'primary_method': 'password'}):
            session = self.client.session
            session['mfa_pending'] = marker
            session.save()
            before = deepcopy(dict(self.client.session))
            snapshot = self.ordinary_snapshot()
            self.assertEqual(snapshot['phase'], 'invalid')
            self.assertFalse(snapshot['application_admitted'])
            self.assertEqual(dict(self.client.session), before)

    def test_expired_same_actor_pending_projection_is_read_only(self):
        self.client.force_login(self.user)
        session = self.client.session
        session['mfa_pending'] = {'uid': self.user.pk, 'ts': 0, 'primary_method': 'password'}
        session.pop('mfa_verified', None)
        session.save()
        before = deepcopy(dict(self.client.session))
        codes = MfaRecoveryCode.objects.filter(device__user=self.user).count()
        snapshot = self.ordinary_snapshot()
        self.assertEqual(snapshot['actor'], self.user.pk)
        self.assertEqual(snapshot['phase'], 'invalid')
        self.assertFalse(snapshot['application_admitted'])
        self.assertEqual(dict(self.client.session), before)
        self.assertEqual(MfaRecoveryCode.objects.filter(device__user=self.user).count(), codes)

    def test_named_routes_and_anonymous_navigation(self):
        targets = {'sign-in': 200, 'continue': 302, 'verify': 302, 'help': 200, 'enrollment-required': 302,
                   'recovery': 302, 'email-mfa': 302, 'existing': 200}
        for name, status in targets.items():
            url = reverse('auth:' + name)
            self.assertEqual(url, ROUTES[name])
            response = self.client.get(url)
            self.assertEqual(response.status_code, status)
            if status == 302:
                self.assertEqual(response['Location'], reverse('auth:sign-in'))
            self.assertIn('no-store', response['Cache-Control'])
            head = self.client.head(url)
            self.assertEqual((head.status_code, head.content), (status, b''))
        self.assertContains(self.client.get('/auth/existing/'), 'Existing Django interface')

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
        self.assertContains(response, 'Open authenticator setup')
        self.assertContains(response, 'href="/auth/disclosure/"')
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
        for fragment in ('web/shell.js', 'web/app.css', 'PRIVATE WORKSPACE', 'app-sidebar', 'password/reset'):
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
            for view in (auth_views.sign_in, auth_views.continue_auth, auth_views.verify, auth_views.help_page,
                         auth_views.enrollment_required, auth_views.recovery, auth_views.email_mfa,
                         auth_views.email_sign_in, auth_views.existing):
                self.assertEqual(view(request).status_code, 404)
        client = Client()
        for name in ROUTES:
            response = client.get(reverse('auth:' + name))
            self.assertEqual(response.status_code, 404)
            self.assertNotIn('X-JTH-Context', response)
            self.assertFalse(response.cookies)
        self.assertFalse(EmailCode.objects.exists())


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=True, MFA_EMAIL_CODES_ENABLED=True,
                   MFA_EMAIL_FROM='no-reply@example.test', EMAIL_SIGNIN_ENABLED=True, EMAIL_SIGNUP_OPEN=False,
                   AUTH_THROTTLE_RATES={}, MAILERS={'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}})
class AlternativePageTests(TestCase):
    post = AuthPageTests.post
    login = AuthPageTests.login

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient(enforce_csrf_checks=True)
        self.user, self.secret, self.codes = make_enrolled('native-alternatives')
        self.user.email = 'primary@example.test'
        self.user.save(update_fields=['email'])
        MfaDevice.objects.filter(user=self.user).update(email_codes_address='pinned@example.test')
        self.workspace = Workspace.objects.create(owner=self.user, name='PRIVATE ALTERNATIVE WORKSPACE')

    def send(self):
        response = self.post('/api/auth/mfa/email/send', {})
        self.assertEqual(response.status_code, 200)
        return re.search(r'code is (\d{6})', mail.outbox[-1].body).group(1)

    def primary_email(self):
        self.assertEqual(self.post('/api/auth/email/start', {'email': self.user.email}).status_code, 200)
        code = re.search(r'code is (\d{6})', mail.outbox[-1].body).group(1)
        response = self.post('/api/auth/email/verify', {'email': self.user.email, 'code': code})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['email_code_available'])

    def test_eligible_navigation_and_refresh_never_issue_codes_or_renew_pending(self):
        self.login()
        before = dict(self.client.session)
        device = MfaDevice.objects.get(user=self.user)
        for name in ('verify', 'recovery', 'email-mfa', 'help', 'email-mfa'):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(reverse('auth:' + name))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'PRIVATE ALTERNATIVE WORKSPACE')
            self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])
            for code in self.codes:
                self.assertNotContains(response, code)
            self.assertEqual(dict(self.client.session), before)
        self.assertContains(self.client.get(reverse('auth:verify')), reverse('auth:email-mfa'))
        self.assertContains(self.client.get(reverse('auth:verify')), reverse('auth:recovery'))
        self.assertFalse(EmailCode.objects.exists())
        self.assertEqual(len(mail.outbox), 0)
        device.refresh_from_db()
        self.assertEqual(device.failed_attempts, 0)
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 10)

    def test_recovery_is_server_validated_single_use_without_redisplay_or_regeneration(self):
        self.login()
        page = self.client.get(reverse('auth:recovery'))
        self.assertContains(page, 'data-auth-action="recovery"')
        self.assertNotContains(page, 'pattern=')
        invalid = self.post('/api/auth/mfa/verify', {'code': 'not-a-saved-code'})
        self.assertEqual((invalid.status_code, invalid.json()['code']), (401, 'mfa_invalid_code'))
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 1)
        before = self.client.session.session_key
        done = self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json()['mfa_method'], 'recovery')
        self.assertEqual(done.json()['recovery_codes_remaining'], 9)
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertEqual([w['id'] for w in done.json()['workspaces']], [self.workspace.pk])
        self.assertEqual(self.client.get(reverse('auth:continue'))['Location'], '/app/')
        self.post('/api/auth/logout', {})
        self.login()
        replay = self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        self.assertEqual((replay.status_code, replay.json()['code']), (401, 'mfa_invalid_code'))
        self.assertEqual(MfaRecoveryCode.objects.filter(device__user=self.user).count(), 10)
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 9)
        MfaRecoveryCode.objects.filter(device__user=self.user).update(used_at=timezone.now())
        self.assertNotContains(self.client.get(reverse('auth:verify')), reverse('auth:recovery'))
        unavailable = self.client.get(reverse('auth:recovery'))
        self.assertContains(unavailable, 'Verification is unavailable')
        self.assertNotContains(unavailable, 'auth-form')

    def test_email_send_and_verify_use_pinned_address_with_no_client_destination(self):
        self.login()
        response = self.post('/api/auth/mfa/email/send', {'address': 'attacker@example.test', 'email': 'attacker@example.test'})
        self.assertEqual((response.status_code, response.json()), (200, {'sent_to': 'p***@example.test'}))
        self.assertEqual(mail.outbox[-1].to, ['pinned@example.test'])
        code = re.search(r'code is (\d{6})', mail.outbox[-1].body).group(1)
        pending = dict(self.client.session['mfa_pending'])
        wrong = '000000' if code != '000000' else '111111'
        invalid = self.post('/api/auth/mfa/email/verify', {'code': wrong})
        self.assertEqual((invalid.status_code, invalid.json()['code']), (401, 'email_code_invalid'))
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 1)
        self.assertEqual(self.client.session['mfa_pending'], pending)
        done = self.post('/api/auth/mfa/email/verify', {'code': code})
        self.assertEqual((done.status_code, done.json()['mfa_method']), (200, 'email'))
        self.assertEqual([w['id'] for w in done.json()['workspaces']], [self.workspace.pk])
        self.assertIs(self.client.session['mfa_verified'], True)
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 0)
        self.post('/api/auth/logout', {})
        self.login()
        replay = self.post('/api/auth/mfa/email/verify', {'code': code})
        self.assertEqual((replay.status_code, replay.json()['code']), (401, 'email_code_invalid'))

    def test_resend_cooldown_and_request_throttle_preserve_state_and_counters(self):
        self.login()
        code = self.send()
        before = dict(self.client.session)
        response = self.post('/api/auth/mfa/email/send', {})
        self.assertEqual((response.status_code, response.json()['code']), (429, 'email_code_wait'))
        self.assertTrue(1 <= int(response['Retry-After']) <= 60)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(dict(self.client.session), before)
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 0)
        self.assertEqual(EmailCode.objects.get().attempts, 0)
        with override_settings(AUTH_THROTTLE_RATES={'mfa': '1/min'}):
            cache.clear()
            self.assertEqual(self.post('/api/auth/mfa/email/send', {}).json()['code'], 'email_code_wait')
            denied = self.post('/api/auth/mfa/email/verify', {'code': code})
            self.assertEqual((denied.status_code, denied.json()['code']), (429, 'throttled'))
            self.assertIn('Retry-After', denied)
        self.assertIsNone(EmailCode.objects.get().used_at)

    def test_expired_email_code_is_rejected_without_fabricating_attempt_counts(self):
        self.login()
        code = self.send()
        EmailCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        response = self.post('/api/auth/mfa/email/verify', {'code': code})
        self.assertEqual((response.status_code, response.json()['code']), (401, 'email_code_invalid'))
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 1)
        self.assertEqual(EmailCode.objects.get().attempts, 0)
        self.assertNotIn('workspaces', response.json())

    def test_email_primary_and_old_password_code_cannot_enable_emailed_second_factor(self):
        for required in (True, False):
            with self.subTest(required=required), override_settings(MFA_REQUIRED=required):
                self.client = APIClient(enforce_csrf_checks=True)
                self.login()
                EmailCode.objects.update(created_at=timezone.now() - timedelta(hours=2))
                old_code = self.send()
                self.primary_email()
                before = dict(self.client.session)
                device = MfaDevice.objects.get(user=self.user)
                row = EmailCode.objects.latest('pk')
                sent_count = len(mail.outbox)
                self.assertNotContains(self.client.get(reverse('auth:verify')), reverse('auth:email-mfa'))
                page = self.client.get(reverse('auth:email-mfa'))
                self.assertContains(page, 'Verification is unavailable')
                self.assertNotContains(page, 'email-send-form')
                self.assertNotContains(page, 'auth-form')
                for url in ('/api/auth/mfa/email/send', '/api/auth/mfa/email/verify'):
                    response = self.post(url, {'code': old_code, 'primary_method': 'password'})
                    self.assertEqual((response.status_code, response.json()['code']), (403, 'mfa_method_not_allowed'))
                row.refresh_from_db()
                device.refresh_from_db()
                self.assertIsNone(row.used_at)
                self.assertEqual((row.attempts, device.failed_attempts, len(mail.outbox)), (0, 0, sent_count))
                self.assertEqual(dict(self.client.session), before)
                # A fresh primary email code is subject to its unchanged resend cooldown.
                SignInCode.objects.update(created_at=timezone.now() - timedelta(hours=2))

    def test_missing_legacy_unknown_and_invalid_provenance_never_offers_email(self):
        self.login()
        original = dict(self.client.session['mfa_pending'])
        for method in (None, 'unknown', {}, 'email'):
            marker = {k: v for k, v in original.items() if k != 'primary_method'}
            if method is not None:
                marker['primary_method'] = method
            session = self.client.session
            session['mfa_pending'] = marker
            session.save()
            page = self.client.get(reverse('auth:email-mfa'))
            self.assertContains(page, 'Verification is unavailable')
            self.assertNotContains(page, 'email-send-form')
            for route in ('/api/auth/mfa/email/send', '/api/auth/mfa/email/verify'):
                response = self.post(route, {'code': '000000'})
                self.assertEqual((response.status_code, response.json()['code']), (403, 'mfa_method_not_allowed'))
            self.assertEqual(self.client.session['mfa_pending'], marker)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 0)

    def test_expired_and_malformed_attempts_require_restart_for_both_alternatives(self):
        self.login()
        original = dict(self.client.session['mfa_pending'])
        for marker in ({}, {**original, 'ts': int(time.time()) - 301}, None):
            for name in ('recovery', 'email-mfa'):
                session = self.client.session
                session['mfa_pending'] = marker
                session.save()
                response = self.client.get(reverse('auth:' + name), follow=True)
                self.assertContains(response, 'Start a fresh sign-in')
                self.assertLessEqual(len(response.redirect_chain), 1)
                self.assertEqual(self.client.session['mfa_pending'], marker)
        for route in ('/api/auth/mfa/verify', '/api/auth/mfa/email/verify'):
            response = self.post(route, {'code': self.codes[0]})
            self.assertEqual((response.status_code, response.json()['code']), (401, 'mfa_session_expired'))

    def test_account_switch_and_authenticated_without_password_provenance_fail_conservatively(self):
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(reverse('auth:verify')), reverse('auth:email-mfa'))
        self.assertNotContains(self.client.get(reverse('auth:email-mfa')), 'email-send-form')
        self.assertEqual(self.post('/api/auth/mfa/email/send', {}).json()['code'], 'mfa_method_not_allowed')
        session = self.client.session
        session['mfa_verified'] = True
        session.save()
        other, _, _ = make_enrolled('cross-account-alternative')
        self.post('/api/auth/login', {'username': other.username, 'password': 'pw123456'})
        for name in ('email-mfa', 'recovery'):
            self.assertContains(self.client.get(reverse('auth:' + name), follow=True), 'Start a fresh sign-in')
        self.assertNotIn('workspaces', self.client.get('/api/auth/me').json())
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)

    def test_lockout_is_shared_and_no_alternative_is_presented_as_a_bypass(self):
        self.login()
        code = self.send()
        MfaDevice.objects.filter(user=self.user).update(locked_at=timezone.now())
        for name in ('recovery', 'email-mfa'):
            response = self.client.get(reverse('auth:' + name))
            self.assertContains(response, 'account-wide verification lockout')
            self.assertNotContains(response, 'auth-form')
        for route, value in (('/api/auth/mfa/verify', self.codes[0]), ('/api/auth/mfa/email/verify', code)):
            response = self.post(route, {'code': value})
            self.assertEqual((response.status_code, response.json()['code']), (403, 'mfa_locked'))
        self.assertIsNone(EmailCode.objects.get().used_at)
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 10)

    def test_send_and_verify_still_require_csrf(self):
        self.login()
        for route in ('/api/auth/mfa/email/send', '/api/auth/mfa/email/verify', '/api/auth/mfa/verify'):
            response = self.client.post(route, {'code': self.codes[0]}, format='json')
            self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        self.assertFalse(EmailCode.objects.exists())
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 10)


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=True, EMAIL_SIGNIN_ENABLED=True,
                   EMAIL_SIGNUP_OPEN=True, ADMIN_ONLY_ACCOUNT_PROVISIONING=True,
                   EMAIL_SIGNIN_SATISFIES_MFA=False, MFA_EMAIL_CODES_ENABLED=True,
                   MFA_EMAIL_FROM='no-reply@example.test', AUTH_THROTTLE_RATES={},
                   MAILERS={'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}})
class PrimaryEmailPageTests(TestCase):
    post = AuthPageTests.post
    login = AuthPageTests.login

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient(enforce_csrf_checks=True)
        self.user, self.secret, self.codes = make_enrolled('native-primary')
        self.user.email = 'synthetic@example.test'
        self.user.save(update_fields=['email'])
        MfaDevice.objects.filter(user=self.user).update(email_codes_address='synthetic@example.test')
        self.plain = User.objects.create_user('native-primary-setup', email='setup@example.test', password='fixture-password')
        self.workspace = Workspace.objects.create(owner=self.user, name='PRIVATE PRIMARY WORKSPACE')
        self.url = reverse('auth:email-sign-in')

    def start(self, address=None):
        response = self.post('/api/auth/email/start', {'email': address or self.user.email})
        self.assertEqual((response.status_code, response.json()), (200, {'sent': True}))
        return re.search(r'code is (\d{6})', mail.outbox[-1].body).group(1)

    def verify(self, code, address=None):
        return self.post('/api/auth/email/verify', {'email': address or self.user.email, 'code': code})

    def test_feature_enabled_navigation_and_read_only_secret_free_page(self):
        self.assertEqual(self.url, '/auth/email/')
        for name in ('sign-in', 'help'):
            self.assertContains(self.client.get(reverse('auth:' + name)), self.url)
        before = dict(self.client.session)
        for method in ('get', 'head', 'get'):
            with CaptureQueriesContext(connection) as queries:
                response = getattr(self.client, method)(self.url)
            self.assertEqual(response.status_code, 200)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])
            if method == 'get':
                for fragment in ('data-auth-action="primary-email"', 'type="email"', 'autocomplete="email"',
                                 'autocomplete="one-time-code"', 'disabled', 'require JavaScript'):
                    self.assertContains(response, fragment)
                for fragment in (self.user.email, 'PRIVATE PRIMARY WORKSPACE', 'create an account', 'Sign up'):
                    self.assertNotContains(response, fragment)
            self.assertEqual(dict(self.client.session), before)
        self.assertFalse(SignInCode.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_feature_disabled_or_missing_sender_omits_links_and_refuses_before_identity(self):
        for values in ({'EMAIL_SIGNIN_ENABLED': False}, {'MFA_EMAIL_FROM': ''}):
            with self.subTest(values=values), override_settings(**values):
                self.assertEqual(self.client.get(self.url).status_code, 404)
                for name in ('sign-in', 'help'):
                    self.assertNotContains(self.client.get(reverse('auth:' + name)), self.url)
                request = RequestFactory().get(self.url)
                request.user = SimpleLazyObject(lambda: self.fail('Disabled page resolved identity'))
                self.assertEqual(auth_views.email_sign_in(request).status_code, 404)

    def test_unsafe_methods_are_rejected_even_when_feature_disabled(self):
        for enabled in (True, False):
            with override_settings(EMAIL_SIGNIN_ENABLED=enabled):
                for method in ('post', 'put', 'patch', 'delete', 'options'):
                    response = getattr(self.client, method)(self.url)
                    self.assertEqual((response.status_code, response['Allow']), (405, 'GET, HEAD'))
        self.assertFalse(SignInCode.objects.exists())

    def test_phase_routing_preserves_pending_enrollment_verified_and_invalid_state(self):
        self.login()
        before = dict(self.client.session)
        self.assertEqual(self.client.get(self.url)['Location'], reverse('auth:verify'))
        self.assertNotContains(self.client.get(reverse('auth:help')), self.url)
        self.assertEqual(dict(self.client.session), before)
        self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        self.assertEqual(self.client.get(self.url)['Location'], '/app/')
        self.post('/api/auth/logout', {})
        self.login(self.plain)
        self.assertEqual(self.client.get(self.url)['Location'], reverse('auth:enrollment-required'))
        self.post('/api/auth/logout', {})
        self.login()  # Establish a current cookie before mutating the disposable pending session.
        session = self.client.session
        session['mfa_pending'] = {'uid': self.user.pk, 'ts': int(time.time()) - 301}
        session.save()
        page = self.client.get(self.url)
        self.assertContains(page, 'session changed')
        self.assertNotContains(page, self.user.email)
        self.assertNotIn('workspaces', page.context)

    def test_existing_email_requires_independent_mfa_and_authorized_workspace_access(self):
        old_key = self.client.session.session_key
        done = self.verify(self.start())
        self.assertEqual(done.json(), {'mfa_required': True, 'passkey_available': False, 'email_code_available': False})
        self.assertEqual(self.client.session['mfa_pending']['primary_method'], 'email')
        self.assertEqual(self.client.get(self.url)['Location'], reverse('auth:verify'))
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 401)
        for path in ('/api/auth/mfa/email/send', '/api/auth/mfa/email/verify'):
            denied = self.post(path, {'code': '123456'})
            self.assertEqual((denied.status_code, denied.json()['code']), (403, 'mfa_method_not_allowed'))
        done = self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        self.assertEqual(done.status_code, 200)
        self.assertNotEqual(self.client.session.session_key, old_key)
        self.assertEqual([w['id'] for w in done.json()['workspaces']], [self.workspace.pk])
        self.assertEqual(self.client.get(reverse('auth:continue'))['Location'], '/app/')
        foreign = Workspace.objects.create(owner=self.plain, name='FOREIGN PRIMARY WORKSPACE')
        self.assertEqual(self.client.get(f'/app/w/{foreign.pk}/pipeline/').status_code, 404)

    def test_unenrolled_required_optional_and_accepted_primary_follow_existing_policy(self):
        for required, satisfies in ((True, False), (False, False), (True, True)):
            with self.subTest(required=required, satisfies=satisfies), override_settings(
                    MFA_REQUIRED=required, EMAIL_SIGNIN_SATISFIES_MFA=satisfies):
                self.client = APIClient(enforce_csrf_checks=True)
                SignInCode.objects.update(created_at=timezone.now() - timedelta(hours=2))
                done = self.verify(self.start(self.plain.email), self.plain.email)
                self.assertIs(done.json()['new_account'], False)
                target = '/auth/enrollment-required/' if required and not satisfies else '/app/'
                self.assertEqual(self.client.get(reverse('auth:continue'))['Location'], target)
                self.assertEqual('workspaces' in done.json(), not (required and not satisfies))
                self.assertEqual(self.client.get('/api/workspaces/').status_code, 403 if required and not satisfies else 200)

    def test_unknown_acknowledgment_never_provisions_under_hosted_policy(self):
        counts = (User.objects.count(), Workspace.objects.count())
        for address in (self.user.email, 'unknown@example.test'):
            response = self.post('/api/auth/email/start', {'email': address, 'signup_open': True,
                                                         'ADMIN_ONLY_ACCOUNT_PROVISIONING': False})
            self.assertEqual((response.status_code, response.json()), (200, {'sent': True}))
            self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.verify('123456', 'unknown@example.test').status_code, 401)
        self.assertEqual((User.objects.count(), Workspace.objects.count()), counts)
        self.assertFalse(self.client.get('/api/auth/options').json()['signup_open'])

    @override_settings(ADMIN_ONLY_ACCOUNT_PROVISIONING=False)
    def test_historical_development_signup_is_not_presented_as_hosted_capability(self):
        self.assertTrue(self.client.get('/api/auth/options').json()['signup_open'])
        self.assertNotContains(self.client.get(self.url), 'create an account')
        done = self.verify(self.start('development-only@example.test'), 'development-only@example.test')
        self.assertIs(done.json()['new_account'], True)  # Isolated development compatibility only.
        created = User.objects.get(email='development-only@example.test')
        self.assertEqual(created.workspaces.count(), 1)
        self.assertNotIn('workspaces', done.json())

    def test_invalid_expired_and_replayed_codes_preserve_guess_accounting(self):
        code = self.start()
        row = SignInCode.objects.get(address=self.user.email)
        wrong = '000000' if code != '000000' else '111111'
        self.assertEqual(self.verify(wrong).status_code, 401)
        row.refresh_from_db()
        self.assertEqual(row.attempts, 1)
        SignInCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.verify(code).status_code, 401)
        row.refresh_from_db()
        self.assertEqual(row.attempts, 1)
        SignInCode.objects.update(created_at=timezone.now() - timedelta(hours=2))
        fresh = self.start()
        self.assertEqual(self.verify(fresh).status_code, 200)
        self.assertEqual(self.verify(fresh).status_code, 401)
        self.assertEqual(User.objects.count(), 2)
        self.assertEqual(Workspace.objects.count(), 1)

    def test_csrf_resend_throttle_and_simulated_mail_failure_remain_authoritative(self):
        for path, data in (('/api/auth/email/start', {'email': self.user.email}),
                           ('/api/auth/email/verify', {'email': self.user.email, 'code': '123456'})):
            response = self.client.post(path, data, format='json')
            self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        code = self.start()
        sent = len(mail.outbox)
        again = self.post('/api/auth/email/start', {'email': self.user.email})
        self.assertEqual((again.status_code, again.json()['code']), (429, 'email_code_wait'))
        self.assertTrue(1 <= int(again['Retry-After']) <= 60)
        self.assertEqual(len(mail.outbox), sent)
        with override_settings(AUTH_THROTTLE_RATES={'email_signin': '1/min'}):
            cache.clear()
            self.assertEqual(self.post('/api/auth/email/start', {'email': self.user.email}).status_code, 429)
            self.assertEqual(self.verify(code).json()['code'], 'throttled')
        SignInCode.objects.update(created_at=timezone.now() - timedelta(hours=2))
        with mock.patch('accounts.email_signin.EmailMessage.send', side_effect=OSError('synthetic failure')):
            failure = self.post('/api/auth/email/start', {'email': self.user.email})
            unknown = self.post('/api/auth/email/start', {'email': 'unknown@example.test'})
        self.assertEqual((failure.status_code, failure.json()['code']), (502, 'email_code_send_failed'))
        self.assertEqual((unknown.status_code, unknown.json()), (200, {'sent': True}))

    def test_account_switching_never_exposes_previous_workspaces(self):
        self.login()
        self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        before = self.client.session.session_key
        done = self.verify(self.start(self.plain.email), self.plain.email)
        self.assertNotIn('workspaces', done.json())
        self.assertNotIn(self.workspace.name, str(done.json()))
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertEqual(self.client.get(reverse('auth:continue'))['Location'], reverse('auth:enrollment-required'))
        self.assertEqual(self.client.get(f'/app/w/{self.workspace.pk}/pipeline/').status_code, 302)


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=True)
class ContinuationTests(TestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.user = User.objects.create_user('continuation-owner', password='synthetic-password')
        self.workspace = Workspace.objects.create(owner=self.user, name='PRIVATE CONTINUATION WORKSPACE')
        self.pipeline = reverse('web:pipeline', kwargs={'workspace_id': self.workspace.pk})

    def target(self, value):
        return auth_views.safe_return(RequestFactory().get('/auth/continue/', {'next': value}))

    def verified(self):
        self.client.force_login(self.user)
        session = self.client.session
        session['mfa_verified'] = True
        session.save()

    def test_allowlisted_paths_and_pipeline_reserved_query_state_are_canonical(self):
        from urllib.parse import parse_qs, urlencode, urlsplit
        for path in ('/app/', '/app/account/profile/', '/app/account/preferences/', self.pipeline):
            self.assertEqual(self.target(path), path)
        term = 'A & B + # 50% Ω'
        raw = self.pipeline + '?' + urlencode([('q', term), ('status', 'applied'), ('status', 'drafted'),
                                              ('sort', 'quiet'), ('view', 'kanban'), ('archived', '1'), ('selected', '17')])
        result = self.target(raw)
        self.assertEqual(urlsplit(result).path, self.pipeline)
        self.assertEqual(parse_qs(urlsplit(result).query), {'q': [term], 'status': ['applied', 'drafted'],
                         'sort': ['quiet'], 'view': ['kanban'], 'archived': ['1'], 'selected': ['17']})
        self.assertEqual(self.target('/app/account/preferences/?workspace=7'), '/app/account/preferences/?workspace=7')

    def test_unsafe_malformed_nested_or_unsupported_return_destinations_are_rejected(self):
        cases = ['https://outside.example/app/', '//outside.example/app/', '///outside.example/app/',
                 '/auth/continue/', '/admin/', '/api/workspaces/', '/app/sign-out/',
                 f'/app/w/{self.workspace.pk}/applications/1/archive/', '/app/../admin/',
                 '/app/%2e%2e/admin/', '/app/%252fadmin/', '/app/\\outside', '/app/\n', '/app/#',
                 '/app/?next=/admin/', '/app/account/profile/?code=123456',
                 '/app/account/profile/?workspace=0', '/app/account/profile/?workspace=9223372036854775808',
                 self.pipeline + '?selected=bad', self.pipeline + '?archived=yes', self.pipeline + '?status=unsupported',
                 self.pipeline + '?sort=invalid', self.pipeline + '?view=invalid', self.pipeline + '?q=a&q=b',
                 self.pipeline + '?q=%252fadmin', self.pipeline + '?q=%0a', self.pipeline + '?q=%5c',
                 self.pipeline + '?q=%zz', self.pipeline + '?q=%FF', self.pipeline + '?missing',
                 self.pipeline + '?q=' + 'x' * 4096, self.pipeline + '?q=' + 'Ω' * 2000,
                 self.pipeline + '?' + '&'.join('status=applied' for _ in range(41))]
        for value in cases:
            with self.subTest(value=value[:100]):
                self.assertEqual(self.target(value), '')
        request = RequestFactory().get('/auth/continue/', {'next': ['/app/', '/app/account/profile/']})
        self.assertEqual(auth_views.safe_return(request), '')

    def test_anonymous_links_preserve_only_validated_navigation_and_never_read_workspaces(self):
        from urllib.parse import urlencode
        expected = '/auth/continue/?' + urlencode({'next': self.pipeline})
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/auth/sign-in/', {'next': self.pipeline})
        self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])
        self.assertEqual(response.context['auth_links']['continue_url'], expected)
        self.assertContains(response, 'data-auth-continue="' + expected + '"')
        self.assertNotContains(response, self.workspace.name)
        for route in ('/auth/sign-in/', '/auth/help/', '/auth/existing/'):
            page = self.client.get(route, {'next': 'https://outside.example/'})
            self.assertNotContains(page, 'outside.example')
        self.assertEqual(self.client.get('/auth/continue/', {'next': self.pipeline})['Location'],
                         '/auth/sign-in/?' + urlencode({'next': self.pipeline}))

    def test_verified_continuation_returns_to_target_but_does_not_authorize_foreign_workspace(self):
        self.verified()
        self.assertEqual(self.client.get('/auth/continue/', {'next': self.pipeline})['Location'], self.pipeline)
        self.assertEqual(self.client.get('/auth/continue/', {'next': '/admin/'})['Location'], '/app/')
        other = User.objects.create_user('foreign-return-owner')
        foreign = Workspace.objects.create(owner=other, name='FOREIGN RETURN WORKSPACE')
        url = reverse('web:pipeline', kwargs={'workspace_id': foreign.pk})
        response = self.client.get('/auth/continue/', {'next': url}, follow=True)
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, foreign.name, status_code=404)

    @override_settings(MFA_REQUIRED=False)
    def test_optional_existing_session_routes_without_manufacturing_verification(self):
        for enrolled in (False, True):
            if enrolled:
                self.user, _, _ = make_enrolled('optional-continuation')
            self.client.force_login(self.user)
            before = dict(self.client.session)
            self.assertEqual(self.client.get('/api/workspaces/').status_code, 200)
            self.assertEqual(self.client.get('/auth/continue/', {'next': '/app/account/profile/'})['Location'],
                             '/app/account/profile/')
            self.assertEqual(dict(self.client.session), before)
            self.assertNotIn('mfa_verified', self.client.session)

    @override_settings(MFA_REQUIRED=False)
    def test_any_pending_marker_blocks_optional_compatibility_without_cleanup(self):
        self.client.force_login(self.user)
        for marker in (None, {}, [], {'uid': self.user.pk, 'ts': time.time() - 301},
                       {'uid': self.user.pk + 1, 'ts': time.time()}):
            with self.subTest(marker=marker):
                session = self.client.session
                session['mfa_pending'] = marker
                session['mfa_verified'] = True
                session.save()
                before = dict(self.client.session)
                self.assertTrue(self.client.get('/auth/continue/')['Location'].startswith('/auth/sign-in/'))
                self.assertEqual(dict(self.client.session), before)

    def test_mandatory_enrollment_handoff_preserves_return_and_remains_read_only(self):
        from urllib.parse import urlencode
        self.client.force_login(self.user)
        before = dict(self.client.session)
        query = '?' + urlencode({'next': self.pipeline})
        self.assertEqual(self.client.get('/auth/continue/' + query)['Location'], '/auth/enrollment-required/' + query)
        page = self.client.get('/auth/enrollment-required/' + query)
        self.assertContains(page, '/auth/disclosure/' + query)
        self.assertNotContains(page, 'href="/"')
        compat = self.client.get('/auth/existing/' + query)
        self.assertContains(compat, '/auth/continue/' + query)
        self.assertFalse(MfaDevice.objects.filter(user=self.user).exists())
        self.assertEqual(dict(self.client.session), before)
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)

    def test_empty_workspace_handoff_does_not_create_records(self):
        self.workspace.delete()
        self.verified()
        page = self.client.get('/app/')
        self.assertContains(page, '/auth/existing/?next=/app/')
        self.assertContains(page, 'Open existing workspace creation')
        self.assertFalse(Workspace.objects.filter(owner=self.user).exists())

    def test_navigation_intent_is_independent_between_clients_without_session_pointer(self):
        first = self.client.get('/auth/sign-in/', {'next': self.pipeline})
        second = APIClient().get('/auth/sign-in/', {'next': '/app/account/preferences/'})
        self.assertNotEqual(first.context['auth_links']['continue_url'], second.context['auth_links']['continue_url'])
        self.assertNotIn('next', self.client.session)
        self.assertContains(self.client.get('/'), 'window.JTH_DJANGO = true;')
