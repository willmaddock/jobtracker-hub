"""Real cookie sessions and enforced CSRF, isolated by Django's test database."""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.exceptions import PermissionDenied
from core.api_errors import api_exception_handler
from accounts.models import Workspace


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
