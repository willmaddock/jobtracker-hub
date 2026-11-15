"""Passwordless email sign-in and sign-up over real cookie sessions. Mail goes to the in-memory outbox."""
import re
import time
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.contrib.sessions.models import Session
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from . import email_signin
from .models import EmailCode, MfaDevice, SignInCode, User, Workspace
from .tests_mfa_login import HttpMixin, make_enrolled

# Historical isolated development compatibility, never the production provisioning policy.
SETTINGS = dict(EMAIL_SIGNIN_ENABLED=True, EMAIL_SIGNUP_OPEN=True,
                ADMIN_ONLY_ACCOUNT_PROVISIONING=False, MFA_EMAIL_FROM="no-reply@example.test")
ADDRESS = "newcomer@example.test"


def last_code():
    return re.search(r"code is (\d{6})", mail.outbox[-1].body).group(1)


class Base(HttpMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient(enforce_csrf_checks=True)

    def start(self, address=ADDRESS, client=None):
        return self.post("/api/auth/email/start", {"email": address}, client)

    def verify(self, code, address=ADDRESS, client=None):
        return self.post("/api/auth/email/verify", {"email": address, "code": code}, client)

    def backdate(self, seconds=3700):
        SignInCode.objects.update(created_at=timezone.now() - timedelta(seconds=seconds))

    def sign_in(self, address=ADDRESS):
        self.assertEqual(self.start(address).status_code, 200)
        return self.verify(last_code(), address)


@override_settings(**SETTINGS)
class SignUpAndSignInTests(Base):
    """Development-only signup compatibility; production prevention is tested separately."""
    def test_options_follow_settings(self):
        self.assertEqual(self.client.get("/api/auth/options").json(), {"email_signin": True, "signup_open": True})
        with override_settings(EMAIL_SIGNUP_OPEN=False):
            self.assertEqual(self.client.get("/api/auth/options").json(), {"email_signin": True, "signup_open": False})
        with override_settings(EMAIL_SIGNIN_ENABLED=False):
            self.assertEqual(self.client.get("/api/auth/options").json(), {"email_signin": False, "signup_open": False})

    def test_unknown_address_creates_an_account_with_an_empty_default_workspace(self):
        response = self.start()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"sent": True})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [ADDRESS])
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)  # a code alone signs nobody in
        done = self.verify(last_code())
        self.assertEqual(done.status_code, 200, done.content)
        body = done.json()
        self.assertEqual(body["email"], ADDRESS)
        self.assertEqual(body["mfa_method"], "email_signin")
        self.assertTrue(body["new_account"])
        user = User.objects.get(email=ADDRESS)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(list(Workspace.objects.filter(owner=user).values_list("name", flat=True)), ["My job search"])
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 200)

    def test_existing_account_signs_in_without_a_new_account(self):
        User.objects.create_user(username="alice", email="Alice@Example.test", password="x")
        self.assertEqual(self.start("alice@example.test").status_code, 200)
        done = self.verify(last_code(), "ALICE@example.test")
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json()["username"], "alice")
        self.assertFalse(done.json()["new_account"])
        self.assertEqual(User.objects.count(), 1)

    def test_code_is_single_use(self):
        self.start()
        code = last_code()
        self.assertEqual(self.verify(code).status_code, 200)
        self.post("/api/auth/logout")
        self.assertEqual(self.verify(code).status_code, 401)

    def test_wrong_code_signs_nobody_in_and_five_misses_burn_the_code(self):
        self.start()
        good = last_code()
        bad = "000000" if good != "000000" else "111111"
        for _ in range(5):
            response = self.verify(bad)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["code"], "email_code_invalid")
        self.assertEqual(self.verify(good).status_code, 401)  # burned: ask for a new one
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.assertFalse(User.objects.filter(email=ADDRESS).exists())

    def test_expired_code_is_refused(self):
        self.start()
        SignInCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.verify(last_code()).status_code, 401)

    def test_code_for_another_address_is_refused(self):
        self.start()
        self.assertEqual(self.verify(last_code(), "someone-else@example.test").status_code, 401)

    def test_a_new_code_replaces_the_old_one(self):
        self.start()
        first = last_code()
        self.backdate(120)
        self.start()
        second = last_code()
        if first != second:
            self.assertEqual(self.verify(first).status_code, 401)
        self.assertEqual(self.verify(second).status_code, 200)

    def test_invalid_address_is_a_400(self):
        response = self.start("not an address")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "email_invalid")
        self.assertEqual(self.start("x" * 160 + "@example.test").status_code, 400)

    def test_send_failure_leaves_no_usable_code(self):
        with mock.patch("accounts.email_signin.EmailMessage.send", side_effect=OSError("smtp down")):
            response = self.start()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["code"], "email_code_send_failed")
        self.assertEqual(SignInCode.objects.count(), 0)


@override_settings(**SETTINGS)
class WhoMayUseItTests(Base):
    @override_settings(EMAIL_SIGNUP_OPEN=False)
    def test_signup_closed_sends_nothing_and_creates_nothing(self):
        response = self.start()
        self.assertEqual(response.status_code, 200)  # same answer as for an address that can sign in
        self.assertEqual(response.json(), {"sent": True})
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.verify("123456").status_code, 401)
        self.assertFalse(User.objects.filter(email=ADDRESS).exists())

    @override_settings(EMAIL_SIGNUP_OPEN=False)
    def test_signup_closed_still_lets_existing_accounts_in(self):
        User.objects.create_user(username="alice", email=ADDRESS, password="x")
        self.assertEqual(self.sign_in().status_code, 200)

    def test_cooldown_looks_the_same_for_an_address_that_cannot_sign_in(self):
        User.objects.create_user(username="boss", email="boss@example.test", password="x", is_staff=True)
        for address in (ADDRESS, "boss@example.test"):
            self.assertEqual(self.start(address).status_code, 200)
            again = self.start(address)
            self.assertEqual(again.status_code, 429, address)
            self.assertEqual(again.json()["code"], "email_code_wait")
            self.assertIn("Retry-After", again)
        self.assertEqual(len(mail.outbox), 1)  # only the sign-up address was emailed

    def test_hourly_cap(self):
        for _ in range(5):
            self.assertEqual(self.start().status_code, 200)
            self.backdate(61)
        sixth = self.start()
        self.assertEqual(sixth.status_code, 429)
        self.assertGreater(sixth.json()["retry_after"], 60)

    def test_staff_without_an_authenticator_cannot_use_it(self):
        User.objects.create_user(username="boss", email="boss@example.test", password="x", is_superuser=True)
        self.assertEqual(self.start("boss@example.test").status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.verify("123456", "boss@example.test").status_code, 401)

    def test_inactive_account_cannot_use_it(self):
        User.objects.create_user(username="gone", email=ADDRESS, password="x", is_active=False)
        self.start()
        self.assertEqual(len(mail.outbox), 0)

    def test_two_accounts_with_one_address_are_refused_not_guessed(self):
        User.objects.create_user(username="a", email=ADDRESS, password="x")
        User.objects.create_user(username="b", email=ADDRESS, password="x")
        self.start()
        self.assertEqual(len(mail.outbox), 0)

    def test_a_username_equal_to_the_address_blocks_sign_up(self):
        User.objects.create_user(username=ADDRESS, email="other@example.test", password="x")
        self.start()
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(User.objects.count(), 1)

    def test_disabled_server_answers_404(self):
        with override_settings(EMAIL_SIGNIN_ENABLED=False):
            self.assertEqual(self.start().status_code, 404)
            self.assertEqual(self.verify("123456").status_code, 404)

    def test_needs_a_sender_address(self):
        with override_settings(MFA_EMAIL_FROM=""):
            self.assertEqual(self.start().status_code, 404)


@override_settings(**SETTINGS)
class MfaInteractionTests(Base):
    def setUp(self):
        super().setUp()
        self.user, self.secret, self.codes = make_enrolled()
        self.user.email = ADDRESS
        self.user.save()

    def test_enrolled_account_is_still_asked_for_its_authenticator(self):
        done = self.sign_in()
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json(), {"mfa_required": True, "passkey_available": False, "email_code_available": False})
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 401)
        finished = self.post("/api/auth/mfa/verify", {"code": self.code_now(self.secret)})
        self.assertEqual(finished.status_code, 200)
        self.assertEqual(finished.json()["username"], "alice")
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 200)

    def test_staff_with_an_authenticator_may_use_it_and_still_needs_the_authenticator(self):
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        self.assertEqual(self.sign_in().json()["mfa_required"], True)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    @override_settings(MFA_REQUIRED=True, EMAIL_SIGNIN_SATISFIES_MFA=True)
    def test_satisfies_mfa_never_downgrades_an_enrolled_account(self):
        self.assertEqual(self.sign_in().json()["mfa_required"], True)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 401)


@override_settings(**SETTINGS, MFA_REQUIRED=True)
class MfaRequiredTests(Base):
    @override_settings(EMAIL_SIGNIN_SATISFIES_MFA=True)
    def test_emailed_code_is_enough_when_the_operator_says_so(self):
        done = self.sign_in()
        self.assertEqual(done.status_code, 200)
        self.assertNotIn("mfa_enrollment_required", done.json())
        self.assertEqual(set(done.json()), {'id', 'username', 'email', 'workspaces', 'mfa_method', 'new_account'})
        self.assertEqual(done.json()['mfa_method'], 'email_signin')
        self.assertEqual(done.json()['workspaces'], self.client.get('/api/auth/me').json()['workspaces'])
        self.assertEqual(len(done.json()['workspaces']), 1)
        self.assertEqual(self.client.get("/api/workspaces/").status_code, 200)

    @override_settings(EMAIL_SIGNIN_SATISFIES_MFA=False)
    def test_otherwise_authenticator_enrolment_is_still_required(self):
        done = self.sign_in()
        self.assertEqual(done.status_code, 200)
        self.assertTrue(done.json()["mfa_enrollment_required"])
        blocked = self.client.get("/api/workspaces/")
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["code"], "mfa_enrollment_required")


@override_settings(**SETTINGS, AUTH_THROTTLE_RATES={"email_signin": "3/min"})
class ThrottleTests(Base):
    def test_requests_per_ip_are_limited(self):
        for index in range(3):
            self.assertEqual(self.start(f"user{index}@example.test").status_code, 200)
        self.assertEqual(self.start("user9@example.test").status_code, 429)


@override_settings(**{**SETTINGS, 'ADMIN_ONLY_ACCOUNT_PROVISIONING': True,
                      'MAILERS': {'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}}})
class AdministratorOnlyProvisioningTests(Base):
    """Hosted policy wins even over a forced runtime open-signup flag."""

    def test_unknown_requests_and_direct_service_calls_never_provision(self):
        self.assertEqual(self.client.get('/api/auth/options').json(),
                         {'email_signin': True, 'signup_open': False})
        for index in range(2):
            self.assertEqual((self.start().status_code, len(mail.outbox)), (200, 0))
            row = SignInCode.objects.latest('created_at')
            self.assertIsNotNone(row.used_at)
            self.assertEqual(self.verify('123456').status_code, 401)
            self.backdate()
        email_signin.request_code('direct@example.test')
        with self.assertRaises(email_signin.InvalidCode):
            email_signin.verify_code('direct@example.test', '123456')
        self.assertFalse(User.objects.exists())
        self.assertFalse(Workspace.objects.exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_missing_and_invalid_policy_fail_closed(self):
        for policy in (None, '', 'false', 'true', 0, 1, [], {}):
            with self.subTest(policy=policy), override_settings(ADMIN_ONLY_ACCOUNT_PROVISIONING=policy):
                self.assertFalse(email_signin.signup_open())
                self.assertEqual(email_signin.lookup(ADDRESS), ('blocked', None))
        with override_settings():
            delattr(email_signin.settings, 'ADMIN_ONLY_ACCOUNT_PROVISIONING')
            self.assertFalse(email_signin.signup_open())
            self.assertEqual(email_signin.lookup(ADDRESS), ('blocked', None))

    def test_codes_issued_before_either_policy_or_signup_closure_cannot_provision(self):
        for closure in ({'ADMIN_ONLY_ACCOUNT_PROVISIONING': True}, {'EMAIL_SIGNUP_OPEN': False}):
            with self.subTest(closure=closure):
                self.backdate()
                with override_settings(ADMIN_ONLY_ACCOUNT_PROVISIONING=False):
                    self.start()
                    code = last_code()
                    with override_settings(**closure):
                        response = self.verify(code)
                self.assertEqual((response.status_code, response.json()['code']), (401, 'email_code_invalid'))
                self.assertFalse(User.objects.exists())
                self.assertFalse(Workspace.objects.exists())
                self.assertNotIn('_auth_user_id', self.client.session)

    def test_final_creation_guard_rejects_stale_new_account_eligibility(self):
        with override_settings(ADMIN_ONLY_ACCOUNT_PROVISIONING=False):
            self.start()
            code = last_code()
        # A stale eligibility result cannot bypass the independent write-boundary guard.
        with mock.patch('accounts.email_signin.lookup', return_value=('new', None)):
            with CaptureQueriesContext(connection) as queries:
                with self.assertRaises(email_signin.InvalidCode):
                    email_signin.verify_code(ADDRESS, code)
        tables = (User._meta.db_table, Workspace._meta.db_table)
        self.assertFalse([q['sql'] for q in queries if q['sql'].lower().startswith('insert')
                          and any(table in q['sql'] for table in tables)])
        self.assertFalse(User.objects.exists())
        self.assertFalse(Workspace.objects.exists())

    def test_account_changes_after_code_issuance_do_not_fall_through_to_signup(self):
        for change in ('deleted', 'inactive', 'ambiguous', 'changed_email'):
            with self.subTest(change=change):
                address = f'{change}@example.test'
                user = User.objects.create_user(change, email=address)
                self.start(address)
                code = last_code()
                if change == 'deleted':
                    user.delete()
                elif change == 'inactive':
                    User.objects.filter(pk=user.pk).update(is_active=False)
                elif change == 'ambiguous':
                    User.objects.create_user('duplicate', email=address)
                else:
                    User.objects.filter(pk=user.pk).update(email='changed@example.test')
                counts = (User.objects.count(), Workspace.objects.count())
                response = self.verify(code, address)
                self.assertEqual((response.status_code, response.json()['code']), (401, 'email_code_invalid'))
                self.assertEqual((User.objects.count(), Workspace.objects.count()), counts)
                self.assertNotIn('_auth_user_id', self.client.session)
                self.assertNotIn('mfa_pending', self.client.session)

    def test_existing_accounts_retain_optional_required_and_policy_accepted_completion(self):
        user = User.objects.create_user('provisioned', email=ADDRESS)
        for required, satisfies in ((False, False), (True, False), (True, True)):
            with self.subTest(required=required, satisfies=satisfies), override_settings(
                    MFA_REQUIRED=required, EMAIL_SIGNIN_SATISFIES_MFA=satisfies):
                self.client = APIClient(enforce_csrf_checks=True)
                self.backdate()
                done = self.sign_in()
                self.assertEqual(done.status_code, 200)
                self.assertIs(done.json()['new_account'], False)
                self.assertEqual(done.json()['id'], user.pk)
                if required and not satisfies:
                    self.assertIs(done.json()['mfa_enrollment_required'], True)
                    self.assertNotIn('workspaces', done.json())
                    self.assertEqual(self.client.get('/api/workspaces/').status_code, 403)
                else:
                    self.assertEqual(done.json()['workspaces'], [])
                    self.assertEqual(self.client.get('/api/workspaces/').status_code, 200)
                self.assertEqual(User.objects.count(), 1)
                self.assertFalse(Workspace.objects.exists())

    def test_generic_acknowledgment_and_resend_headers_remain_equal(self):
        User.objects.create_user('known', email=ADDRESS)
        now = timezone.now()
        with mock.patch('accounts.email_signin.timezone.now', return_value=now):
            for address in (ADDRESS, 'unknown@example.test'):
                response = self.start(address)
                self.assertEqual((response.status_code, response.json()), (200, {'sent': True}))
                self.assertIn('no-store', response['Cache-Control'])
                again = self.start(address)
                self.assertEqual((again.status_code, again.json()['code'], again['Retry-After']),
                                 (429, 'email_code_wait', '60'))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual((User.objects.count(), Workspace.objects.count()), (1, 0))

    @override_settings(MFA_REQUIRED=True, MFA_EMAIL_CODES_ENABLED=True)
    def test_existing_enrolled_account_keeps_independent_factors_and_restricted_metadata(self):
        user, secret, recovery = make_enrolled('provisioned-enrolled')
        user.email = ADDRESS
        user.save(update_fields=['email'])
        MfaDevice.objects.filter(user=user).update(email_codes_address=ADDRESS)
        workspace = Workspace.objects.create(owner=user, name='Private provisioned workspace')
        for code in (self.code_now(secret), recovery[0]):
            self.client = APIClient(enforce_csrf_checks=True)
            self.backdate()
            response = self.sign_in()
            self.assertEqual(response.json(), {'mfa_required': True, 'passkey_available': False,
                                                'email_code_available': False})
            self.assertNotIn('workspaces', response.json())
            for path, payload in (('/api/auth/mfa/email/send', {}),
                                  ('/api/auth/mfa/email/verify', {'code': '123456'})):
                denied = self.post(path, payload)
                self.assertEqual((denied.status_code, denied.json()['code']), (403, 'mfa_method_not_allowed'))
            done = self.post('/api/auth/mfa/verify', {'code': code})
            self.assertEqual(done.status_code, 200, done.content)
            self.assertEqual([w['id'] for w in done.json()['workspaces']], [workspace.pk])
        self.assertEqual((User.objects.count(), Workspace.objects.count()), (1, 1))

    def test_existing_smtp_failure_distinction_is_unchanged(self):
        User.objects.create_user('known', email=ADDRESS)
        with mock.patch('accounts.email_signin.EmailMessage.send', side_effect=OSError('synthetic failure')):
            known, unknown = self.start(), self.start('unknown@example.test')
        self.assertEqual((known.status_code, known.json()['code']), (502, 'email_code_send_failed'))
        self.assertEqual((unknown.status_code, unknown.json()), (200, {'sent': True}))
        self.assertFalse(SignInCode.objects.filter(address=ADDRESS).exists())
        self.assertEqual((User.objects.count(), Workspace.objects.count()), (1, 0))


class UnitTests(TestCase):
    def test_normalize_address(self):
        self.assertEqual(email_signin.normalize_address("  Bob@Example.TEST "), "bob@example.test")
        for bad in ("", "bob", "bob@", "a b@example.test"):
            with self.assertRaises(email_signin.InvalidAddress):
                email_signin.normalize_address(bad)


@override_settings(**{**SETTINGS, 'EMAIL_SIGNUP_OPEN': False,
                      'MAILERS': {'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}}})
class PrimaryEmailContractTests(Base):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user('email-contract', email=ADDRESS, password='fixture')

    def test_anonymous_and_authenticated_csrf_rejections_do_not_send_or_consume_codes(self):
        response = self.client.post('/api/auth/email/start', {'email': ADDRESS}, format='json')
        self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        self.assertFalse(SignInCode.objects.exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.start().status_code, 200)
        code = last_code()
        token = self.client.get('/api/auth/csrf').json()['csrfToken']
        for headers in ({}, {'HTTP_X_CSRFTOKEN': 'invalid'},
                        {'HTTP_X_CSRFTOKEN': token, 'HTTP_ORIGIN': 'https://foreign.example'}):
            response = self.client.post('/api/auth/email/verify', {'email': ADDRESS, 'code': code},
                                        format='json', **headers)
            self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        row = SignInCode.objects.get(address=ADDRESS)
        self.assertEqual(row.attempts, 0)
        self.assertIsNone(row.used_at)
        self.client.force_login(self.user)
        for path, payload in [('/api/auth/email/start', {'email': ADDRESS}),
                              ('/api/auth/email/verify', {'email': ADDRESS, 'code': code})]:
            response = self.client.post(path, payload, format='json')
            self.assertEqual((response.status_code, response.json()['code']), (403, 'csrf_failed'))
        self.assertEqual(len(mail.outbox), 1)
        row.refresh_from_db()
        self.assertEqual(row.attempts, 0)
        self.assertIsNone(row.used_at)

    def test_known_and_unknown_addresses_share_response_and_exact_resend_contract(self):
        now = timezone.now()
        with mock.patch('accounts.email_signin.timezone.now', return_value=now):
            for address in (ADDRESS, 'absent@example.test'):
                first = self.start(address)
                self.assertEqual((first.status_code, first.json()), (200, {'sent': True}))
                self.assertIn('no-store', first['Cache-Control'])
                again = self.start(address)
                self.assertEqual(again.status_code, 429)
                self.assertEqual(again.json(), {
                    'code': 'email_code_wait',
                    'detail': 'A code was sent recently. Wait a moment before asking for another.',
                    'retry_after': 60,
                })
                self.assertEqual(again['Retry-After'], '60')
                self.assertIn('no-store', again['Cache-Control'])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [ADDRESS])
        eligible = SignInCode.objects.get(address=ADDRESS)
        blocked = SignInCode.objects.get(address='absent@example.test')
        self.assertIsNone(eligible.used_at)
        self.assertIsNotNone(blocked.used_at)
        self.assertEqual(eligible.expires_at, now + timedelta(minutes=10))
        self.assertEqual(User.objects.count(), 1)
        self.assertFalse(Workspace.objects.exists())

    def test_email_attempt_counters_commit_and_burn_without_creating_session(self):
        self.start()
        good = last_code()
        bad = '000000' if good != '000000' else '111111'
        for attempt in range(1, 6):
            response = self.verify(bad)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json(), {'code': 'email_code_invalid', 'detail': 'That code is not valid or has expired.'})
            self.assertIn('no-store', response['Cache-Control'])
            row = SignInCode.objects.get(address=ADDRESS)
            self.assertEqual(row.attempts, attempt)
            self.assertEqual(row.used_at is not None, attempt == 5)
            self.assertNotIn('_auth_user_id', self.client.session)
        burned_at = row.used_at
        self.assertEqual(self.verify(good).status_code, 401)
        row.refresh_from_db()
        self.assertEqual((row.attempts, row.used_at), (5, burned_at))
        self.assertEqual(User.objects.count(), 1)

    def test_expired_email_code_is_not_consumed_or_charged_as_a_guess(self):
        self.start()
        code = last_code()
        SignInCode.objects.update(expires_at=timezone.now()-timedelta(seconds=1))
        response = self.verify(code)
        self.assertEqual((response.status_code, response.json()['code']), (401, 'email_code_invalid'))
        row = SignInCode.objects.get(address=ADDRESS)
        self.assertEqual(row.attempts, 0)
        self.assertIsNone(row.used_at)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_primary_email_completion_rotates_session_and_consumes_only_its_code(self):
        self.start()
        code = last_code()
        session = self.client.session
        session['anonymous_fixture'] = True
        session.save()
        key = session.session_key
        csrf = self.client.get('/api/auth/csrf').json()['csrfToken']
        response = self.verify(code)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {'id', 'username', 'email', 'workspaces', 'mfa_method', 'new_account'})
        self.assertEqual((response.json()['id'], response.json()['mfa_method'], response.json()['new_account']),
                         (self.user.pk, 'email_signin', False))
        self.assertNotEqual(self.client.session.session_key, key)
        self.assertFalse(Session.objects.filter(session_key=key).exists())
        self.assertIs(self.client.session['mfa_verified'], True)
        self.assertNotIn('mfa_pending', self.client.session)
        row = SignInCode.objects.get(address=ADDRESS)
        self.assertEqual(row.attempts, 1)
        self.assertIsNotNone(row.used_at)
        old_token = self.client.post('/api/auth/logout', HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual((old_token.status_code, old_token.json()['code']), (403, 'csrf_failed'))
        self.assertFalse(Workspace.objects.exists())

    @override_settings(AUTH_THROTTLE_RATES={'email_signin': '2/min'})
    def test_email_start_and_verify_share_ip_throttle_distinct_from_resend_error(self):
        self.assertEqual(self.start().status_code, 200)
        self.assertEqual(self.verify('invalid').status_code, 401)
        blocked = self.start('another@example.test')
        self.assertEqual((blocked.status_code, blocked.json()['code']), (429, 'throttled'))
        self.assertEqual(set(blocked.json()), {'detail', 'code'})
        self.assertTrue(1 <= int(blocked['Retry-After']) <= 60)
        self.assertEqual(len(mail.outbox), 1)
        self.assertFalse(SignInCode.objects.filter(address='another@example.test').exists())

    @override_settings(MFA_REQUIRED=True, EMAIL_SIGNIN_SATISFIES_MFA=False)
    def test_primary_email_enrollment_phase_has_identity_but_no_verified_product_access(self):
        Workspace.objects.create(owner=self.user, name='PRIVATE email enrollment workspace')
        self.start()
        with CaptureQueriesContext(connection) as queries:
            response = self.verify(last_code())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'id': self.user.pk, 'username': self.user.username, 'email': ADDRESS,
                                           'mfa_enrollment_required': True, 'new_account': False})
        self.assertFalse([q['sql'] for q in queries if Workspace._meta.db_table in q['sql'].lower()])
        self.assertIs(response.json()['mfa_enrollment_required'], True)
        self.assertEqual(self.client.session['_auth_user_id'], str(self.user.pk))
        self.assertIsNot(self.client.session.get('mfa_verified'), True)
        self.assertNotIn('mfa_pending', self.client.session)
        self.assertEqual(self.client.get('/api/auth/me').status_code, 200)
        self.assertEqual(self.client.get('/api/auth/me').json(),
                         {'id': self.user.pk, 'username': self.user.username, 'email': ADDRESS})
        self.assertEqual(self.client.get('/api/auth/mfa/status').json(), {
            'enrolled': False, 'required': True, 'verified': False, 'recovery_codes_remaining': 0,
        })
        for url in ('/api/workspaces/', '/api/account/passkeys/', '/api/account/mfa/email/'):
            response = self.client.get(url)
            self.assertEqual((response.status_code, response.json()['code']), (403, 'mfa_enrollment_required'))
        for url in ('/app/account/profile/', '/app/account/preferences/'):
            response = self.client.get(url)
            self.assertEqual((response.status_code, response['Location']), (302, '/'))


@override_settings(**{**SETTINGS, 'EMAIL_SIGNUP_OPEN': False, 'MFA_EMAIL_CODES_ENABLED': True,
                      'MAILERS': {'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}}})
class PrimaryEmailFactorOfferTests(Base):
    def setUp(self):
        super().setUp()
        self.user, self.secret, self.codes = make_enrolled('factor-offer')
        self.user.email = ADDRESS
        self.user.save(update_fields=['email'])
        MfaDevice.objects.filter(user=self.user).update(email_codes_address=ADDRESS)

    def test_password_and_email_primary_offer_different_factors_with_same_pending_schema(self):
        password = self.login(self.user.username)
        self.assertEqual(password.json(), {'mfa_required': True, 'passkey_available': False, 'email_code_available': True})
        password_pending = dict(self.client.session['mfa_pending'])
        email = self.sign_in()
        self.assertEqual(email.json(), {'mfa_required': True, 'passkey_available': False, 'email_code_available': False})
        email_pending = dict(self.client.session['mfa_pending'])
        self.assertEqual(password_pending['uid'], email_pending['uid'])
        self.assertEqual(set(password_pending), {'uid', 'ts', 'primary_method'})
        self.assertEqual(set(email_pending), {'uid', 'ts', 'primary_method'})
        self.assertEqual(password_pending['primary_method'], 'password')
        self.assertEqual(email_pending['primary_method'], 'email')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertIsNot(self.client.session.get('mfa_verified'), True)

    def test_primary_email_rejects_emailed_mfa_send_and_direct_verify(self):
        # Replaces the bypass-success characterization preserved in 24c04a1.
        response = self.sign_in()
        self.assertIs(response.json()['email_code_available'], False)
        pending = dict(self.client.session['mfa_pending'])
        mail.outbox.clear()
        sent = self.post('/api/auth/mfa/email/send')
        self.assertEqual(sent.status_code, 403, sent.content)
        self.assertEqual(sent.json()['code'], 'mfa_method_not_allowed')
        completed = self.post('/api/auth/mfa/email/verify', {'code': '123456'})
        self.assertEqual((completed.status_code, completed.json()['code']), (403, 'mfa_method_not_allowed'))
        self.assertEqual(mail.outbox, [])
        self.assertFalse(EmailCode.objects.filter(device__user=self.user).exists())
        self.assertEqual(MfaDevice.objects.get(user=self.user).failed_attempts, 0)
        self.assertEqual(self.client.session['mfa_pending'], pending)
        self.assertIsNot(self.client.session.get('mfa_verified'), True)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_old_password_code_cannot_complete_email_primary_under_either_mfa_policy(self):
        for required in (False, True):
            with self.subTest(required=required), override_settings(MFA_REQUIRED=required):
                self.backdate()
                EmailCode.objects.update(created_at=timezone.now() - timedelta(hours=2))
                self.assertEqual(self.login(self.user.username).status_code, 200)
                self.assertEqual(self.post('/api/auth/mfa/email/send').status_code, 200)
                previous_code = last_code()
                self.assertEqual(self.sign_in().status_code, 200)
                rows = list(EmailCode.objects.values())
                count = len(mail.outbox)
                for url in ('/api/auth/mfa/email/send', '/api/auth/mfa/email/verify'):
                    response = self.post(url, {'code': previous_code, 'primary_method': 'password'})
                    self.assertEqual((response.status_code, response.json()['code']), (403, 'mfa_method_not_allowed'))
                self.assertEqual(list(EmailCode.objects.values()), rows)
                self.assertEqual(len(mail.outbox), count)
                # The supported alternative completes the same pending attempt.
                done = self.post('/api/auth/mfa/verify', {'code': self.codes[int(required)]})
                self.assertEqual((done.status_code, done.json()['mfa_method']), (200, 'recovery'))
                self.assertNotIn('mfa_pending', self.client.session)
                self.assertEqual(self.post('/api/auth/logout').status_code, 204)

    def test_primary_transitions_replace_actor_method_and_timestamp_and_ignore_client_metadata(self):
        other, _secret, _codes = make_enrolled('other-factor')
        other.email = 'other@example.test'
        other.save(update_fields=['email'])
        MfaDevice.objects.filter(user=other).update(email_codes_address=other.email)
        base = int(time.time()) - 10
        transitions = [('password', self.user), ('email', self.user), ('password', self.user),
                       ('email', other), ('password', self.user)]
        for index, (method, actor) in enumerate(transitions):
            stamp = base + index
            with mock.patch('accounts.mfa_session.time.time', return_value=stamp):
                if method == 'password':
                    response = self.post('/api/auth/login', {'username': actor.username, 'password': 'pw123456',
                        'primary_method': 'email', 'mfa_pending': {'uid': other.pk, 'ts': 0}})
                else:
                    self.assertEqual(self.start(actor.email).status_code, 200)
                    response = self.post('/api/auth/email/verify', {'email': actor.email, 'code': last_code(),
                        'primary_method': 'password', 'mfa_pending': {'uid': self.user.pk, 'ts': 0}})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.client.session['mfa_pending'], {'uid': actor.pk, 'ts': stamp, 'primary_method': method})
            self.assertNotIn('_auth_user_id', self.client.session)
            self.assertIsNot(self.client.session.get('mfa_verified'), True)
        # Fresh password provenance restores the existing emailed-MFA flow.
        self.assertEqual(self.post('/api/auth/mfa/email/send').status_code, 200)
        done = self.post('/api/auth/mfa/email/verify', {'code': last_code()})
        self.assertEqual((done.status_code, done.json()['id'], done.json()['mfa_method']), (200, self.user.pk, 'email'))
        self.assertNotIn('mfa_pending', self.client.session)

    def test_email_primary_can_complete_with_totp(self):
        self.assertEqual(self.sign_in().status_code, 200)
        done = self.post('/api/auth/mfa/verify', {'code': self.code_now(self.secret)})
        self.assertEqual((done.status_code, done.json()['mfa_method']), (200, 'totp'))
        self.assertNotIn('mfa_pending', self.client.session)
