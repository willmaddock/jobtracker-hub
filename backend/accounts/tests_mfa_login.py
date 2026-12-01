"""Two-step login, enforcement, admin bypass and throttling over real cookie sessions."""
import time
from unittest import mock

from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from . import mfa, totp
from .models import MfaDevice, User, Workspace

PW = "pw123456"


def make_enrolled(username="alice"):
    """Enrolled user. Enrolment uses a past time step so a code for 'now' is not a replay."""
    user = User.objects.create_user(username=username, password=PW)
    secret, _uri = mfa.begin_enrollment(user)
    past = time.time() - 90
    codes = mfa.confirm_enrollment(user, totp.totp_at(secret, past), now=past)
    return user, secret, codes


class HttpMixin:
    def post(self, path, data=None, client=None):
        client = client or self.client
        token = client.get("/api/auth/csrf").data["csrfToken"]
        return client.post(path, data or {}, format="json", HTTP_X_CSRFTOKEN=token)

    def login(self, username="alice", client=None):
        return self.post("/api/auth/login", {"username": username, "password": PW}, client)

    def code_now(self, secret):
        return totp.totp_at(secret, time.time())


class TwoStepLoginTests(HttpMixin, TestCase):
    def setUp(self):
        self.user, self.secret, self.codes = make_enrolled()
        self.client = APIClient(enforce_csrf_checks=True)

    def test_password_alone_creates_no_session(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"mfa_required": True, "passkey_available": False, "email_code_available": False})
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 401)

    def test_correct_code_completes_login(self):
        self.login()
        response = self.post("/api/auth/mfa/verify", {"code": self.code_now(self.secret)})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["username"], "alice")
        self.assertEqual(body["mfa_method"], "totp")
        self.assertEqual(body["recovery_codes_remaining"], 10)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 200)

    def test_wrong_code_keeps_signed_out(self):
        self.login()
        response = self.post("/api/auth/mfa/verify", {"code": "000000"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "mfa_invalid_code")
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_recovery_code_logs_in_once(self):
        self.login()
        response = self.post("/api/auth/mfa/verify", {"code": self.codes[0]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mfa_method"], "recovery")
        self.assertEqual(response.json()["recovery_codes_remaining"], 9)
        self.assertEqual(self.post("/api/auth/logout").status_code, 204)
        self.login()
        self.assertEqual(self.post("/api/auth/mfa/verify", {"code": self.codes[0]}).status_code, 401)

    def test_verify_without_a_pending_login_is_refused(self):
        response = self.post("/api/auth/mfa/verify", {"code": self.code_now(self.secret)})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "mfa_session_expired")

    def test_pending_login_expires(self):
        self.login()
        session = self.client.session
        pending = session["mfa_pending"]
        pending["ts"] -= 1000
        session["mfa_pending"] = pending
        session.save()
        response = self.post("/api/auth/mfa/verify", {"code": self.code_now(self.secret)})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "mfa_session_expired")

    @override_settings(MFA_LOCKOUT_THRESHOLD=2)
    def test_lockout_applies_over_http_even_to_a_correct_code(self):
        self.login()
        for _ in range(2):
            self.assertEqual(self.post("/api/auth/mfa/verify", {"code": "000000"}).status_code, 401)
        response = self.post("/api/auth/mfa/verify", {"code": self.code_now(self.secret)})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "mfa_locked")
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_each_login_needs_a_fresh_verification(self):
        self.login()
        self.post("/api/auth/mfa/verify", {"code": self.codes[1]})
        self.post("/api/auth/logout")
        self.assertEqual(self.login().json(), {"mfa_required": True, "passkey_available": False, "email_code_available": False})
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 401)

    def test_bad_input_is_validated(self):
        self.login()
        for body in ({}, {"code": ""}, {"code": "x" * 33}):
            self.assertEqual(self.post("/api/auth/mfa/verify", body).status_code, 400)

    def test_pending_phase_does_not_admit_enrollment_or_factor_management(self):
        self.login()
        pending = dict(self.client.session['mfa_pending'])
        self.assertEqual(pending['uid'], self.user.pk)
        self.assertEqual(set(pending), {'uid', 'ts', 'primary_method'})
        self.assertEqual(pending['primary_method'], 'password')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertNotIn('mfa_verified', self.client.session)
        for url in ('/api/auth/mfa/enroll/begin', '/api/auth/mfa/enroll/confirm',
                    '/api/account/passkeys/register/options', '/api/account/mfa/email/begin'):
            response = self.post(url, {'code': 'invalid'})
            self.assertEqual((response.status_code, response.json()['code']), (401, 'authentication_required'))
        self.assertEqual(self.client.session['mfa_pending'], pending)
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 10)

    def test_pending_logout_is_401_and_does_not_cancel_ordinary_mode_attempt(self):
        self.login()
        pending = dict(self.client.session['mfa_pending'])
        response = self.post('/api/auth/logout')
        self.assertEqual((response.status_code, response.json()['code']), (401, 'authentication_required'))
        self.assertEqual(response['WWW-Authenticate'], 'Session')
        self.assertEqual(self.client.session['mfa_pending'], pending)
        # Cancellation differs from gateway mode. This code can still complete
        # the existing pending attempt; this test does not introduce a cancel API.
        self.assertEqual(self.post('/api/auth/mfa/verify', {'code': self.codes[0]}).status_code, 200)

    def test_csrf_rejection_and_validation_do_not_consume_factor_or_count_failures(self):
        self.login()
        pending = dict(self.client.session['mfa_pending'])
        token = self.client.get('/api/auth/csrf').json()['csrfToken']
        for headers in ({}, {'HTTP_X_CSRFTOKEN': 'invalid'},
                        {'HTTP_X_CSRFTOKEN': token, 'HTTP_ORIGIN': 'https://foreign.example'}):
            response = self.client.post('/api/auth/mfa/verify', {'code': self.codes[0]}, format='json', **headers)
            self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        malformed = self.post('/api/auth/mfa/verify', {'code': 'x' * 33})
        self.assertEqual((malformed.status_code, malformed.json()['code']), (400, 'validation_error'))
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 0)
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 10)
        self.assertEqual(self.client.session['mfa_pending'], pending)

    def test_bad_code_accounting_survives_http_error_and_success_cleans_pending_state(self):
        self.login()
        pending = dict(self.client.session['mfa_pending'])
        old_key = self.client.session.session_key
        rejected = self.post('/api/auth/mfa/verify', {'code': 'invalid'})
        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(rejected.json(), {'code': 'mfa_invalid_code', 'detail': 'That code is not valid.'})
        self.assertIn('no-store', rejected['Cache-Control'])
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 1)
        self.assertEqual(self.client.session['mfa_pending'], pending)
        done = self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        self.assertEqual(done.status_code, 200)
        self.assertEqual(set(done.json()), {'id', 'username', 'email', 'workspaces', 'mfa_method', 'recovery_codes_remaining'})
        self.assertEqual((done.json()['mfa_method'], done.json()['recovery_codes_remaining']), ('recovery', 9))
        self.assertIn('no-store', done['Cache-Control'])
        self.assertNotEqual(self.client.session.session_key, old_key)
        self.assertFalse(Session.objects.filter(session_key=old_key).exists())
        self.assertNotIn('mfa_pending', self.client.session)
        self.assertIs(self.client.session['mfa_verified'], True)
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 0)
        used = self.user.mfa_device.recovery_codes.filter(used_at__isnull=False)
        self.assertEqual(used.count(), 1)
        used_at = used.get().used_at
        self.post('/api/auth/logout')
        self.login()
        replay = self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        self.assertEqual((replay.status_code, replay.json()['code']), (401, 'mfa_invalid_code'))
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 9)
        self.assertEqual(used.get().used_at, used_at)
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 1)

    def test_http_totp_replay_rejected_at_same_time_step(self):
        now = time.time()
        code = totp.totp_at(self.secret, now)
        with mock.patch('accounts.totp.time.time', return_value=now):
            self.login()
            self.assertEqual(self.post('/api/auth/mfa/verify', {'code': code}).json()['mfa_method'], 'totp')
            step = MfaDevice.objects.get(user=self.user).last_used_step
            self.post('/api/auth/logout')
            self.login()
            replay = self.post('/api/auth/mfa/verify', {'code': code})
        self.assertEqual((replay.status_code, replay.json()['code']), (401, 'mfa_invalid_code'))
        device = MfaDevice.objects.get(user=self.user)
        self.assertEqual(device.last_used_step, step)
        self.assertEqual(device.failed_attempts, 1)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_expired_pending_attempt_is_removed_without_factor_accounting(self):
        self.login()
        session = self.client.session
        session['mfa_pending'] = {**session['mfa_pending'], 'ts': int(time.time()) - 301}
        session.save()
        response = self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        self.assertEqual(response.json(), {'code': 'mfa_session_expired', 'detail': 'Sign in again.'})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('mfa_pending', self.client.session)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 0)
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 10)

    @override_settings(MFA_LOCKOUT_THRESHOLD=2)
    def test_lockout_persists_after_correct_factor_and_new_primary_attempt(self):
        self.login()
        for count in (1, 2):
            response = self.post('/api/auth/mfa/verify', {'code': 'invalid'})
            self.assertEqual((response.status_code, response.json()['code']), (401, 'mfa_invalid_code'))
            self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, count)
        locked_at = MfaDevice.objects.get(user=self.user).locked_at
        self.assertIsNotNone(locked_at)
        self.login()
        response = self.post('/api/auth/mfa/verify', {'code': self.codes[0]})
        self.assertEqual((response.status_code, response.json()['code']), (403, 'mfa_locked'))
        device = MfaDevice.objects.get(user=self.user)
        self.assertEqual((device.failed_attempts, device.locked_at), (2, locked_at))
        self.assertEqual(mfa.remaining_recovery_codes(self.user), 10)


@override_settings(MFA_REQUIRED=True)
class EnforcementTests(HttpMixin, TestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)

    def test_password_enrollment_response_withholds_workspaces_until_confirmation(self):
        user = User.objects.create_user('enrollment-metadata', email='enroll@example.test', password=PW)
        workspace = Workspace.objects.create(owner=user, name='PRIVATE before enrollment')
        with CaptureQueriesContext(connection) as queries:
            response = self.login(user.username)
            self.assertEqual(response.json(), {'id': user.pk, 'username': user.username, 'email': user.email,
                                               'mfa_enrollment_required': True})
        self.assertEqual(response.status_code, 200)
        self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])
        self.assertEqual(set(self.client.get('/api/auth/me').json()), {'id', 'username', 'email'})
        begun = self.post('/api/auth/mfa/enroll/begin')
        self.assertEqual(set(begun.json()), {'secret', 'otpauth_uri', 'qr_svg'})
        done = self.post('/api/auth/mfa/enroll/confirm', {'code': self.code_now(begun.json()['secret'])})
        self.assertEqual((done.status_code, set(done.json())), (200, {'recovery_codes'}))
        self.assertEqual([w['id'] for w in self.client.get('/api/auth/me').json()['workspaces']], [workspace.pk])

    def test_account_switch_pending_and_expired_me_never_returns_previous_workspaces(self):
        a, _, a_codes = make_enrolled('metadata-A')
        b, _, b_codes = make_enrolled('metadata-B')
        a_workspace = Workspace.objects.create(owner=a, name='PRIVATE A workspace')
        b_workspace = Workspace.objects.create(owner=b, name='PRIVATE B workspace')
        for index, required in enumerate((True, False)):
            with self.subTest(required=required), override_settings(MFA_REQUIRED=required):
                self.client = APIClient(enforce_csrf_checks=True)
                self.login(a.username)
                self.assertEqual(self.post('/api/auth/mfa/verify', {'code': a_codes[index]}).status_code, 200)
                pending = self.login(b.username)
                self.assertEqual(set(pending.json()), {'mfa_required', 'passkey_available', 'email_code_available'})
                original = dict(self.client.session['mfa_pending'])
                for marker in (original, {**original, 'ts': int(time.time()) - 301}, {'uid': b.pk}):
                    session = self.client.session
                    session['mfa_pending'] = marker
                    session.save()
                    with CaptureQueriesContext(connection) as queries:
                        response = self.client.get('/api/auth/me')
                        self.assertEqual(response.json(), {'id': a.pk, 'username': a.username, 'email': a.email})
                    self.assertEqual(response.status_code, 200)
                    self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])
                    self.assertEqual(self.client.session['mfa_pending'], marker)
                # Retain the current ordinary-mode access policy, independently of response shaping.
                access = self.client.get('/api/workspaces/')
                self.assertEqual(access.status_code, 403 if required else 200)
                if not required:
                    self.assertEqual([w['id'] for w in access.json()], [a_workspace.pk])
                session = self.client.session
                session['mfa_pending'] = original
                session.save()
                done = self.post('/api/auth/mfa/verify', {'code': b_codes[index]})
                self.assertEqual(done.status_code, 200)
                self.assertEqual([w['id'] for w in done.json()['workspaces']], [b_workspace.pk])

    def test_unenrolled_user_is_restricted_until_enrolment_completes(self):
        User.objects.create_user(username="newbie", password=PW)
        response = self.login("newbie")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["mfa_enrollment_required"])
        blocked = self.client.get("/api/workspaces/")
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["code"], "mfa_enrollment_required")
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        state = self.client.get("/api/auth/mfa/status").json()
        self.assertEqual((state["enrolled"], state["required"], state["verified"]), (False, True, False))

        begin = self.post("/api/auth/mfa/enroll/begin")
        self.assertEqual(begin.status_code, 200)
        secret = begin.json()["secret"]
        self.assertTrue(begin.json()["otpauth_uri"].startswith("otpauth://totp/"))
        self.assertTrue(begin.json()["qr_svg"].lstrip().startswith("<svg"))
        self.assertNotIn(secret, begin.json()["qr_svg"])  # image carries modules, never the text key
        self.assertEqual(self.post("/api/auth/mfa/enroll/confirm", {"code": "000000"}).status_code, 400)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 403)

        done = self.post("/api/auth/mfa/enroll/confirm", {"code": self.code_now(secret)})
        self.assertEqual(done.status_code, 200)
        self.assertEqual(len(done.json()["recovery_codes"]), 10)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 200)
        state = self.client.get("/api/auth/mfa/status").json()
        self.assertEqual((state["enrolled"], state["verified"], state["recovery_codes_remaining"]), (True, True, 10))

    def test_enrolled_user_cannot_start_enrolment_again(self):
        _user, secret, _codes = make_enrolled()
        self.login()
        self.post("/api/auth/mfa/verify", {"code": self.code_now(secret)})
        response = self.post("/api/auth/mfa/enroll/begin")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "mfa_already_enrolled")

    def test_password_only_session_cannot_reach_api_or_admin(self):
        # A session created without our login view, as Django's /admin/ login would.
        user, secret, _codes = make_enrolled("op")
        user.is_staff = user.is_superuser = True
        user.save()
        self.client.force_login(user)
        blocked = self.client.get("/api/workspaces/")
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["code"], "mfa_required")
        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        # Verification completes it, after which both open.
        self.assertEqual(self.post("/api/auth/mfa/verify", {"code": self.code_now(secret)}).status_code, 200)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 200)
        self.assertEqual(self.client.get("/admin/").status_code, 200)

    def test_public_surfaces_stay_open_to_unverified_sessions(self):
        user, _secret, _codes = make_enrolled("op")
        self.client.force_login(user)
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/api/auth/mfa/status").status_code, 200)

    def test_no_enforcement_when_not_required(self):
        with override_settings(MFA_REQUIRED=False):
            user = User.objects.create_user(username="dev", password=PW)
            self.client.force_login(user)
            self.assertEqual(self.client.get("/api/workspaces/").status_code, 200)

    def test_enrollment_missing_begin_and_bad_confirm_have_distinct_contracts(self):
        user = User.objects.create_user(username='new-enrollment', password=PW)
        response = self.login(user.username)
        self.assertTrue(response.json()['mfa_enrollment_required'])
        self.assertEqual(self.client.session['_auth_user_id'], str(user.pk))
        self.assertIsNot(self.client.session.get('mfa_verified'), True)
        missing = self.post('/api/auth/mfa/enroll/confirm', {'code': 'invalid'})
        self.assertEqual((missing.status_code, missing.json()['code']), (400, 'mfa_not_started'))
        begun = self.post('/api/auth/mfa/enroll/begin')
        self.assertEqual(begun.status_code, 200)
        self.assertEqual(set(begun.json()), {'secret', 'otpauth_uri', 'qr_svg'})
        self.assertIn('no-store', begun['Cache-Control'])
        key = self.client.session.session_key
        device = MfaDevice.objects.get(user=user)
        encrypted = device.secret_encrypted
        self.assertIsNone(device.confirmed_at)
        for _ in range(2):
            bad = self.post('/api/auth/mfa/enroll/confirm', {'code': 'invalid'})
            self.assertEqual((bad.status_code, bad.json()['code']), (400, 'mfa_invalid_code'))
        device.refresh_from_db()
        # Enrollment confirmation is not charged to the sign-in failure counter.
        self.assertEqual((device.failed_attempts, device.locked_at, device.secret_encrypted), (0, None, encrypted))
        self.assertEqual(mfa.remaining_recovery_codes(user), 0)
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)
        done = self.post('/api/auth/mfa/enroll/confirm', {'code': self.code_now(begun.json()['secret'])})
        self.assertEqual(done.status_code, 200)
        self.assertEqual(set(done.json()), {'recovery_codes'})
        self.assertEqual(len(done.json()['recovery_codes']), 10)
        self.assertNotEqual(self.client.session.session_key, key)
        self.assertFalse(Session.objects.filter(session_key=key).exists())
        self.assertIs(self.client.session['mfa_verified'], True)
        status = self.client.get('/api/auth/mfa/status')
        self.assertEqual(status.json(), {'enrolled': True, 'required': True, 'verified': True, 'recovery_codes_remaining': 10})
        self.assertNotIn('recovery_codes', status.json())
        stored = list(device.recovery_codes.values_list('code_hash', flat=True))
        for code in done.json()['recovery_codes']:
            self.assertTrue(any(totp.check_recovery_code(code, value) for value in stored))
        before = list(device.recovery_codes.values())
        again = self.post('/api/auth/mfa/enroll/confirm', {'code': 'invalid'})
        self.assertEqual((again.status_code, again.json()['code']), (409, 'mfa_already_enrolled'))
        self.assertNotIn('recovery_codes', again.json())
        self.assertEqual(list(device.recovery_codes.values()), before)

    def test_authenticated_factor_completion_cycles_session_without_rotating_csrf(self):
        user, _secret, codes = make_enrolled('existing-session')
        self.client.force_login(user)
        key = self.client.session.session_key
        csrf = self.client.get('/api/auth/csrf').json()['csrfToken']
        done = self.post('/api/auth/mfa/verify', {'code': codes[0]})
        self.assertEqual(done.status_code, 200)
        self.assertNotEqual(self.client.session.session_key, key)
        self.assertFalse(Session.objects.filter(session_key=key).exists())
        # This completion cycles the key; unlike Django login, it does not itself
        # rotate CSRF. The pre-completion token remains valid for the logout POST.
        response = self.client.post('/api/auth/logout', HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code, 204)


class AdminResetTests(TestCase):
    def test_admin_shows_no_secrets_and_deleting_resets(self):
        user, secret, codes = make_enrolled("target")
        operator = User.objects.create_superuser(username="op", password=PW)
        self.client.force_login(operator)
        device = MfaDevice.objects.get(user=user)
        page = self.client.get(f"/admin/accounts/mfadevice/{device.pk}/change/")
        self.assertEqual(page.status_code, 200)
        body = page.content.decode()
        for secret_text in (secret, device.secret_encrypted, codes[0]):
            self.assertNotIn(secret_text, body)
        response = self.client.post(f"/admin/accounts/mfadevice/{device.pk}/delete/", {"post": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(mfa.is_enrolled(user))
        self.assertEqual(self.client.get("/admin/accounts/mfadevice/add/").status_code, 403)


class ThrottleTests(HttpMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient(enforce_csrf_checks=True)

    @override_settings(AUTH_THROTTLE_RATES={"auth_login": "3/min"})
    def test_login_attempts_are_rate_limited(self):
        User.objects.create_user(username="alice", password=PW)
        codes = [self.post("/api/auth/login", {"username": "alice", "password": "wrong"}).status_code for _ in range(4)]
        self.assertEqual(codes, [401, 401, 401, 429])

    @override_settings(AUTH_THROTTLE_RATES={"mfa": "3/min"})
    def test_code_attempts_are_rate_limited(self):
        codes = [self.post("/api/auth/mfa/verify", {"code": "000000"}).status_code for _ in range(4)]
        self.assertEqual(codes, [401, 401, 401, 429])

    def test_unthrottled_when_no_rate_configured(self):
        User.objects.create_user(username="alice", password=PW)
        for _ in range(12):
            self.assertEqual(self.post("/api/auth/login", {"username": "alice", "password": "wrong"}).status_code, 401)

    @override_settings(AUTH_THROTTLE_RATES={'auth_login': '2/min', 'mfa': '2/min'})
    def test_throttle_headers_scopes_and_ip_counters_remain_distinct(self):
        User.objects.create_user(username='alice', password=PW)
        for _ in range(2):
            self.assertEqual(self.login().status_code, 200)
        blocked = self.login()
        self.assertEqual((blocked.status_code, blocked.json()['code']), (429, 'throttled'))
        self.assertEqual(set(blocked.json()), {'detail', 'code'})
        self.assertTrue(1 <= int(blocked['Retry-After']) <= 60)
        # A separate scope still reaches validation; no enrolled device exists.
        factor = self.post('/api/auth/mfa/verify', {'code': 'invalid'})
        self.assertEqual((factor.status_code, factor.json()['code']), (400, 'mfa_not_enrolled'))
        token = self.client.get('/api/auth/csrf').json()['csrfToken']
        other_ip = self.client.post('/api/auth/login', {'username': 'alice', 'password': 'wrong'}, format='json',
                                    HTTP_X_CSRFTOKEN=token, REMOTE_ADDR='198.51.100.2')
        self.assertEqual((other_ip.status_code, other_ip.json()['code']), (401, 'invalid_credentials'))


@override_settings(JTH_GATEWAY=False, AUTH_THROTTLE_RATES={})
class EnrollmentDisclosureHttpTests(HttpMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(username="binding-http", password=PW)
        self.client = APIClient(enforce_csrf_checks=True)

    def test_required_and_optional_two_session_replacement_and_completion(self):
        import json
        import re
        for required in (True, False):
            with self.subTest(required=required), override_settings(MFA_REQUIRED=required):
                MfaDevice.objects.filter(user=self.user).delete()
                self.client = APIClient(enforce_csrf_checks=True)
                other = APIClient(enforce_csrf_checks=True)
                self.login(self.user.username)
                self.login(self.user.username, client=other)
                begun = self.post('/api/auth/mfa/enroll/begin')
                self.assertEqual(set(begun.json()), {'secret', 'otpauth_uri', 'qr_svg'})
                binding = begun.get('X-JTH-Enrollment-Disclosure')
                self.assertIsNotNone(binding, 'Successful ordinary issuance requires its atomic binding header.')
                def snapshot():
                    page = self.client.get('/auth/existing/')
                    return json.loads(re.search(r'<script id="ordinary-auth-presentation" type="application/json">(.*?)</script>', page.content.decode()).group(1))
                self.assertTrue(snapshot()['enrollment_disclosure_binding'] == binding)
                second = self.post('/api/auth/mfa/enroll/begin', client=other)
                self.assertTrue(snapshot()['enrollment_disclosure_binding'] != binding)
                done = self.post('/api/auth/mfa/enroll/confirm', {'code': self.code_now(second.json()['secret'])}, client=other)
                self.assertEqual(done.status_code, 200)
                state = snapshot()
                self.assertIsNone(state['enrollment_disclosure_binding'])
                self.assertEqual(state['phase'], 'verification_required' if required else 'verified')
                self.assertEqual(self.client.get('/api/workspaces/').status_code, 403 if required else 200)
                self.assertIsNone(self.client.get('/api/auth/me').get('X-JTH-Enrollment-Disclosure'))


    def test_header_captures_issued_attempt_even_if_replaced_before_response_render(self):
        self.login(self.user.username)
        captured = []
        def restart_after_issue(uri):
            row = MfaDevice.objects.get(user=self.user)
            captured.append(mfa._disclosure_binding(row, self.client.session.session_key))
            mfa.begin_enrollment(self.user)
            return '<svg></svg>'
        with mock.patch('accounts.views._qr_svg', side_effect=restart_after_issue):
            response = self.post('/api/auth/mfa/enroll/begin')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get('X-JTH-Enrollment-Disclosure') == captured[0])
        self.assertTrue(response.get('X-JTH-Enrollment-Disclosure') != mfa.current_enrollment_disclosure(self.user, self.client.session.session_key))

    def test_passive_metadata_exposes_only_opaque_binding_and_never_writes(self):
        from accounts.models import MfaRecoveryCode
        self.login(self.user.username)
        begun = self.post('/api/auth/mfa/enroll/begin')
        device = MfaDevice.objects.get(user=self.user)
        before = (dict(self.client.session), list(MfaRecoveryCode.objects.values()), device.secret_encrypted)
        for _ in range(2):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get('/auth/existing/')
            self.assertFalse(any(q['sql'].lstrip().upper().startswith(('UPDATE', 'INSERT', 'DELETE')) for q in queries))
            for secret in (begun.json()['secret'], begun.json()['otpauth_uri'], device.secret_encrypted, self.client.session.session_key):
                self.assertTrue(secret not in response.content.decode(), 'Passive HTML must not expose sensitive binding inputs.')
        device.refresh_from_db()
        self.assertTrue(before == (dict(self.client.session), list(MfaRecoveryCode.objects.values()), device.secret_encrypted))
