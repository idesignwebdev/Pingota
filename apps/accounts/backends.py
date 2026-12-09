"""Authentication backend supporting case-insensitive username or email login."""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db.models import Q


class CaseInsensitiveEmailOrUsernameBackend(ModelBackend):
    """Authenticate with either username or email, case-insensitively."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get("email") or kwargs.get(get_user_model().USERNAME_FIELD)
        if username is None or password is None:
            return None

        user_model = get_user_model()
        # Find user by case-insensitive username or email
        user = (
            user_model._default_manager.filter(
                Q(username__iexact=username) | Q(email__iexact=username)
            )
            .order_by("pk")
            .first()
        )

        if user is None:
            # Run the password hasher once to reduce timing side-channels (#20760)
            user_model().set_password(password)
            return None

        if user.check_password(password) and self.user_can_authenticate(user):
            # Platform staff are provisioned from the command line or by the
            # platform owner, never through the public signup form. They have
            # no confirmation mail to open, so gating them would lock the
            # platform out of its own admin. The gate only covers self-service
            # ISP operators.
            if user.is_staff or user.is_superuser:
                return user

            # An ISP operator whose address was never confirmed cannot start a
            # session. The login view uses this flag to explain that the
            # password was right and offer the confirmation link; it must not
            # count as a failed password attempt.
            from apps.accounts.verification import is_verified

            if not is_verified(user):
                if request is not None:
                    request.email_unconfirmed = True
                return None
            return user
        return None
