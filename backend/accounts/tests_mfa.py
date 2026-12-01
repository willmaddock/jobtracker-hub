"""MFA service tests: encrypted storage, replay, recovery codes, lockout, reset."""
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings

from . import mfa, totp
from .models import MfaDevice, MfaRecoveryCode, User

NOW = 1234567890


def enrolled_user(name="mfa-user"):
    user = User.objects.create_user(username=name, password="correct horse battery staple")
    secret, _uri = mfa.begin_enrollment(user)
    codes = mfa.confirm_enrollment(user, totp.totp_at(secret, NOW), now=NOW)
    return user, secret, codes


class EnrollmentTests(TestCase):
    def test_secret_is_encrypted_at_rest(self):
        user = User.objects.create_user(username="a", password="x")
        secret, uri = mfa.begin_enrollment(user)
        stored = MfaDevice.objects.get(user=user).secret_encrypted
        self.assertNotEqual(stored, secret)
        self.assertNotIn(secret, stored)
        self.assertIn(f"secret={secret}", uri)
        self.assertIn("issuer=JobTracker%20Hub", uri)

    def test_unconfirmed_device_is_not_enrolled_and_cannot_verify(self):
        user = User.objects.create_user(username="a", password="x")
        secret, _ = mfa.begin_enrollment(user)
        self.assertFalse(mfa.is_enrolled(user))
        with self.assertRaises(mfa.NotEnrolled):
            mfa.verify_code(user, totp.totp_at(secret, NOW), now=NOW)

    def test_wrong_confirmation_code_does_not_enrol(self):
        user = User.objects.create_user(username="a", password="x")
        secret, _ = mfa.begin_enrollment(user)
        with self.assertRaises(mfa.InvalidCode):
            mfa.confirm_enrollment(user, "000000" if totp.totp_at(secret, NOW) != "000000" else "111111", now=NOW)
        self.assertFalse(mfa.is_enrolled(user))
        self.assertEqual(MfaRecoveryCode.objects.count(), 0)

    def test_confirmation_returns_ten_hashed_recovery_codes(self):
        user, _secret, codes = enrolled_user()
        self.assertTrue(mfa.is_enrolled(user))
        self.assertEqual(len(codes), 10)
        self.assertEqual(mfa.remaining_recovery_codes(user), 10)
        stored = " ".join(MfaRecoveryCode.objects.values_list("code_hash", flat=True))
        for code in codes:
            self.assertNotIn(code.replace("-", ""), stored)

    def test_restart_before_confirmation_replaces_secret_but_confirmed_is_protected(self):
        user = User.objects.create_user(username="a", password="x")
        first, _ = mfa.begin_enrollment(user)
        second, _ = mfa.begin_enrollment(user)
        self.assertNotEqual(first, second)
        mfa.confirm_enrollment(user, totp.totp_at(second, NOW), now=NOW)
        with self.assertRaises(mfa.AlreadyEnrolled):
            mfa.begin_enrollment(user)
        with self.assertRaises(mfa.AlreadyEnrolled):
            mfa.confirm_enrollment(user, totp.totp_at(second, NOW + 30), now=NOW + 30)


class VerificationTests(TestCase):
    def test_totp_accepted_once_then_replay_refused(self):
        user, secret, _ = enrolled_user()
        later = NOW + 60
        code = totp.totp_at(secret, later)
        self.assertEqual(mfa.verify_code(user, code, now=later), "totp")
        with self.assertRaises(mfa.InvalidCode):
            mfa.verify_code(user, code, now=later)

    def test_enrolment_code_cannot_be_replayed_to_log_in(self):
        user, secret, _ = enrolled_user()
        with self.assertRaises(mfa.InvalidCode):
            mfa.verify_code(user, totp.totp_at(secret, NOW), now=NOW)

    def test_recovery_code_is_single_use(self):
        user, _secret, codes = enrolled_user()
        self.assertEqual(mfa.verify_code(user, codes[0], now=NOW), "recovery")
        self.assertEqual(mfa.remaining_recovery_codes(user), 9)
        with self.assertRaises(mfa.InvalidCode):
            mfa.verify_code(user, codes[0], now=NOW)
        self.assertEqual(mfa.verify_code(user, codes[1].lower(), now=NOW), "recovery")

    def test_other_users_codes_do_not_work(self):
        user, _s, _c = enrolled_user("one")
        other, other_secret, other_codes = enrolled_user("two")
        with self.assertRaises(mfa.InvalidCode):
            mfa.verify_code(user, other_codes[0], now=NOW)
        with self.assertRaises(mfa.InvalidCode):
            mfa.verify_code(user, totp.totp_at(other_secret, NOW + 60), now=NOW + 60)

    def test_unenrolled_user(self):
        user = User.objects.create_user(username="plain", password="x")
        with self.assertRaises(mfa.NotEnrolled):
            mfa.verify_code(user, "123456", now=NOW)

    @override_settings(MFA_LOCKOUT_THRESHOLD=3)
    def test_failures_are_persisted_and_lock_the_account(self):
        user, secret, _ = enrolled_user()
        for expected in (1, 2):
            with self.assertRaises(mfa.InvalidCode):
                mfa.verify_code(user, "000000", now=NOW + 60)
            self.assertEqual(MfaDevice.objects.get(user=user).failed_attempts, expected)  # survived the raise
        with self.assertRaises(mfa.InvalidCode):
            mfa.verify_code(user, "000000", now=NOW + 60)
        device = MfaDevice.objects.get(user=user)
        self.assertEqual(device.failed_attempts, 3)
        self.assertIsNotNone(device.locked_at)
        with self.assertRaises(mfa.Locked):  # even a correct code is refused
            mfa.verify_code(user, totp.totp_at(secret, NOW + 90), now=NOW + 90)

    @override_settings(MFA_LOCKOUT_THRESHOLD=3)
    def test_success_resets_the_failure_counter(self):
        user, secret, _ = enrolled_user()
        for _ in range(2):
            with self.assertRaises(mfa.InvalidCode):
                mfa.verify_code(user, "000000", now=NOW + 60)
        mfa.verify_code(user, totp.totp_at(secret, NOW + 60), now=NOW + 60)
        self.assertEqual(MfaDevice.objects.get(user=user).failed_attempts, 0)

    def test_reset_clears_everything_and_allows_reenrolment(self):
        user, _s, _c = enrolled_user()
        mfa.reset(user)
        self.assertFalse(mfa.is_enrolled(user))
        self.assertEqual(MfaDevice.objects.count(), 0)
        self.assertEqual(MfaRecoveryCode.objects.count(), 0)
        mfa.begin_enrollment(user)


class SchemaTests(TestCase):
    def test_models_and_migrations_are_in_sync(self):
        # Exits non-zero (SystemExit) if a model change lacks a migration.
        call_command("makemigrations", "accounts", "--check", "--dry-run", verbosity=0)


class EnrollmentDisclosureTests(TestCase):
    def test_binding_is_captured_with_issuance_and_changes_on_same_seed_restart(self):
        from unittest import mock
        user = User.objects.create_user(username="binding", password="synthetic-only")
        first = mfa.begin_enrollment_disclosure(user, "synthetic-session-a")
        self.assertEqual(len(first), 3)
        secret, uri, binding = first
        self.assertIn(secret, uri)
        self.assertRegex(binding, r"^ed1\.[0-9a-f]{64}$")
        self.assertTrue(binding == mfa.current_enrollment_disclosure(user, "synthetic-session-a"))
        self.assertTrue(binding != mfa.current_enrollment_disclosure(user, "synthetic-session-b"))
        with mock.patch("accounts.totp.generate_secret", return_value=secret):
            second = mfa.begin_enrollment_disclosure(user, "synthetic-session-a")
        self.assertTrue(secret == second[0])
        self.assertTrue(binding != second[2], "Each encryption must produce a distinct disclosure binding.")
        with override_settings(SECRET_KEY="different-isolated-key"):
            self.assertTrue(second[2] != mfa.current_enrollment_disclosure(user, "synthetic-session-a"))
        mfa.confirm_enrollment(user, totp.totp_at(second[0], NOW), now=NOW)
        self.assertIsNone(mfa.current_enrollment_disclosure(user, "synthetic-session-a"))

    def test_missing_session_never_starts_enrollment(self):
        user = User.objects.create_user(username="missing-binding", password="x")
        with self.assertRaises(ValueError):
            mfa.begin_enrollment_disclosure(user, None)
        self.assertFalse(MfaDevice.objects.filter(user=user).exists())

    def test_rollback_cannot_leave_an_issued_attempt_current(self):
        from django.db import transaction
        user = User.objects.create_user(username="rollback-binding", password="x")
        with self.assertRaises(RuntimeError), transaction.atomic():
            mfa.begin_enrollment_disclosure(user, "synthetic-session")
            raise RuntimeError("synthetic rollback")
        self.assertIsNone(mfa.current_enrollment_disclosure(user, "synthetic-session"))


    def test_capture_survives_a_restart_after_service_return_and_uses_canonical_domain(self):
        import json
        from django.utils.crypto import salted_hmac
        user = User.objects.create_user(username="exact-binding", password="x")
        secret, uri, binding = mfa.begin_enrollment_disclosure(user, "synthetic-session")
        row = MfaDevice.objects.get(user=user)
        canonical = json.dumps([1, user.pk, row.pk, "synthetic-session", row.secret_encrypted], separators=(",", ":"))
        expected = "ed1." + salted_hmac("jobtracker.enrollment-disclosure.v1", canonical, algorithm="sha256").hexdigest()
        self.assertTrue(binding == expected)
        mfa.begin_enrollment(user)
        self.assertTrue(binding != mfa.current_enrollment_disclosure(user, "synthetic-session"))
        self.assertIn(secret, uri)
        self.assertTrue(binding != "ed1." + salted_hmac("other-purpose", canonical, algorithm="sha256").hexdigest())

    def test_reset_corruption_and_missing_session_fail_closed_without_writes(self):
        user = User.objects.create_user(username="invalid-binding", password="x")
        mfa.begin_enrollment_disclosure(user, "synthetic-session")
        self.assertIsNone(mfa.current_enrollment_disclosure(user, None))
        MfaDevice.objects.filter(user=user).update(secret_encrypted="corrupt")
        self.assertIsNone(mfa.current_enrollment_disclosure(user, "synthetic-session"))
        mfa.reset(user)
        self.assertIsNone(mfa.current_enrollment_disclosure(user, "synthetic-session"))


class EnrollmentConcurrencyTests(TransactionTestCase):
    def run_pair(self, action, *, existing=False):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from django.db import close_old_connections
        self.user = User.objects.create_user(username="concurrent-enrollment", password="x")
        if existing:
            mfa.begin_enrollment(self.user)
        barrier = threading.Barrier(2)
        def worker(index):
            close_old_connections()
            try:
                barrier.wait(timeout=8)
                return action(User.objects.get(pk=self.user.pk), index)
            finally:
                close_old_connections()
        from contextlib import nullcontext
        from django.db import connection
        from unittest import mock
        creation_barrier = threading.Barrier(2)
        original_save = MfaDevice.save
        def collide_on_insert(device, *args, **kwargs):
            if device._state.adding and device.user_id == self.user.pk:
                # Both PostgreSQL transactions have observed the missing row and
                # reached INSERT before either can commit. Exercise uniqueness recovery.
                creation_barrier.wait(timeout=8)
            return original_save(device, *args, **kwargs)
        collision = mock.patch.object(MfaDevice, 'save', collide_on_insert) if connection.vendor == 'postgresql' and not existing else nullcontext()
        with collision, ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(worker, (0, 1)))

    def test_simultaneous_first_starts_are_distinct_and_current_or_fail_closed(self):
        from django.db import OperationalError, connection
        def begin(user, index):
            try:
                return ('issued', mfa.begin_enrollment_disclosure(user, 'synthetic-session-'+str(index))[2])
            except OperationalError:
                if connection.vendor != 'sqlite':
                    raise
                return ('contention', None)
        results = self.run_pair(begin)
        self.assertTrue(any(kind == 'issued' for kind, _ in results))
        if connection.vendor == 'postgresql':
            self.assertTrue(all(kind == 'issued' for kind, _ in results))
            self.assertTrue(results[0][1] != results[1][1])
        self.assertEqual(MfaDevice.objects.filter(user=self.user).count(), 1)
        self.assertTrue(any(kind == 'issued' and binding == mfa.current_enrollment_disclosure(self.user, 'synthetic-session-'+str(i))
                            for i, (kind, binding) in enumerate(results)))

    def test_postgresql_concurrent_restarts_capture_their_own_locked_ciphertext(self):
        from django.db import connection
        if connection.vendor != 'postgresql':
            self.skipTest('Requires isolated PostgreSQL row-lock verification.')
        def begin(user, index):
            return mfa.begin_enrollment_disclosure(user, 'synthetic-session-'+str(index))[2]
        results = self.run_pair(begin, existing=True)
        self.assertTrue(results[0] != results[1])
        self.assertEqual(sum(binding == mfa.current_enrollment_disclosure(self.user, 'synthetic-session-'+str(i))
                             for i, binding in enumerate(results)), 1)

    def test_postgresql_restart_and_confirmation_have_one_serial_order(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from unittest import mock
        from django.db import close_old_connections, connection
        if connection.vendor != 'postgresql':
            self.skipTest('Requires isolated PostgreSQL row-lock verification.')
        user = User.objects.create_user(username="confirm-race", password="x")
        original, _ = mfa.begin_enrollment(user)
        barrier = threading.Barrier(2)
        def worker(confirm):
            close_old_connections()
            try:
                actor = User.objects.get(pk=user.pk)
                barrier.wait(timeout=8)
                if confirm:
                    try:
                        mfa.confirm_enrollment(actor, 'synthetic')
                        return 'confirmed'
                    except mfa.InvalidCode:
                        return 'invalid'
                try:
                    mfa.begin_enrollment(actor)
                    return 'restarted'
                except mfa.AlreadyEnrolled:
                    return 'already-enrolled'
            finally:
                close_old_connections()
        # Isolate ordering from coincidental equality of two six-digit TOTP values.
        with mock.patch('accounts.totp.verify_totp', side_effect=lambda secret, code, **kw: 1 if secret == original else None):
            with ThreadPoolExecutor(max_workers=2) as pool:
                result = list(pool.map(worker, (True, False)))
        self.assertIn(result, [['confirmed', 'already-enrolled'], ['invalid', 'restarted']])
        self.assertEqual(mfa.is_enrolled(user), result[0] == 'confirmed')
