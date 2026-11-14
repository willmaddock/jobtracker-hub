"""Session bookkeeping for the two-step login. See docs/MFA_DESIGN.md.

Two markers live in the server-side session (never in a cookie the client can edit):
``mfa_pending``  primary credentials accepted, second factor still required;
                 actor, original timestamp and primary method stay together.
``mfa_verified`` this login session has proved possession of the second factor.
"""
from __future__ import annotations

import time

from django.contrib.auth import get_user_model

PENDING_KEY = "mfa_pending"
VERIFIED_KEY = "mfa_verified"
PENDING_TTL_SECONDS = 300
PRIMARY_PASSWORD = "password"
PRIMARY_EMAIL = "email"


def start_pending(request, user, *, primary_method: str) -> None:
    if primary_method not in (PRIMARY_PASSWORD, PRIMARY_EMAIL):
        raise ValueError("Unknown primary authentication method.")
    request.session.pop(VERIFIED_KEY, None)
    request.session[PENDING_KEY] = {"uid": user.pk, "ts": int(time.time()), "primary_method": primary_method}


def pending_user(request):
    data = request.session.get(PENDING_KEY)
    if not isinstance(data, dict):
        return None
    try:
        if time.time() - int(data["ts"]) > PENDING_TTL_SECONDS:
            request.session.pop(PENDING_KEY, None)
            return None
        return get_user_model().objects.filter(pk=data["uid"], is_active=True).first()
    except (KeyError, TypeError, ValueError):
        request.session.pop(PENDING_KEY, None)
        return None


def clear_pending(request) -> None:
    request.session.pop(PENDING_KEY, None)


def mark_verified(request) -> None:
    request.session[VERIFIED_KEY] = True


def is_verified(request) -> bool:
    return request.session.get(VERIFIED_KEY) is True


def prepare_primary(request, user):
    """Gateway-only hook, after credentials were verified by the native flow."""
    state = getattr(request, 'gateway_lineage', None)
    if state is not None:
        state.prepare_primary(request, user)


def second_step_user(request):
    state = getattr(request, 'gateway_lineage', None)
    if state is not None:
        return state.factor_user(request)
    user = pending_user(request)
    return user if user is not None else request.user if request.user.is_authenticated else None


class EmailMfaEligibilityError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _valid_pending_attempt(pending):
    if not isinstance(pending, dict):
        return False
    uid, stamp = pending.get("uid"), pending.get("ts")
    if type(uid) is not int or uid <= 0 or type(stamp) not in (int, float):
        return False
    try:
        # Reject future/non-finite timestamps as well as expired attempts.
        return 0 <= time.time() - stamp <= PENDING_TTL_SECONDS
    except OverflowError:
        return False


def email_mfa_user(request):
    """Require this pending actor's server-recorded password primary.

    Keep gateway actor/phase/lineage validation in its existing resolver. Ordinary
    sessions must not turn an expired attempt into authenticated-user fallback.
    Legacy attempts may still use other factors, but never infer a password here.
    """
    has_pending = PENDING_KEY in request.session
    pending = request.session.get(PENDING_KEY)
    if (getattr(request, "gateway_lineage", None) is None and has_pending
            and not _valid_pending_attempt(pending)):
        request.session.pop(PENDING_KEY, None)
        raise EmailMfaEligibilityError("mfa_session_expired")
    user = second_step_user(request)
    if user is None:
        raise EmailMfaEligibilityError("mfa_session_expired")
    if not has_pending:
        raise EmailMfaEligibilityError("mfa_method_not_allowed")
    if not _valid_pending_attempt(pending) or pending["uid"] != user.pk:
        raise EmailMfaEligibilityError("mfa_session_expired")
    if pending.get("primary_method") != PRIMARY_PASSWORD:
        raise EmailMfaEligibilityError("mfa_method_not_allowed")
    return user


def check_completion(request, user):
    state = getattr(request, 'gateway_lineage', None)
    if state is not None:
        state.check_completion(request, user)


def assert_current_actor(request):
    state = getattr(request, 'gateway_lineage', None)
    if state is not None:
        state.assert_actor(request)
