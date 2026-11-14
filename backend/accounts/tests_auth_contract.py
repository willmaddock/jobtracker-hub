"""Real cookie sessions and enforced CSRF, isolated by Django's test database."""
from datetime import timedelta
from copy import deepcopy
from types import SimpleNamespace
from unittest import mock
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.contrib.sessions.backends.db import SessionStore
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.exceptions import PermissionDenied
from core.api_errors import api_exception_handler
from accounts.models import Workspace
from accounts import mfa_session


class AuthContractTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="alice", password="pw123456")
        self.other = get_user_model().objects.create_user(username="bob", password="pw123456")
        self.a = Workspace.objects.create(owner=self.user, name="A")
        self.b = Workspace.objects.create(owner=self.user, name="B")
        self.c = Workspace.objects.create(owner=self.other, name="C")
        self.client = APIClient(enforce_csrf_checks=True)

    def token(self, client=None):
        return (client or self.client).get("/api/auth/csrf").data["csrfToken"]

    def login(self, client=None, username="alice"):
        client = client or self.client
        return client.post("/api/auth/login", {"username": username, "password": "pw123456"}, format="json", HTTP_X_CSRFTOKEN=self.token(client))

    def test_anonymous_login_requires_csrf(self):
        response = self.client.post("/api/auth/login", {"username": "alice", "password": "pw123456"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "csrf_failed")
        self.assertNotIn("sessionid", self.client.cookies)
        response = self.client.post("/api/auth/login", {}, HTTP_X_CSRFTOKEN="invalid")
        self.assertEqual(response.status_code, 403)

    def test_login_rotation_create_read_logout(self):
        old = self.token()
        self.assertEqual(self.login().status_code, 200)
        response = self.client.post("/api/workspaces/", {"name": "New"}, HTTP_X_CSRFTOKEN=old)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "csrf_failed")
        token = self.token()
        response = self.client.post("/api/workspaces/", {"name": "New"}, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["name"], "New")
        self.assertEqual(self.client.get(f'/api/workspaces/{response.data["id"]}/insights/').status_code, 200)
        response = self.client.post("/api/auth/logout", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")
        response = self.client.get("/api/auth/me")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.data["code"], "authentication_required")

    def test_invalid_credentials_and_validation(self):
        response = self.client.post("/api/auth/login", {"username": "alice", "password": "wrong"}, HTTP_X_CSRFTOKEN=self.token())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.data["code"], "invalid_credentials")
        response = self.client.post("/api/auth/login", {}, HTTP_X_CSRFTOKEN=self.token())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "validation_error")
        self.assertIn("username", response.data)

    def test_basic_credentials_do_not_authenticate(self):
        response = self.client.get("/api/auth/me", HTTP_AUTHORIZATION="Basic YWxpY2U6cHcxMjM0NTY=")
        self.assertEqual(response.status_code, 401)

    def test_authenticated_unsafe_requests_and_origin_require_csrf(self):
        self.login()
        for url in ("/api/auth/logout", "/api/workspaces/"):
            self.assertEqual(self.client.post(url, {"name": "bad"}).status_code, 403)
        response = self.client.post("/api/workspaces/", {"name": "bad"}, HTTP_X_CSRFTOKEN=self.token(), HTTP_ORIGIN="https://foreign.example")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "csrf_failed")

    def test_shared_session_tabs_and_separate_users(self):
        self.login()
        tab = APIClient(enforce_csrf_checks=True)
        tab.cookies = self.client.cookies.copy()
        for client, workspace in ((self.client, self.a), (tab, self.b), (self.client, self.a)):
            self.assertEqual(client.get(f"/api/workspaces/{workspace.pk}/insights/").status_code, 200)
            response = client.get(f"/api/workspaces/{self.c.pk}/insights/")
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.data["code"], "not_found")
        bob = APIClient(enforce_csrf_checks=True)
        self.login(bob, "bob")
        self.assertEqual([w["id"] for w in bob.get("/api/workspaces/").data], [self.c.pk])
        self.assertEqual(bob.get(f"/api/workspaces/{self.a.pk}/insights/").status_code, 404)
        self.client.post("/api/auth/logout", HTTP_X_CSRFTOKEN=self.token())
        self.assertEqual(tab.get("/api/auth/me").status_code, 401)
        self.assertEqual(bob.get("/api/auth/me").status_code, 200)

    def test_permission_denied_stays_403(self):
        response = api_exception_handler(PermissionDenied("Not permitted."), {})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "permission_denied")

    def test_session_responses_not_cached(self):
        for url in ("/api/auth/csrf", "/api/auth/me"):
            self.assertIn("no-store", self.client.get(url)["Cache-Control"])

    def test_password_login_rotates_anonymous_session_and_limits_identity_payload(self):
        session = self.client.session
        session['pre_auth_fixture'] = True
        session.save()
        old_key = session.session_key
        old_csrf = self.token()
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {'id', 'username', 'email', 'workspaces'})
        self.assertEqual(response.json()['id'], self.user.pk)
        self.assertEqual({w['id'] for w in response.json()['workspaces']}, {self.a.pk, self.b.pk})
        self.assertNotIn(self.user.password, response.content.decode())
        self.assertIn('no-store', response['Cache-Control'])
        session = self.client.session
        self.assertNotEqual(session.session_key, old_key)
        self.assertFalse(Session.objects.filter(session_key=old_key).exists())
        self.assertEqual(session['_auth_user_id'], str(self.user.pk))
        self.assertIs(session['mfa_verified'], True)
        self.assertNotIn('mfa_pending', session)
        self.assertEqual(self.client.post('/api/auth/logout', HTTP_X_CSRFTOKEN=old_csrf).status_code, 403)

    def test_same_user_password_relogin_keeps_key_but_rotates_csrf_in_ordinary_mode(self):
        # Django login retains the same principal's key; gateway generation rules
        # are separate and tested in the unchanged gateway suite.
        self.assertEqual(self.login().status_code, 200)
        key = self.client.session.session_key
        old_csrf = self.token()
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(self.client.session.session_key, key)
        rejected = self.client.post('/api/auth/logout', HTTP_X_CSRFTOKEN=old_csrf)
        self.assertEqual((rejected.status_code, rejected.json()['code']), (403, 'csrf_failed'))
        self.assertEqual(self.client.get('/api/auth/me').json()['id'], self.user.pk)

    def test_switching_password_identity_retires_old_session_and_private_state(self):
        self.assertEqual(self.login().status_code, 200)
        session = self.client.session
        session['webauthn_challenge'] = {'kind': 'register', 'c': 'old-fixture'}
        session.save()
        old_key = session.session_key
        response = self.login(username='bob')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], self.other.pk)
        self.assertEqual([w['id'] for w in response.json()['workspaces']], [self.c.pk])
        self.assertNotEqual(self.client.session.session_key, old_key)
        self.assertFalse(Session.objects.filter(session_key=old_key).exists())
        self.assertNotIn('webauthn_challenge', self.client.session)

    def test_rejected_primary_attempt_does_not_replace_existing_identity(self):
        self.login()
        key = self.client.session.session_key
        response = self.client.post('/api/auth/login', {'username': 'bob', 'password': 'wrong-fixture'},
                                    format='json', HTTP_X_CSRFTOKEN=self.token())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {'code': 'invalid_credentials', 'detail': 'Invalid username or password.'})
        self.assertEqual(self.client.session.session_key, key)
        self.assertEqual(self.client.get('/api/auth/me').json()['id'], self.user.pk)

    def test_unknown_and_inactive_password_accounts_have_same_invalid_credentials_response(self):
        self.other.is_active = False
        self.other.save(update_fields=['is_active'])
        expected = {'code': 'invalid_credentials', 'detail': 'Invalid username or password.'}
        for username, password in (('alice', 'wrong-fixture'), ('missing-fixture', 'pw123456'), ('bob', 'pw123456')):
            response = self.client.post('/api/auth/login', {'username': username, 'password': password},
                                        format='json', HTTP_X_CSRFTOKEN=self.token())
            self.assertEqual((response.status_code, response.json()), (401, expected))
            self.assertIn('no-store', response['Cache-Control'])
            self.assertNotIn('_auth_user_id', self.client.session)

    def test_anonymous_foreign_origin_and_authenticated_login_require_csrf(self):
        payload = {'username': 'alice', 'password': 'pw123456'}
        response = self.client.post('/api/auth/login', payload, format='json',
                                    HTTP_X_CSRFTOKEN=self.token(), HTTP_ORIGIN='https://foreign.example')
        self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        self.login()
        response = self.client.post('/api/auth/login', payload, format='json')
        self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        self.assertEqual(self.client.get('/api/auth/me').json()['id'], self.user.pk)

    def test_expired_cookie_does_not_restore_identity_or_product_access(self):
        self.login()
        key = self.client.session.session_key
        Session.objects.filter(session_key=key).update(expire_date=timezone.now()-timedelta(seconds=1))
        for url in ('/api/auth/me', '/api/workspaces/'):
            response = self.client.get(url)
            self.assertEqual((response.status_code, response.json()['code']), (401, 'authentication_required'))
            self.assertEqual(response['WWW-Authenticate'], 'Session')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_logout_flushes_session_markers_and_removes_old_session(self):
        self.login()
        session = self.client.session
        session['webauthn_challenge'] = {'kind': 'register', 'c': 'logout-fixture'}
        session.save()
        key = session.session_key
        response = self.client.post('/api/auth/logout', HTTP_X_CSRFTOKEN=self.token())
        self.assertEqual((response.status_code, response.content), (204, b''))
        self.assertEqual(str(response.cookies[settings.SESSION_COOKIE_NAME]['max-age']), '0')
        self.assertFalse(Session.objects.filter(session_key=key).exists())
        for name in ('_auth_user_id', 'mfa_pending', 'mfa_verified', 'webauthn_challenge'):
            self.assertNotIn(name, self.client.session)


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=True)
class RestrictedIdentityTests(TestCase):
    """Response shaping must not resolve, mutate or authorize authentication state."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('restricted', email='restricted@example.test', password='fixture')
        other = get_user_model().objects.create_user('foreign', password='fixture')
        self.workspace = Workspace.objects.create(owner=self.user, name='PRIVATE owned workspace')
        Workspace.objects.create(owner=other, name='PRIVATE foreign workspace')
        self.identity = {'id': self.user.pk, 'username': self.user.username, 'email': self.user.email}
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.user)

    def assert_no_workspace_reads(self, queries):
        self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])

    def test_required_me_is_identity_only_without_workspace_lookup_or_session_change(self):
        before = dict(self.client.session)
        key = self.client.session.session_key
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/api/auth/me')
            self.assertEqual((response.status_code, response.json()), (200, self.identity))
        self.assert_no_workspace_reads(queries)
        self.assertEqual(dict(self.client.session), before)
        self.assertEqual(self.client.session.session_key, key)
        self.assertIn('no-store', response['Cache-Control'])
        blocked = self.client.get('/api/workspaces/')
        self.assertEqual((blocked.status_code, blocked.json()['code']), (403, 'mfa_enrollment_required'))
        self.assertEqual(self.client.get(f'/app/w/{self.workspace.pk}/pipeline/').status_code, 302)

    def test_every_pending_marker_withholds_workspaces_even_with_verified_or_optional_policy(self):
        now = timezone.now().timestamp()
        markers = [None, False, '', [], {}, {'uid': self.user.pk},
                   {'uid': self.user.pk, 'ts': now - 301, 'primary_method': 'password'},
                   {'uid': self.user.pk, 'ts': now + 60, 'primary_method': 'password'},
                   {'uid': self.user.pk, 'ts': now, 'primary_method': 'unknown'},
                   {'uid': self.user.pk + 1000, 'ts': now, 'primary_method': 'password'}]
        for required in (True, False):
            for verified in (True, False):
                for marker in markers:
                    with self.subTest(required=required, verified=verified, marker=marker), override_settings(MFA_REQUIRED=required):
                        session = self.client.session
                        session[mfa_session.PENDING_KEY] = marker
                        session[mfa_session.VERIFIED_KEY] = verified
                        session.save()
                        before = dict(session)
                        with CaptureQueriesContext(connection) as queries:
                            response = self.client.get('/api/auth/me')
                            self.assertEqual((response.status_code, response.json()), (200, self.identity))
                        self.assert_no_workspace_reads(queries)
                        self.assertEqual(dict(self.client.session), before)

    def test_only_strict_verification_restores_mandatory_workspace_metadata(self):
        for marker in (None, False, 'true', 1, {}, True):
            with self.subTest(verified=marker):
                session = self.client.session
                session[mfa_session.VERIFIED_KEY] = marker
                session.save()
                response = self.client.get('/api/auth/me')
                self.assertEqual(response.status_code, 200)
                body = response.json()
                if marker is True:
                    self.assertEqual(set(body), {*self.identity, 'workspaces'})
                    self.assertEqual([w['id'] for w in body['workspaces']], [self.workspace.pk])
                    self.assertEqual(set(body['workspaces'][0]), {'id', 'name', 'created_at', 'calendar_timezone'})
                else:
                    self.assertEqual(body, self.identity)

    @override_settings(MFA_REQUIRED=False)
    def test_optional_me_without_pending_preserves_unverified_workspace_access(self):
        self.assertNotIn(mfa_session.PENDING_KEY, self.client.session)
        self.assertIsNot(self.client.session.get(mfa_session.VERIFIED_KEY), True)
        body = self.client.get('/api/auth/me').json()
        self.assertEqual(set(body), {*self.identity, 'workspaces'})
        self.assertEqual([w['id'] for w in body['workspaces']], [self.workspace.pk])
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 200)

    def test_selector_is_read_only_and_never_constructs_full_serializer_when_restricted(self):
        from accounts.serializers import authentication_user_data
        for required, values, enrollment_required in (
            (True, {}, False),
            (False, {mfa_session.PENDING_KEY: None, mfa_session.VERIFIED_KEY: True}, False),
            (False, {mfa_session.VERIFIED_KEY: True}, True),
        ):
            with self.subTest(required=required, values=values, enrollment_required=enrollment_required):
                session = SessionStore()
                session.update(deepcopy(values))
                session.modified = False
                request = SimpleNamespace(session=session)
                with override_settings(MFA_REQUIRED=required), self.assertNumQueries(0), \
                        mock.patch('accounts.serializers.UserSerializer', side_effect=AssertionError('Workspace serializer used')), \
                        mock.patch('accounts.mfa_session.pending_user', side_effect=AssertionError('Pending state resolved')):
                    self.assertEqual(authentication_user_data(request, self.user, enrollment_required=enrollment_required), self.identity)
                self.assertEqual(dict(session), values)
                self.assertFalse(session.modified)
                self.assertIsNone(session.session_key)

    @override_settings(MFA_EMAIL_CODES_ENABLED=True, MFA_EMAIL_FROM='no-reply@example.test',
                       WEBAUTHN_RP_ID='localhost', WEBAUTHN_ORIGIN='https://localhost:8443')
    def test_all_supported_second_factors_retain_authorized_workspace_payloads(self):
        from accounts import totp
        from accounts.models import MfaDevice, PasskeyCredential
        from accounts.tests_email_codes import last_code
        from accounts.tests_mfa_login import make_enrolled
        from accounts.tests_passkeys import CRED_ID, REGISTRATION

        user, secret, recovery = make_enrolled('complete-factor-metadata')
        user.email = 'complete@example.test'
        user.save(update_fields=['email'])
        workspace = Workspace.objects.create(owner=user, name='Authorized after completion')
        device = MfaDevice.objects.get(user=user)
        device.email_codes_address = user.email
        device.save(update_fields=['email_codes_address'])
        PasskeyCredential.objects.create(device=device, credential_id=CRED_ID, public_key=b'test', sign_count=3)

        def post(route, data=None):
            csrf = self.client.get('/api/auth/csrf').json()['csrfToken']
            return self.client.post(route, data or {}, format='json', HTTP_X_CSRFTOKEN=csrf)

        for factor in ('totp', 'recovery', 'email', 'passkey'):
            with self.subTest(factor=factor):
                self.client = APIClient(enforce_csrf_checks=True)
                pending = post('/api/auth/login', {'username': user.username, 'password': 'pw123456'})
                self.assertEqual(set(pending.json()), {'mfa_required', 'passkey_available', 'email_code_available'})
                self.assertEqual(self.client.get('/api/auth/me').status_code, 401)
                if factor == 'email':
                    self.assertEqual(post('/api/auth/mfa/email/send').status_code, 200)
                    done = post('/api/auth/mfa/email/verify', {'code': last_code()})
                elif factor == 'passkey':
                    self.assertEqual(post('/api/auth/mfa/passkey/options').status_code, 200)
                    with mock.patch('accounts.passkeys._verify_authentication', return_value=SimpleNamespace(new_sign_count=4)):
                        done = post('/api/auth/mfa/passkey/verify', {'credential': REGISTRATION})
                else:
                    code = totp.totp_at(secret, time.time()) if factor == 'totp' else recovery[0]
                    done = post('/api/auth/mfa/verify', {'code': code})
                self.assertEqual(done.status_code, 200)
                self.assertEqual(set(done.json()), {'id', 'username', 'email', 'workspaces', 'mfa_method', 'recovery_codes_remaining'})
                self.assertEqual((done.json()['id'], done.json()['mfa_method']), (user.pk, factor))
                self.assertEqual([w['id'] for w in done.json()['workspaces']], [workspace.pk])
                self.assertEqual([w['id'] for w in self.client.get('/api/auth/me').json()['workspaces']], [workspace.pk])
                self.assertEqual(self.client.get(f'/app/w/{workspace.pk}/pipeline/').status_code, 200)
                self.assertEqual(self.client.get(f'/app/w/{self.workspace.pk}/pipeline/').status_code, 404)
