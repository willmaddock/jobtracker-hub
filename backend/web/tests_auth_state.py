"""Presentation hints never establish authentication or mutate its authority.

All users, codes, sessions and mail are disposable. Real native APIs establish the
principal phases; malformed records model persisted legacy/inconsistent state.
"""
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict
import json
import re
import time
from types import MappingProxyType, SimpleNamespace
from unittest import mock

from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.functional import SimpleLazyObject, empty
from rest_framework.request import Request
from rest_framework.test import APIClient

from accounts import mfa_session
from accounts.models import EmailCode, MfaDevice, MfaRecoveryCode, PasskeyCredential, SignInCode, User
from accounts.tests_mfa_login import HttpMixin, make_enrolled
from gateway import session_context as ctx
from gateway.models import GatewaySessionLineage

from .auth_state import AuthPresentation, project_auth_state


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=True, MFA_EMAIL_CODES_ENABLED=True,
    MFA_EMAIL_FROM='no-reply@example.test', EMAIL_SIGNIN_ENABLED=True, EMAIL_SIGNUP_OPEN=False,
    WEBAUTHN_RP_ID='localhost', WEBAUTHN_ORIGIN='https://localhost:8443',
    MAILERS={'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}})
class AuthStateTests(HttpMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, self.secret, self.codes = make_enrolled('presentation')
        self.user.email = 'presentation@example.test'
        self.user.save(update_fields=['email'])
        self.device = MfaDevice.objects.get(user=self.user)
        self.device.email_codes_address = self.user.email
        self.device.save(update_fields=['email_codes_address'])
        self.plain = User.objects.create_user('unenrolled', password='pw123456')
        self.client = APIClient(enforce_csrf_checks=True)
        self.factory = RequestFactory()

    def request(self):
        request = self.factory.get('/')
        request.session = self.client.session
        request.user = get_user(request)  # establish identity before projection
        return request

    def pending(self, **changes):
        return {'uid': self.user.pk, 'ts': int(time.time()), 'primary_method': 'password', **changes}

    def synthetic(self, pending, *, user=None, extra=None):
        # A read-only session also catches attempts to clear expired pending state.
        data = {'mfa_pending': pending, **(extra or {})}
        return SimpleNamespace(user=user or AnonymousUser(), session=MappingProxyType(data))

    def email_primary(self):
        self.assertEqual(self.post('/api/auth/email/start', {'email': self.user.email}).status_code, 200)
        code = re.search(r'code is (\d{6})', mail.outbox[-1].body).group(1)
        done = self.post('/api/auth/email/verify', {'email': self.user.email, 'code': code})
        self.assertEqual(done.status_code, 200, done.content)

    def test_anonymous_has_no_factors(self):
        self.assertEqual(project_auth_state(self.request()), AuthPresentation('anonymous'))

    def test_verified_required_session_uses_existing_marker(self):
        self.assertEqual(self.login(self.user.username).status_code, 200)
        self.assertEqual(self.post('/api/auth/mfa/verify', {'code': self.codes[0]}).status_code, 200)
        self.assertEqual(project_auth_state(self.request()), AuthPresentation('verified'))

    @override_settings(MFA_REQUIRED=False)
    def test_optional_unenrolled_native_login_already_sets_verified_marker(self):
        self.assertEqual(self.login(self.plain.username).status_code, 200)
        self.assertIs(self.client.session['mfa_verified'], True)
        self.assertEqual(project_auth_state(self.request()), AuthPresentation('verified'))

    def test_me_success_does_not_prove_required_enrollment_is_complete(self):
        self.assertEqual(self.login(self.plain.username).status_code, 200)
        self.assertEqual(self.client.get('/api/auth/me').status_code, 200)
        self.assertEqual(project_auth_state(self.request()), AuthPresentation('enrollment_required'))
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)
        self.assertEqual(self.client.get('/app/account/profile/').status_code, 302)
        self.assertNotIn('mfa_verified', self.client.session)
        self.assertFalse(MfaDevice.objects.filter(user=self.plain).exists())

    def test_authenticated_enrolled_unverified_sessions_never_infer_password_primary(self):
        self.client.force_login(self.user)
        for required in (False, True):
            with self.subTest(required=required), override_settings(MFA_REQUIRED=required):
                self.assertEqual(self.client.get('/api/auth/me').status_code, 200)
                state = project_auth_state(self.request())
                self.assertEqual(state, AuthPresentation('verification_required', ('totp', 'recovery')))
                self.assertNotIn('mfa_verified', self.client.session)
                if required:
                    self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)

    @override_settings(MFA_REQUIRED=False)
    def test_optional_unenrolled_session_without_proof_is_conservative(self):
        self.client.force_login(self.plain)
        self.assertEqual(project_auth_state(self.request()), AuthPresentation('invalid'))
        self.assertNotIn('mfa_verified', self.client.session)

    def test_password_primary_pending_offers_only_enrolled_eligible_factors(self):
        for required in (False, True):
            with self.subTest(required=required), override_settings(MFA_REQUIRED=required):
                self.assertEqual(self.login(self.user.username).status_code, 200)
                self.assertEqual(project_auth_state(self.request()),
                    AuthPresentation('pending_mfa', ('totp', 'recovery', 'email')))
                self.assertEqual(self.client.get('/api/auth/me').status_code, 401)
                self.assertEqual(self.client.get('/api/workspaces/').status_code, 401)

    def test_email_primary_projection_and_both_endpoints_keep_sec_auth01_denial(self):
        self.email_primary()
        request = self.request()
        pending = deepcopy(dict(request.session))
        self.assertEqual(project_auth_state(request), AuthPresentation('pending_mfa', ('totp', 'recovery')))
        self.assertEqual(dict(request.session), pending)
        messages = len(mail.outbox)
        for url in ('/api/auth/mfa/email/send', '/api/auth/mfa/email/verify'):
            denied = self.post(url, {'code': '123456', 'primary_method': 'password'})
            self.assertEqual((denied.status_code, denied.json()['code']), (403, 'mfa_method_not_allowed'))
        self.assertEqual(len(mail.outbox), messages)
        self.assertFalse(EmailCode.objects.exists())
        self.device.refresh_from_db()
        self.assertEqual(self.device.failed_attempts, 0)
        self.assertEqual(self.client.get('/api/auth/me').status_code, 401)

    def test_password_primary_projection_does_not_prevent_eligible_email_completion(self):
        self.login(self.user.username)
        self.assertIn('email', project_auth_state(self.request()).factors)
        self.assertEqual(self.post('/api/auth/mfa/email/send').status_code, 200)
        code = re.search(r'code is (\d{6})', mail.outbox[-1].body).group(1)
        done = self.post('/api/auth/mfa/email/verify', {'code': code})
        self.assertEqual((done.status_code, done.json()['mfa_method']), (200, 'email'))
        self.assertEqual(project_auth_state(self.request()), AuthPresentation('verified'))

    def test_missing_legacy_unknown_or_malformed_primary_hides_only_email(self):
        for method in ('email', 'unknown', '', None, True, 1, ['password'], {'method': 'password'}):
            with self.subTest(method=method):
                request = self.synthetic(self.pending(primary_method=method))
                self.assertEqual(project_auth_state(request), AuthPresentation('pending_mfa', ('totp', 'recovery')))
        legacy = self.pending()
        legacy.pop('primary_method')
        self.assertEqual(project_auth_state(self.synthetic(legacy)), AuthPresentation('pending_mfa', ('totp', 'recovery')))

    def test_expired_malformed_future_and_unavailable_pending_never_fall_back(self):
        attempts = [None, [], 'password', {}, self.pending(uid=True), self.pending(uid='1'),
            self.pending(uid=-1), self.pending(uid=self.user.pk + 10000), self.pending(ts=None),
            self.pending(ts='now'), self.pending(ts=True), self.pending(ts=float('nan')),
            self.pending(ts=float('inf')), self.pending(ts=10**1000), self.pending(ts=[]),
            self.pending(ts=time.time() + 1000),
            self.pending(ts=time.time() - mfa_session.PENDING_TTL_SECONDS - 1)]
        for pending in attempts:
            with self.subTest(pending=pending):
                self.assertEqual(project_auth_state(self.synthetic(pending)), AuthPresentation('invalid'))
                request = self.synthetic(pending, user=self.user,
                    extra={SESSION_KEY: str(self.user.pk), 'mfa_verified': True})
                self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
                self.assertIs(request.session['mfa_verified'], True)
                self.assertIs(request.session['mfa_pending'], pending)

    def test_pending_lifetime_uses_existing_boundary_without_renewal(self):
        pending = self.pending(ts=1_000_000)
        request = self.synthetic(pending)
        with mock.patch('accounts.mfa_session.time.time', return_value=pending['ts'] + mfa_session.PENDING_TTL_SECONDS):
            self.assertEqual(project_auth_state(request).state, 'pending_mfa')
        with mock.patch('accounts.mfa_session.time.time', return_value=pending['ts'] + mfa_session.PENDING_TTL_SECONDS + .001):
            self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
        self.assertEqual(pending['ts'], 1_000_000)

    def test_pending_actor_must_match_existing_authenticated_identity(self):
        self.assertEqual(project_auth_state(self.synthetic(self.pending(), user=self.plain,
            extra={SESSION_KEY: str(self.plain.pk)})), AuthPresentation('invalid'))
        self.assertEqual(project_auth_state(self.synthetic(self.pending(), user=self.user,
            extra={SESSION_KEY: str(self.plain.pk)})), AuthPresentation('invalid'))
        self.assertEqual(project_auth_state(self.synthetic(self.pending(),
            extra={SESSION_KEY: str(self.user.pk)})), AuthPresentation('invalid'))

    def test_actual_account_switch_reads_only_the_new_pending_actor(self):
        other, _, _ = make_enrolled('second-presentation')
        self.login(self.user.username)
        self.assertIn('email', project_auth_state(self.request()).factors)
        self.assertEqual(self.login(other.username).status_code, 200)
        self.assertEqual(project_auth_state(self.request()), AuthPresentation('pending_mfa', ('totp', 'recovery')))
        self.assertEqual(self.client.session['mfa_pending']['uid'], other.pk)

    def test_stale_deleted_or_deactivated_actors_are_invalid(self):
        for delete in (False, True):
            with self.subTest(delete=delete):
                actor, _, _ = make_enrolled('stale-' + str(delete))
                pending = self.pending(uid=actor.pk)
                pk = actor.pk
                if delete:
                    User.objects.filter(pk=pk).delete()
                else:
                    User.objects.filter(pk=pk).update(is_active=False)
                self.assertEqual(project_auth_state(self.synthetic(pending)), AuthPresentation('invalid'))
                request = SimpleNamespace(user=actor, session={SESSION_KEY: str(pk), 'mfa_verified': True})
                self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))

    def test_anonymous_or_pending_verified_markers_cannot_prove_verification(self):
        request = SimpleNamespace(user=AnonymousUser(), session={'mfa_verified': True})
        self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
        request = self.synthetic(self.pending(), user=self.user,
            extra={SESSION_KEY: str(self.user.pk), 'mfa_verified': True})
        self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
        for marker in (False, 'true', 1, [], {'verified': True}):
            request = SimpleNamespace(user=self.plain, session={SESSION_KEY: str(self.plain.pk), 'mfa_verified': marker})
            self.assertEqual(project_auth_state(request), AuthPresentation('enrollment_required'))

    def test_absent_or_unconfirmed_factor_information_never_offers_options(self):
        MfaDevice.objects.filter(pk=self.device.pk).update(confirmed_at=None)
        PasskeyCredential.objects.create(device=self.device, credential_id='orphan-options', public_key=b'test')
        self.assertEqual(project_auth_state(self.synthetic(self.pending())), AuthPresentation('invalid'))
        request = SimpleNamespace(user=self.user, session={SESSION_KEY: str(self.user.pk)})
        self.assertEqual(project_auth_state(request), AuthPresentation('enrollment_required'))
        self.device.delete()
        self.assertEqual(project_auth_state(self.synthetic(self.pending())), AuthPresentation('invalid'))

    def test_enrollment_disappearing_between_reads_is_conservative(self):
        with mock.patch('web.auth_state.mfa.is_enrolled', return_value=True):
            self.device.delete()
            self.assertEqual(project_auth_state(self.synthetic(self.pending())), AuthPresentation('invalid'))

    def test_factor_options_follow_existing_configuration_and_own_enrollment(self):
        PasskeyCredential.objects.create(device=self.device, credential_id='own-options', public_key=b'test')
        request = self.synthetic(self.pending())
        self.assertEqual(project_auth_state(request).factors, ('totp', 'recovery', 'passkey', 'email'))
        with override_settings(WEBAUTHN_RP_ID='', MFA_EMAIL_CODES_ENABLED=False):
            self.assertEqual(project_auth_state(request).factors, ('totp', 'recovery'))
        with override_settings(MFA_EMAIL_FROM=''):
            self.assertNotIn('email', project_auth_state(request).factors)
        MfaRecoveryCode.objects.filter(device=self.device).update(used_at=timezone.now())
        MfaDevice.objects.filter(pk=self.device.pk).update(email_codes_address='')
        self.assertEqual(project_auth_state(request).factors, ('totp', 'passkey'))

    def test_locked_factor_options_are_hidden_without_clearing_lockout(self):
        MfaDevice.objects.filter(pk=self.device.pk).update(failed_attempts=5, locked_at=timezone.now())
        self.assertEqual(project_auth_state(self.synthetic(self.pending())), AuthPresentation('pending_mfa'))
        self.device.refresh_from_db()
        self.assertEqual(self.device.failed_attempts, 5)
        self.assertIsNotNone(self.device.locked_at)

    def test_client_fields_cannot_supply_primary_method_or_verified_state(self):
        request = self.factory.post('/?primary_method=password&verified=true', {
            'primary_method': 'password', 'mfa_verified': True, 'uid': self.plain.pk})
        request.session = MappingProxyType({'mfa_pending': self.pending(primary_method='email')})
        request.user = AnonymousUser()
        self.assertEqual(project_auth_state(request), AuthPresentation('pending_mfa', ('totp', 'recovery')))

    def test_missing_middleware_or_authenticated_session_identity_is_invalid(self):
        for request in (SimpleNamespace(), SimpleNamespace(user=self.user),
                        SimpleNamespace(session={}), SimpleNamespace(user=self.user, session={'mfa_verified': True})):
            self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))

    def test_unresolved_lazy_principal_is_not_evaluated_even_for_anonymous_state(self):
        for data in ({}, {SESSION_KEY: str(self.user.pk), 'mfa_verified': True},
                     {'mfa_pending': self.pending()}):
            with self.subTest(data=data):
                resolver = mock.Mock(side_effect=AssertionError('Lazy auth resolution is forbidden'))
                user = SimpleLazyObject(resolver)
                request = SimpleNamespace(user=user, session=MappingProxyType(data))
                self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
                resolver.assert_not_called()
                self.assertIs(user._wrapped, empty)
                outer = SimpleLazyObject(lambda: user)
                outer._setup()  # resolving an outer wrapper must not resolve the inner one
                request.user = outer
                self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
                resolver.assert_not_called()
                self.assertIs(user._wrapped, empty)

    def test_lazy_native_auth_with_stale_hash_cannot_flush_or_rotate_session(self):
        self.client.force_login(self.user)
        request = self.factory.get('/')
        request.session = self.client.session
        request.session[HASH_SESSION_KEY] = 'stale-fixture-hash'
        request.user = SimpleLazyObject(lambda: get_user(request))
        before = deepcopy(dict(request.session))
        key = request.session.session_key
        with mock.patch.object(request.session, 'flush', side_effect=AssertionError('Session flush')), \
                mock.patch.object(request.session, 'cycle_key', side_effect=AssertionError('Session rotation')):
            self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
        self.assertIs(request.user._wrapped, empty)
        self.assertEqual(dict(request.session), before)
        self.assertEqual(request.session.session_key, key)

    def test_drf_wrapper_cannot_trigger_authentication_through_user_property(self):
        native = self.factory.get('/')
        native.session = self.client.session
        native.user = SimpleLazyObject(lambda: get_user(native))
        wrapped = Request(native)
        with self.assertNumQueries(0), mock.patch.object(wrapped, '_authenticate', side_effect=AssertionError('DRF authentication')):
            self.assertEqual(project_auth_state(wrapped), AuthPresentation('invalid'))
        self.assertIs(native.user._wrapped, empty)

    def test_already_resolved_lazy_principal_uses_existing_authority_without_resolving_again(self):
        self.client.force_login(self.user)
        request = self.request()
        request.session['mfa_verified'] = True
        resolver = mock.Mock(return_value=request.user)
        request.user = SimpleLazyObject(resolver)
        self.assertIs(request.user.is_authenticated, True)  # existing authority resolves first
        self.assertEqual(project_auth_state(request), AuthPresentation('verified'))
        self.assertEqual(resolver.call_count, 1)
        request.user = SimpleLazyObject(lambda: None)
        request.user._setup()
        self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))

    def test_contract_is_immutable_and_contains_no_sensitive_material(self):
        request = self.synthetic(self.pending())
        state = project_auth_state(request)
        self.assertEqual(asdict(state), {'state': 'pending_mfa', 'factors': ('totp', 'recovery', 'email')})
        with self.assertRaises(FrozenInstanceError):
            state.state = 'verified'
        self.assertFalse(hasattr(state, 'user'))
        self.assertFalse(hasattr(state, 'is_authenticated'))

    def test_repeated_reload_is_select_only_and_never_calls_authentication_writers(self):
        self.login(self.user.username)
        self.assertEqual(self.post('/api/auth/mfa/email/send').status_code, 200)
        session = self.client.session
        session['webauthn_challenge'] = {'kind': 'authentication', 'c': 'private-challenge', 'ts': int(time.time())}
        session.save()
        request = self.request()
        pending_before = deepcopy(dict(request.session))
        key, modified, cookies = request.session.session_key, request.session.modified, deepcopy(self.client.cookies)
        models = (Session, MfaDevice, MfaRecoveryCode, PasskeyCredential, EmailCode, SignInCode, GatewaySessionLineage)
        rows = [list(model.objects.order_by('pk').values()) for model in models]
        messages = list(mail.outbox)
        forbidden = ('accounts.mfa_session.pending_user', 'accounts.mfa_session.email_mfa_user',
            'accounts.mfa_session.start_pending', 'accounts.mfa_session.clear_pending',
            'accounts.mfa_session.mark_verified', 'accounts.views._complete_login',
            'django.contrib.auth.authenticate', 'django.contrib.auth.login', 'django.contrib.auth.logout',
            'accounts.mfa.begin_enrollment', 'accounts.mfa.confirm_enrollment', 'accounts.mfa.verify_code',
            'accounts.email_codes.send_signin_code', 'accounts.email_codes.verify_signin_code',
            'accounts.email_signin.request_code', 'accounts.email_signin.verify_code',
            'accounts.passkeys._store', 'accounts.passkeys._take', 'accounts.mfa._secret_of',
            'gateway.session_context.issue', 'gateway.session_context.response_headers')
        with ExitStack() as stack:
            for target in forbidden:
                stack.enter_context(mock.patch(target, side_effect=AssertionError('Projection called ' + target)))
            for method in ('save', 'create', 'delete', 'flush', 'cycle_key', 'pop', 'update', 'set_expiry'):
                stack.enter_context(mock.patch.object(request.session, method, side_effect=AssertionError('Session write')))
            with CaptureQueriesContext(connection) as queries:
                for _ in range(3):
                    self.assertIn('email', project_auth_state(request).factors)
                request.session['mfa_pending']['ts'] -= mfa_session.PENDING_TTL_SECONDS + 1
                expired_before = deepcopy(dict(request.session))
                self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
                self.assertEqual(dict(request.session), expired_before)
        # Restore only the test's deliberate in-memory expiry mutation.
        request.session['mfa_pending']['ts'] = pending_before['mfa_pending']['ts']
        self.assertTrue(queries.captured_queries)
        self.assertTrue(all(query['sql'].lstrip().upper().startswith('SELECT') for query in queries))
        self.assertEqual(dict(request.session), pending_before)
        self.assertEqual((request.session.session_key, request.session.modified, self.client.cookies), (key, modified, cookies))
        self.assertEqual([list(model.objects.order_by('pk').values()) for model in models], rows)
        self.assertEqual(mail.outbox, messages)


@override_settings(JTH_GATEWAY=True, ROOT_URLCONF='gateway.tests_session_context', MFA_REQUIRED=True)
class GatewayProjectionBoundaryTests(HttpMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, _, self.codes = make_enrolled('gateway-presentation')
        self.client = APIClient(enforce_csrf_checks=True)
        page = self.client.get('/')
        self.binding = json.loads(re.search(r'window.JTH_GATEWAY_PAGE = (\{.*?\});', page.content.decode()).group(1))['binding']
        self.client.defaults['HTTP_X_JTH_CONTEXT'] = self.binding

    def adopt(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.binding = response[ctx.HEADER]
        self.client.defaults['HTTP_X_JTH_CONTEXT'] = self.binding

    def test_gateway_projection_never_resolves_or_issues_authority(self):
        request = SimpleNamespace()
        with self.assertNumQueries(0), mock.patch('gateway.session_context.issue', side_effect=AssertionError), \
                mock.patch('accounts.mfa_session.second_step_user', side_effect=AssertionError):
            self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))
            with override_settings(JTH_GATEWAY=False):
                request.gateway_lineage = object()
                self.assertEqual(project_auth_state(request), AuthPresentation('invalid'))

    def test_pending_gateway_projection_does_not_grant_product_access(self):
        from accounts.views import MeView
        from gateway.middleware import GatewayContextMiddleware
        self.adopt(self.login(self.user.username))
        pending = deepcopy(dict(self.client.session))
        seen, original = [], GatewayContextMiddleware.authorize

        def observe(middleware, request, state):
            response = original(middleware, request, state)
            seen.append(project_auth_state(request))
            return response

        # The gateway rejects pending /auth/me before DRF dispatch. Observe the
        # established request at that boundary without changing its decision.
        with mock.patch.object(GatewayContextMiddleware, 'authorize', observe), \
                mock.patch.object(MeView, 'get', side_effect=AssertionError('Pending actor reached view')):
            self.assertEqual(self.client.get('/api/auth/me').status_code, 401)
        self.assertEqual(seen, [AuthPresentation('invalid')])
        self.assertEqual(dict(self.client.session), pending)
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)

    def test_verified_gateway_keeps_context_and_lineage_enforcement(self):
        from accounts.views import MeView
        self.adopt(self.login(self.user.username))
        self.adopt(self.post('/api/auth/mfa/verify', {'code': self.codes[0]}))
        old_binding, old_cookies = self.binding, deepcopy(self.client.cookies)
        before = list(GatewaySessionLineage.objects.values())
        seen, original = [], MeView.get

        def observe(view, request):
            seen.append(project_auth_state(request))
            return original(view, request)

        with mock.patch.object(MeView, 'get', observe):
            self.assertEqual(self.client.get('/api/auth/me').status_code, 200)
            self.assertEqual(seen, [AuthPresentation('invalid')])
            self.assertEqual(list(GatewaySessionLineage.objects.values()), before)
            seen.clear()
            self.client.defaults.clear()
            self.assertEqual(self.client.get('/api/auth/me').status_code, 409)
            self.assertEqual(seen, [])
            self.client.defaults['HTTP_X_JTH_CONTEXT'] = self.binding
            self.adopt(self.login(self.user.username))
            current_cookies = deepcopy(self.client.cookies)
            stale = self.client.get('/api/auth/me', HTTP_X_JTH_CONTEXT=old_binding)
            self.assertEqual((stale.status_code, stale.json()['code']), (409, 'gateway_context_changed'))
            self.assertEqual(seen, [])
            self.client.cookies = old_cookies
            obsolete = self.client.get('/api/auth/me', HTTP_X_JTH_CONTEXT=old_binding)
            self.assertEqual((obsolete.status_code, obsolete.json()['code']), (409, 'gateway_session_obsolete'))
            self.assertNotIn(settings.SESSION_COOKIE_NAME, obsolete.cookies)
            self.assertEqual(seen, [])
            self.client.cookies = current_cookies
