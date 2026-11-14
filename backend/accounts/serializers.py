"""
accounts serializers.

Phase 8 (docs/DJANGO_MIGRATION_PLAN.md). login/logout/me are new
surface -- the Phase 0 endpoint inventory has no auth section at all,
since the old app was a single-user desktop tool with no login
screen. Workspace CRUD IS in that inventory, but most of its original
routes (inspect/link/import/import-folder/import-folder-local/export/
switch/rebuild) existed to bootstrap a workspace from a literal local
folder or to track one global "active" workspace -- concepts that
don't exist once a workspace is just an owned DB row and every query
is already ownership-scoped (see accounts/views.py's docstring for
the full breakdown of what's ported vs. deferred to Phase 10).
"""
from __future__ import annotations

from django.conf import settings
from rest_framework import serializers

from . import mfa_session
from .models import User, Workspace


class WorkspaceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Workspace
        fields = ["id", "name", "created_at", "calendar_timezone"]
        read_only_fields = fields


class WorkspaceWriteSerializer(serializers.ModelSerializer):
    """Used for both create and rename -- name is the only field a
    caller can ever set. owner is assigned server-side from
    request.user (see WorkspaceViewSet.perform_create), never accepted
    from the client.
    """
    class Meta:
        model = Workspace
        fields = ["name"]

    def validate_name(self, value: str) -> str:
        value = value.strip()
        if not value:
            raise serializers.ValidationError("This field may not be blank.")
        return value


class AuthIdentitySerializer(serializers.ModelSerializer):
    """Identity needed to finish authentication, without resolving workspace records."""

    class Meta:
        model = User
        fields = ["id", "username", "email"]
        read_only_fields = fields


class UserSerializer(serializers.ModelSerializer):
    workspaces = WorkspaceSerializer(many=True, read_only=True)

    class Meta:
        model = User
        fields = ["id", "username", "email", "workspaces"]
        read_only_fields = fields


def authentication_user_data(request, user, *, enrollment_required=False):
    """Choose response fields from existing server policy; never change authentication.

    Presence of any pending marker restricts this response, even if its contents
    are invalid or contradict a verified marker. Do not resolve/clean up pending
    state here. Optional-MFA sessions without an attempt retain their full payload.
    """
    restricted = (enrollment_required or mfa_session.PENDING_KEY in request.session
                  or (settings.MFA_REQUIRED and not mfa_session.is_verified(request)))
    serializer = AuthIdentitySerializer if restricted else UserSerializer
    return serializer(user).data


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(trim_whitespace=False, style={"input_type": "password"})


class MfaCodeSerializer(serializers.Serializer):
    """An authenticator code or recovery code; length-bounded, never echoed back."""
    code = serializers.CharField(max_length=32, trim_whitespace=True, style={"input_type": "password"})


class PasskeyCredentialSerializer(serializers.Serializer):
    """The browser's WebAuthn response as JSON; structure is checked by the WebAuthn library."""
    credential = serializers.DictField()


class PasskeyRegisterSerializer(PasskeyCredentialSerializer):
    name = serializers.CharField(max_length=80, required=False, allow_blank=True, trim_whitespace=True)

