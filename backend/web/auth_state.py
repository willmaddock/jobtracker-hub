"""Read-only presentation for future ordinary-Django authentication templates.

``project_auth_state(request)`` returns an immutable ``AuthPresentation`` with:

* ``state``: anonymous, pending_mfa, enrollment_required, verification_required,
  verified, or invalid (including expired, inconsistent and unsupported state).
* ``factors``: an ordered tuple drawn from totp, recovery, passkey and email,
  only for a pending/verification step with a confirmed, unlocked MFA device.

These are display hints, never an access decision or a promise that a submission
will succeed. Existing middleware/APIs recheck ownership, eligibility, expiration,
lockout, replay, CSRF and throttling. No user, secrets, addresses, code counts,
challenge data, session identifiers or gateway credentials are returned.

Call after the existing authentication authority resolves request.user. Unresolved
Django lazy users return invalid: evaluating them could rotate or flush a session.
Only established Django request attributes are read; authentication properties on
other wrappers (for example DRF Request.user) are not evaluated.
Gateway mode (or a request carrying gateway lineage) is deliberately unsupported:
it returns invalid without inspecting/issuing context or resolving a gateway actor.
This module is not installed as a view, middleware, context processor or guard.

Verified presentation requires an established active session identity and a literal
existing verification marker.
Authenticated-but-unverified enrolled users need verification even with optional
MFA. Required-MFA users without enrollment need enrollment. Optional-MFA users
without either enrollment or verification receive invalid rather than an invented
enrollment requirement. A pending record takes precedence over authenticated state;
expired or inconsistent records never fall back to an authenticated actor.

Email is shown only for a valid pending password-primary attempt, per SEC-AUTH-01.
Legacy/unknown methods may still present independent factors, but email stays hidden.
No pending record means no proven primary method, including after a reload.
"""
from dataclasses import dataclass
from typing import Literal

from django.conf import settings
from django.contrib.auth import SESSION_KEY, get_user_model
from django.utils.functional import LazyObject, empty

from accounts import email_codes, mfa, mfa_session, passkeys
from accounts.models import MfaDevice

State = Literal["anonymous", "pending_mfa", "enrollment_required", "verification_required", "verified", "invalid"]
Factor = Literal["totp", "recovery", "passkey", "email"]


@dataclass(frozen=True, slots=True)
class AuthPresentation:
    state: State
    factors: tuple[Factor, ...] = ()


def _factor_presentation(user, state: State, *, email_allowed=False) -> AuthPresentation:
    device = MfaDevice.objects.filter(user=user, confirmed_at__isnull=False).only("locked_at").first()
    if device is None:  # Enrollment disappeared/inconsistent since the predicate read.
        return AuthPresentation("invalid")
    if device.locked_at is not None:
        return AuthPresentation(state)
    factors: list[Factor] = ["totp"]
    if mfa.remaining_recovery_codes(user):
        factors.append("recovery")
    if passkeys.has_passkeys(user):
        factors.append("passkey")
    if email_allowed and email_codes.has_email_codes(user):
        factors.append("email")
    return AuthPresentation(state, tuple(factors))


def project_auth_state(request) -> AuthPresentation:
    """Observe current server state without starting, renewing or completing auth.

    Reuse SEC-AUTH-01's pure pending-record predicate. Do not call pending_user or
    email_mfa_user here: their expiration handling can mutate the server session.
    """
    if settings.JTH_GATEWAY or getattr(request, "gateway_lineage", None) is not None:
        return AuthPresentation("invalid")
    attributes = getattr(request, "__dict__", {})
    session, user = attributes.get("session"), attributes.get("user")
    if session is None or user is None:
        return AuthPresentation("invalid")
    while isinstance(user, LazyObject):
        if user._wrapped is empty:
            return AuthPresentation("invalid")
        user = user._wrapped
    if user is None:
        return AuthPresentation("invalid")

    verified = mfa_session.is_verified(request)
    actor = None
    if user.is_authenticated:
        if type(user.pk) is not int or session.get(SESSION_KEY) != str(user.pk):
            return AuthPresentation("invalid")
        actor = get_user_model().objects.filter(pk=user.pk, is_active=True).only("pk").first()
        if actor is None:
            return AuthPresentation("invalid")
    elif session.get(SESSION_KEY) is not None or verified:
        return AuthPresentation("invalid")

    if mfa_session.PENDING_KEY in session:
        pending = session[mfa_session.PENDING_KEY]
        if not mfa_session._valid_pending_attempt(pending) or verified:
            return AuthPresentation("invalid")
        if actor is not None and actor.pk != pending["uid"]:
            return AuthPresentation("invalid")
        actor = get_user_model().objects.filter(pk=pending["uid"], is_active=True).only("pk").first()
        if actor is None or not mfa.is_enrolled(actor):
            return AuthPresentation("invalid")
        return _factor_presentation(actor, "pending_mfa",
            email_allowed=pending.get("primary_method") == mfa_session.PRIMARY_PASSWORD)

    if actor is None:
        return AuthPresentation("anonymous")
    if verified:
        return AuthPresentation("verified")
    if not mfa.is_enrolled(actor):
        return AuthPresentation("enrollment_required" if settings.MFA_REQUIRED else "invalid")
    return _factor_presentation(actor, "verification_required")
