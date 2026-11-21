"""Identity API.

The endpoint set is deliberately small. Every one of them is either part of
proving who someone is, or part of letting them see and control that.
"""

from __future__ import annotations

import logging
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSet

from apps.core.context import get_context
from apps.core.exceptions import (
    Conflict,
    NotFound,
    PermissionDenied,
    RateLimited,
    SessionEnded,
    ValidationFailed,
)

from . import browser_session, services
from .authentication import require_live_session
from .email_verification import EmailDelivery
from .models import (
    AgentProfile,
    ChallengePurpose,
    Device,
    LandlordProfile,
    Profile,
    Role,
    Session,
    TenantProfile,
)
from .otp_policy import CODE_TTL_SECONDS, MAX_VERIFY_ATTEMPTS, resend_delay
from .permissions import IsPhoneVerified, IsRegistrationComplete
from .serializers import (
    AgentProfileSerializer,
    ChallengeIssuedSerializer,
    ChangePasswordSerializer,
    ChooseWorkspaceSerializer,
    CompletePasswordResetSerializer,
    CompleteRegistrationSerializer,
    ConfirmPhoneVerificationSerializer,
    CreatePasswordSerializer,
    DeviceContextSerializer,
    DeviceSerializer,
    GoogleCredentialSerializer,
    GoogleSignInSerializer,
    LandlordProfileSerializer,
    MeSerializer,
    PasswordSignInSerializer,
    ProfileSerializer,
    SessionSerializer,
    SetGooglePasswordSerializer,
    StartChallengeSerializer,
    StartPasswordCreationSerializer,
    StartPasswordResetSerializer,
    StartPhoneVerificationSerializer,
    StartProviderVerificationSerializer,
    TenantProfileSerializer,
    VerifyChallengeSerializer,
    VerifyPasswordResetSerializer,
)
from .throttling import (
    GoogleAuthThrottle,
    OtpSendIPThrottle,
    OtpVerifyThrottle,
    PasswordIdentifierThrottle,
    PasswordResetIdentifierThrottle,
    PhoneNumberThrottle,
)


class StartChallengeView(APIView):
    """POST /auth/challenge — send a one-time code.

    Public by necessity. Protected by a per-number throttle, a per-IP throttle
    and an escalating resend cooldown, and it returns the same shape whether or
    not the number is known.
    """

    permission_classes = [AllowAny]
    throttle_classes = [PhoneNumberThrottle]

    def post(self, request):
        payload = StartChallengeSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data

        ctx = get_context()
        challenge = services.start_challenge(
            raw_phone=data["phone"],
            purpose=data["purpose"],
            ip_address=ctx.ip_address,
            device_fingerprint=data.get("device_fingerprint", ""),
        )

        from apps.core.phone import format_national

        body = ChallengeIssuedSerializer(
            {
                "challenge_id": challenge.id,
                "phone_display": format_national(challenge.phone),
                "expires_in": CODE_TTL_SECONDS,
                "resend_in": resend_delay(challenge.send_count),
                "attempts_allowed": MAX_VERIFY_ATTEMPTS,
            }
        ).data
        return Response(body, status=status.HTTP_201_CREATED)


class VerifyChallengeView(APIView):
    """POST /auth/verify — confirm the code and open a session."""

    permission_classes = [AllowAny]
    throttle_classes = [OtpVerifyThrottle]

    def post(self, request):
        payload = VerifyChallengeSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        ctx = get_context()

        challenge = services.verify_challenge(
            challenge_id=data["challenge_id"], code=data["code"], ip_address=ctx.ip_address,
            purposes=services.PHONE_ENTRY_PURPOSES,
        )

        result = services.complete_sign_in(
            challenge=challenge,
            device_fingerprint=data.get("device_fingerprint", ""),
            platform=data["platform"],
            device_label=data.get("device_label", ""),
            app_version=data.get("app_version", ""),
            os_version=data.get("os_version", ""),
            ip_address=ctx.ip_address,
            user_agent=ctx.user_agent,
        )

        # A number with no account behind it. No session, because there is
        # nobody to open one for yet — the ticket is spent at /me/registration/,
        # which is where the account gets made.
        if result.get("registration_required"):
            return Response(result, status=status.HTTP_200_OK)

        if result.get("mfa_required"):
            return _mfa_response(result)

        return _token_response(
            request,
            {
                "access_token": result["access_token"],
                "refresh_token": result["refresh_token"],
                "expires_in": result["expires_in"],
                "is_new_account": result["created"],
                "user": MeSerializer(result["user"]).data,
            },
        )


#: Where a browser's refresh token lives: see `browser_session`.
REFRESH_COOKIE_PATH = browser_session.REFRESH_COOKIE_PATH


def _mfa_response(payload):
    from apps.operations.mfa_views import no_store

    return no_store(Response(payload))


def _is_browser(request) -> bool:
    return browser_session.is_browser(request)


def _token_response(request, payload: dict, *, status_code: int = status.HTTP_200_OK) -> Response:
    """Return a token payload, routing the refresh token by client type."""
    if not _is_browser(request):
        return Response(payload, status=status_code)

    refresh_token = payload.pop("refresh_token", None)
    response = Response(payload, status=status_code)
    if refresh_token:
        browser_session.set_refresh_cookie(response, refresh_token)
    return response


class RefreshView(APIView):
    """POST /auth/refresh — rotate the session.

    A browser may send nothing at all: its refresh token is in the httpOnly
    cookie set at sign-in, which is the point - script on the page cannot read
    it, so an XSS bug cannot walk off with a 30-day credential.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        token = request.data.get("refresh_token")
        if not token and _is_browser(request):
            if not browser_session.cookie_request_allowed(request):
                raise PermissionDenied("This site cannot refresh your session.")
            token = request.COOKIES.get(browser_session.refresh_cookie_name())
        if not token:
            raise SessionEnded()
        payload = DeviceContextSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        ctx = get_context()

        include_account = (
            _is_browser(request)
            and request.query_params.get("view") == "session"
            and not request.data.get("refresh_token")
        )
        result = services.rotate_session(
            refresh_token=token,
            ip_address=ctx.ip_address,
            user_agent=ctx.user_agent,
            device_fingerprint=data.get("device_fingerprint", ""),
            platform=data["platform"],
            device_label=data.get("device_label", ""),
            app_version=data.get("app_version", ""),
            os_version=data.get("os_version", ""),
            account_projection=(lambda user: MeSerializer(user).data) if include_account else None,
        )
        payload = {
            "access_token": result["access_token"],
            "refresh_token": result["refresh_token"],
            "expires_in": result["expires_in"],
        }
        if include_account:
            payload["user"] = result["user"]
        response = _token_response(request, payload)
        response["Cache-Control"] = "private, no-store"
        return response


class SignOutView(APIView):
    """POST /auth/sign-out — end this session, or every session (`everywhere`).

    A signed-in caller is identified by its access token. A browser whose
    access token has already lapsed (a reload, a long idle) still holds its
    refresh cookie, and signing out must end that too, or the cookie would
    quietly sign the person back in; so the cookie alone is accepted here,
    under the same cross-site rules as a refresh. Signing out is never refused
    for want of a session: there is then nothing left to end.
    """

    permission_classes = [AllowAny]

    def perform_authentication(self, request):
        # A stale or revoked bearer must not stop a sign-out; the cookie, if
        # any, still names the session to end.
        from rest_framework.exceptions import AuthenticationFailed, NotAuthenticated

        try:
            request.user  # noqa: B018 - evaluates authentication
        except (AuthenticationFailed, NotAuthenticated):
            # Only a browser holding a usable cookie has another way to name
            # its session. Anyone else (mobile) keeps the 401, refreshes and
            # retries, or the session would stay alive behind a "signed out".
            if not browser_session.refresh_cookie(request):
                raise
            from django.contrib.auth.models import AnonymousUser

            request._authenticator = None
            request.user = AnonymousUser()
            request.auth = None

    def post(self, request):
        everywhere = bool(request.data.get("everywhere"))
        count = None
        if request.user and request.user.is_authenticated:
            session = require_live_session(request)
            if everywhere:
                count = services.sign_out_everywhere(user=request.user)
            else:
                services.sign_out(session=session)
        else:
            token = browser_session.refresh_cookie(request)
            if token:
                count = services.sign_out_with_refresh_token(token, everywhere=everywhere)
        response = (
            Response({"signed_out": count or 0})
            if everywhere
            else Response(status=status.HTTP_204_NO_CONTENT)
        )
        if browser_session.cookie_request_allowed(request):
            browser_session.clear_refresh_cookie(response)
        return response


class PasswordSignInView(APIView):
    """POST /auth/sign-in — email or phone and password, limited by identifier/IP."""

    permission_classes = [AllowAny]
    throttle_classes = [PasswordIdentifierThrottle, OtpVerifyThrottle]

    def post(self, request):
        payload = PasswordSignInSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        ctx = get_context()

        result = services.sign_in_with_password(
            identifier=data["identifier"],
            password=data["password"],
            device_fingerprint=data.get("device_fingerprint", ""),
            platform=data["platform"],
            device_label=data.get("device_label", ""),
            app_version=data.get("app_version", ""),
            os_version=data.get("os_version", ""),
            ip_address=ctx.ip_address,
            user_agent=ctx.user_agent,
        )
        if result.get("mfa_required"):
            return _mfa_response(result)
        return _token_response(
            request,
            {
                "access_token": result["access_token"],
                "refresh_token": result["refresh_token"],
                "expires_in": result["expires_in"],
                "user": MeSerializer(result["user"]).data,
            },
        )


class GoogleSignInView(APIView):
    """POST /auth/google — verify GIS on the server, then sign in or continue registration."""

    permission_classes = [AllowAny]
    throttle_classes = [GoogleAuthThrottle]

    def post(self, request):
        payload = GoogleSignInSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        ctx = get_context()

        from .google_identity import verify_google_credential

        claims = verify_google_credential(data["credential"])
        result = services.authenticate_with_google(
            claims=claims,
            account_type=data.get("account_type", ""),
            device_fingerprint=data.get("device_fingerprint", ""),
            platform=data["platform"],
            device_label=data.get("device_label", ""),
            app_version=data.get("app_version", ""),
            os_version=data.get("os_version", ""),
            ip_address=ctx.ip_address,
            user_agent=ctx.user_agent,
        )
        if result.get("registration_required"):
            return Response(result)

        if result.get("mfa_required"):
            return _mfa_response(result)

        return _token_response(
            request,
            {
                "access_token": result["access_token"],
                "refresh_token": result["refresh_token"],
                "expires_in": result["expires_in"],
                "is_new_account": False,
                "user": MeSerializer(result["user"]).data,
            },
        )


class StartPasswordResetView(APIView):
    """Send a recovery code to a verified phone or email, if eligible."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [PasswordResetIdentifierThrottle, OtpSendIPThrottle]

    def post(self, request):
        payload = StartPasswordResetSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        ctx = get_context()

        from apps.core.phone import format_national

        identifier = data["identifier"]
        if "phone" in data:
            # Installed clients still use the original phone-only contract.
            challenge = services.start_challenge(
                raw_phone=identifier, purpose=ChallengePurpose.RECOVER_ACCOUNT,
                ip_address=ctx.ip_address, device_fingerprint=data.get("device_fingerprint", ""),
            )
        else:
            try:
                challenge = services.start_password_reset(
                    identifier=identifier, ip_address=ctx.ip_address,
                    device_fingerprint=data.get("device_fingerprint", ""),
                )
            except RateLimited:
                # Public throttles still apply to every identifier. Don't
                # expose the per-account challenge state to anonymous callers.
                challenge = None
            except (EmailDelivery, services.OtpDelivery):
                logging.getLogger(__name__).warning("Password recovery code delivery failed")
                challenge = None
        return Response(
            {
                "challenge_id": str(challenge.id if challenge else uuid4()),
                "phone_display": "" if "@" in identifier else format_national(identifier),
                "expires_in": CODE_TTL_SECONDS,
                "resend_in": resend_delay(challenge.send_count if "phone" in data else 1),
                "attempts_allowed": MAX_VERIFY_ATTEMPTS,
            },
            status=status.HTTP_201_CREATED,
            headers={"Cache-Control": "no-store"},
        )


class VerifyPasswordResetView(APIView):
    """POST /auth/password-reset/verify — trade the code for a reset token.

    Returns a token that authorises exactly one password change and no session,
    so proving a contact never becomes a way to read the account.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [OtpVerifyThrottle]

    def post(self, request):
        payload = VerifyPasswordResetSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        ctx = get_context()

        try:
            token = services.verify_password_reset(
                challenge_id=payload.validated_data["challenge_id"],
                code=payload.validated_data["code"],
                ip_address=ctx.ip_address,
            )
        except (services.ChallengeFailed, PermissionDenied) as exc:
            raise services.ChallengeFailed(
                "That code is invalid or expired. Try again or request a new code."
            ) from exc
        return Response(
            {
                "reset_token": token,
                "expires_in": services.PASSWORD_RESET_TOKEN_TTL_SECONDS,
            },
            headers={"Cache-Control": "no-store"},
        )


class CompletePasswordResetView(APIView):
    """POST /auth/password-reset/complete — set the new password and sign in."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [OtpVerifyThrottle]

    def post(self, request):
        payload = CompletePasswordResetSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        ctx = get_context()

        user = services.complete_password_reset(
            reset_token=data["reset_token"],
            new_password=data["new_password"],
        )
        # Run the normal session and MFA checks after the credential is set.
        result = services._establish_session(
            user=user,
            created=False,
            device_fingerprint=data.get("device_fingerprint", ""),
            platform=data["platform"],
            device_label=data.get("device_label", ""),
            app_version=data.get("app_version", ""),
            os_version=data.get("os_version", ""),
            ip_address=ctx.ip_address,
            user_agent=ctx.user_agent,
            audit_metadata={"method": "password_reset"},
        )
        if result.get("mfa_required"):
            return _mfa_response(result)
        return _token_response(
            request,
            {
                "access_token": result["access_token"],
                "refresh_token": result["refresh_token"],
                "expires_in": result["expires_in"],
                "user": MeSerializer(result["user"]).data,
            },
        )


class ChangePasswordView(APIView):
    """POST /me/password — change a known password."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        payload = ChangePasswordSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        services.change_password(
            user=request.user,
            current_password=payload.validated_data["current_password"],
            new_password=payload.validated_data["new_password"],
            except_session=require_live_session(request),
        )
        return Response({"changed": True})


class SetGooglePasswordView(APIView):
    """Compatibility for installed clients using linked Google confirmation."""

    permission_classes = [IsAuthenticated, IsRegistrationComplete]
    throttle_classes = [GoogleAuthThrottle]

    def post(self, request):
        from .google_identity import verify_google_credential

        payload = SetGooglePasswordSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        claims = verify_google_credential(payload.validated_data["credential"])
        services.set_google_password(
            user=request.user, subject=claims.subject,
            new_password=payload.validated_data["new_password"],
            except_session=require_live_session(request),
        )
        return Response({"changed": True}, headers={"Cache-Control": "no-store"})


class StartPasswordCreationView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [OtpSendIPThrottle]

    def post(self, request):
        payload = StartPasswordCreationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        challenge = services.start_password_creation(
            user=request.user, session=require_live_session(request),
            channel=payload.validated_data["channel"], ip_address=get_context().ip_address,
        )
        return Response(
            {
                "challenge_id": str(challenge.id),
                "expires_in": CODE_TTL_SECONDS,
                "resend_in": resend_delay(challenge.send_count),
            },
            status=status.HTTP_201_CREATED,
            headers={"Cache-Control": "no-store"},
        )


class CreatePasswordView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [OtpVerifyThrottle]

    def post(self, request):
        payload = CreatePasswordSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        services.create_password(
            user=request.user, session=require_live_session(request), **payload.validated_data,
        )
        return Response({"created": True})


class WorkspaceView(APIView):
    """POST /me/workspace — move between the tenant and provider experiences.

    This is what the welcome screen's choice maps to after sign-in, and it is
    the answer to "an existing tenant taps *I own or manage property*". It puts
    them in the provider experience — which for an unverified account means the
    verification screen, not the workspace — while their tenant side carries on
    untouched. Switching back is the same call in reverse: a navigation change,
    not a cancellation, a conversion, or a second account.
    """

    permission_classes = [IsAuthenticated, IsRegistrationComplete]

    def get(self, request):
        capabilities = services.account_capabilities(request.user)
        return Response(
            {
                "active_workspace": capabilities["active_workspace"],
                "available_workspaces": capabilities["available_workspaces"],
            }
        )

    def post(self, request):
        payload = ChooseWorkspaceSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        services.choose_workspace(user=request.user, **payload.validated_data)
        return Response(MeSerializer(request.user).data)


class CompleteRegistrationView(APIView):
    """POST /me/registration — create the account.

    Open, because this is the step that turns a proved number into an account
    and there is nothing to authenticate as until it succeeds. The registration
    ticket from /auth/verify is the credential: signed, expiring, and good for
    creating an account on exactly one number.

    A bearer token still works, for rows left unfinished before tickets existed.
    """

    permission_classes = [AllowAny]

    def post(self, request):
        payload = CompleteRegistrationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        ticket = data.pop("registration_ticket", "")
        google_ticket = data.pop("google_registration_ticket", "")
        ctx = get_context()

        signed_in = getattr(request.user, "is_authenticated", False)
        if not signed_in and not ticket and not google_ticket:
            raise PermissionDenied("Confirm your phone number or Google account first.")

        user = services.complete_registration(
            user=request.user if signed_in else None,
            ticket=ticket,
            google_ticket=google_ticket,
            data=data,
        )

        # The ticket path has no session yet, so it opens one here: the person
        # just proved their number and set a password, and asking them to sign
        # in again on the next screen would be friction with nothing behind it.
        if signed_in:
            return Response(MeSerializer(user).data, status=status.HTTP_201_CREATED)

        result = services._establish_session(
            user=user,
            created=True,
            device_fingerprint=data.get("device_fingerprint", ""),
            platform=data["platform"],
            device_label=data.get("device_label", ""),
            app_version=data.get("app_version", ""),
            os_version=data.get("os_version", ""),
            ip_address=ctx.ip_address,
            user_agent=ctx.user_agent,
            audit_metadata={
                "method": "google_registration" if google_ticket else "registration"
            },
        )
        if result.get("mfa_required"):
            return _mfa_response(result)
        return _token_response(
            request,
            {
                "access_token": result["access_token"],
                "refresh_token": result["refresh_token"],
                "expires_in": result["expires_in"],
                "user": MeSerializer(result["user"]).data,
            },
            status_code=status.HTTP_201_CREATED,
        )


class GoogleLinkView(APIView):
    """POST /me/google — link one verified Google subject to this live session."""

    permission_classes = [IsAuthenticated, IsRegistrationComplete]
    throttle_classes = [GoogleAuthThrottle]

    def post(self, request):
        require_live_session(request)
        payload = GoogleCredentialSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        from .google_identity import verify_google_credential

        claims = verify_google_credential(payload.validated_data["credential"])
        services.link_google_identity(user=request.user, claims=claims)
        return Response(MeSerializer(request.user).data)


class PhoneVerificationView(APIView):
    """POST /me/phone — send an OTP to add a phone to a federated account."""

    permission_classes = [IsAuthenticated, IsRegistrationComplete]
    throttle_classes = [PhoneNumberThrottle]

    def post(self, request):
        require_live_session(request)
        payload = StartPhoneVerificationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        ctx = get_context()
        challenge = services.start_phone_verification(
            user=request.user,
            raw_phone=payload.validated_data["phone"],
            ip_address=ctx.ip_address,
            device_fingerprint=payload.validated_data.get("device_fingerprint", ""),
        )
        from apps.core.phone import format_national

        return Response(
            ChallengeIssuedSerializer(
                {
                    "challenge_id": challenge.id,
                    "phone_display": format_national(challenge.phone),
                    "expires_in": CODE_TTL_SECONDS,
                    "resend_in": resend_delay(challenge.send_count),
                    "attempts_allowed": MAX_VERIFY_ATTEMPTS,
                }
            ).data,
            status=status.HTTP_201_CREATED,
        )


class ConfirmPhoneVerificationView(APIView):
    """POST /me/phone/verify — attach the number; never create a session."""

    permission_classes = [IsAuthenticated, IsRegistrationComplete]
    throttle_classes = [OtpVerifyThrottle]

    def post(self, request):
        require_live_session(request)
        payload = ConfirmPhoneVerificationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        ctx = get_context()
        user = services.confirm_phone_verification(
            user=request.user,
            challenge_id=payload.validated_data["challenge_id"],
            code=payload.validated_data["code"],
            ip_address=ctx.ip_address,
        )
        return Response(MeSerializer(user).data)


class ProviderRegistrationPolicyView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        from .provider_terms import policy
        return Response(policy())


class ProviderVerificationView(APIView):
    """GET/POST /me/provider-verification — ask to operate as a provider.

    Deliberately not per property. This decides whether the person may operate
    here at all; whether they control any particular address is a separate
    review against separate evidence.
    """

    permission_classes = [IsAuthenticated, IsRegistrationComplete]

    def get(self, request):
        return Response(services.account_capabilities(request.user)["provider"])

    def post(self, request):
        payload = StartProviderVerificationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        from .provider_approval import require_verified_phone
        require_verified_phone(request.user)

        if "documents" not in payload.validated_data:
            from .provider_approval import start_approval
            from .provider_terms import validate_acceptance
            terms = validate_acceptance(
                accepted=payload.validated_data["terms_accepted"],
                version=payload.validated_data.get("accepted_terms_version"),
                digest=payload.validated_data.get("accepted_terms_digest"),
            )
            start_approval(user=request.user, terms=terms)
            request.user.refresh_from_db()
            return Response(services.account_capabilities(request.user)["provider"], status=201)

        from apps.files.models import StoredFile

        documents = []
        for row in payload.validated_data["documents"]:
            file = StoredFile.objects.filter(id=row["file_id"]).first()
            if file is None:
                raise NotFound("We could not find one of those uploads.")
            documents.append({"file": file, "evidence_type": row["evidence_type"]})

        services.start_provider_verification(user=request.user, documents=documents)
        return Response(
            services.account_capabilities(request.user)["provider"],
            status=status.HTTP_201_CREATED,
        )


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(MeSerializer(request.user).data)

    def patch(self, request):
        allowed = {
            "first_name",
            "last_name",
            "preferred_name",
            "email",
            "preferred_language",
            "data_saver",
        }
        payload = {k: v for k, v in request.data.items() if k in allowed}

        # An address reaches the account only through its code (/me/email/).
        # Sending back the one already on file, or clearing it, is still fine
        # here — forms that save every field at once do both — but a new
        # address written directly would be an unproven one.
        if "email" in payload:
            proposed = str(payload["email"] or "").strip().lower()
            if not proposed:
                payload.pop("email")
                if request.user.email:
                    from .email_verification import clear_email

                    clear_email(user=request.user)
            elif proposed == (request.user.email or ""):
                payload.pop("email")
            else:
                raise ValidationFailed(
                    "Confirm a new email address with the code we send to it.",
                    details={
                        "fields": {
                            "email": ["Confirm a new email address with the code we send to it."]
                        }
                    },
                )
        if not payload:
            return Response(MeSerializer(request.user).data)

        serializer = MeSerializer(request.user, data=payload, partial=True)
        serializer.is_valid(raise_exception=True)

        before = {k: getattr(request.user, k) for k in payload}
        serializer.save()

        from apps.audit.models import AuditAction
        from apps.audit.services import record

        record(
            action=AuditAction.UPDATE,
            aggregate_type="user",
            aggregate_id=request.user.id,
            actor=request.user,
            changes={k: [before[k], payload[k]] for k in payload},
        )
        return Response(serializer.data)


class EmailView(APIView):
    """POST /me/email — send a code to an address; DELETE — take it off.

    POST is both "add" and "change", and asking again for the same address is a
    resend. Nothing changes on the account until /me/email/verify succeeds.
    """

    permission_classes = [IsAuthenticated, IsRegistrationComplete]

    def post(self, request):
        from .email_verification import start_email_verification
        from .serializers import StartEmailVerificationSerializer

        payload = StartEmailVerificationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        verification = start_email_verification(
            user=request.user, raw_email=payload.validated_data["email"]
        )
        return Response(
            {
                "verification_id": verification.id,
                "email": verification.email,
                "expires_in": CODE_TTL_SECONDS,
                "resend_in": resend_delay(verification.send_count),
                "attempts_allowed": MAX_VERIFY_ATTEMPTS,
            },
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request):
        from .email_verification import clear_email

        user = clear_email(user=request.user)
        return Response(MeSerializer(user).data)


class VerifyEmailView(APIView):
    """POST /me/email/verify — confirm the code; the address joins the account."""

    permission_classes = [IsAuthenticated, IsRegistrationComplete]
    throttle_classes = [OtpVerifyThrottle]

    def post(self, request):
        from .email_verification import verify_email
        from .serializers import VerifyEmailSerializer

        payload = VerifyEmailSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        user = verify_email(
            user=request.user,
            verification_id=payload.validated_data["verification_id"],
            code=payload.validated_data["code"],
        )
        return Response(MeSerializer(user).data)


class ProfileView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        return Response(ProfileSerializer(profile, context={"request": request}).data)

    def patch(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        # The request goes into the context because setting a profile photo needs
        # to know who is asking: the file being attached has to belong to them.
        serializer = ProfileSerializer(
            profile, data=request.data, partial=True, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


ROLE_PROFILES = {
    Role.TENANT: (TenantProfile, TenantProfileSerializer),
    Role.LANDLORD: (LandlordProfile, LandlordProfileSerializer),
    Role.AGENT: (AgentProfile, AgentProfileSerializer),
}


class RoleProfileView(APIView):
    """GET/PATCH /me/profile/<role>/ — the role-specific part of a profile."""

    permission_classes = [IsAuthenticated]

    def _resolve(self, request, role):
        if role not in ROLE_PROFILES:
            raise NotFound("There is no profile of that kind.")
        if not request.user.has_role(role):
            raise PermissionDenied(f"Add the {role} role to your account first.")
        model, serializer_class = ROLE_PROFILES[role]
        instance, _ = model.objects.get_or_create(user=request.user)
        return instance, serializer_class

    def get(self, request, role):
        instance, serializer_class = self._resolve(request, role)
        return Response(serializer_class(instance).data)

    def patch(self, request, role):
        instance, serializer_class = self._resolve(request, role)
        serializer = serializer_class(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class RoleView(APIView):
    """POST /me/roles/ — add a role to your own account.

    Only tenant. It was previously landlord and agent too, on the reasoning that
    a role is a statement of intent and the verification behind it is what
    unlocks anything. That reasoning was wrong in one specific way: roles decide
    which workspace a client is offered, so self-granting landlord handed anyone
    the provider interface without a single check having been made. Provider
    standing is now granted by the backend when provider verification is
    approved, and by nothing else.

    Tenant stays self-grantable because it opens only actions the other party
    has to agree to.
    """

    permission_classes = [IsAuthenticated, IsPhoneVerified]

    SELF_GRANTABLE = {Role.TENANT}

    def post(self, request):
        role = request.data.get("role")
        if role not in self.SELF_GRANTABLE:
            raise ValidationFailed(
                "Only a tenant role can be added directly. To operate as a property "
                "provider, submit provider verification."
            )
        if not request.user.is_registration_complete:
            raise ValidationFailed("Finish setting up your account first.")

        if not request.user.has_role(role):
            services.require_tenant_confirmation(request.data.get("tenant_confirmation", ""))
        services.grant_role(user=request.user, role=role, granted_by=request.user)
        return Response(MeSerializer(request.user).data, status=status.HTTP_201_CREATED)

    def delete(self, request):
        role = request.data.get("role")
        services.revoke_role(
            user=request.user, role=role, revoked_by=request.user, reason="removed by user"
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class OnboardingRoleView(APIView):
    """Select initial find/list/both intent after the minimum name step."""

    permission_classes = [IsAuthenticated, IsPhoneVerified]

    def post(self, request):
        services.select_onboarding_role(
            user=request.user,
            intent=request.data.get("intent"),
            role=request.data.get("role"),
        )
        data = MeSerializer(request.user).data
        # One-release compatibility for clients that still call the role-shaped
        # endpoint. New clients use /me/onboarding/intent/ and receive the
        # organization-first route.
        selected = request.data.get("intent")
        if selected in {"list_property", "both"}:
            data["entry_routes"] = {**data["entry_routes"], "web": "/provider"}
        return Response(data)


class OnboardingIntentView(APIView):
    """Select a product journey; this never grants resource authority."""

    permission_classes = [IsAuthenticated, IsPhoneVerified]

    def post(self, request):
        services.select_onboarding_intent(
            user=request.user,
            intent=request.data.get("intent"),
        )
        return Response(MeSerializer(request.user).data)


class OnboardingView(APIView):
    """Save first and last name before initial intent selection."""

    permission_classes = [IsAuthenticated, IsPhoneVerified]

    def post(self, request):
        services.complete_onboarding(user=request.user, data=request.data)
        return Response(MeSerializer(request.user).data)


class DeviceViewSet(ViewSet):
    """The device list a person can actually act on.

    Showing someone every device on their account, with a way to remove one, is
    the cheapest real defence a user has against a compromised session.

    Two actions, because there are two intentions and one of them used to be
    charged the other's price. Signing a device out is the everyday one and is
    reversible — the installation can sign in again with a one-time code, and
    its owner gets the unfamiliar-device alert when it does. Reporting a handset
    lost or stolen bars it, and only Management can lift that.
    """

    permission_classes = [IsAuthenticated]

    def list(self, request):
        session = require_live_session(request)
        devices = services.signed_in_devices(request.user)
        return Response(
            DeviceSerializer(
                devices,
                many=True,
                context={"current_device_id": session.device_id},
            ).data
        )

    def _other_device(self, request, pk):
        current = require_live_session(request)
        device = Device.objects.filter(
            user=request.user,
            id=pk,
            blocked_at__isnull=True,
            removed_at__isnull=True,
        ).first()
        if device is None:
            raise NotFound("That device is not on your account.")
        if device.id == current.device_id:
            raise Conflict("Use the main sign-out action to sign out this device.")
        return device

    def destroy(self, request, pk=None):
        """Sign an installation out. It may sign in again; that is the point."""
        device = self._other_device(request, pk)
        revoked = services.forget_device(device=device, actor=request.user)
        return Response({"sessions_ended": revoked, "blocked": False})

    def block(self, request, pk=None):
        """Report the handset lost or stolen, and bar it until support lifts it."""
        from apps.operations.configuration import value as configuration_value

        if not configuration_value("STOLEN_DEVICE_REPORTING_ENABLED", True):
            raise PermissionDenied("Lost or stolen device reporting is currently unavailable.")
        device = self._other_device(request, pk)
        revoked = services.block_device(
            device=device,
            reason="reported lost or stolen by owner",
            actor=request.user,
        )
        return Response({"sessions_ended": revoked, "blocked": True})


class SessionViewSet(ViewSet):
    permission_classes = [IsAuthenticated]

    def list(self, request):
        current = require_live_session(request)
        sessions = (
            Session.objects.filter(
                user=request.user,
                revoked_at__isnull=True,
                expires_at__gt=timezone.now(),
            )
            .select_related("device")
            .order_by("-issued_at")
        )
        return Response(
            SessionSerializer(sessions, many=True, context={"current_session_id": current.id}).data
        )

    @transaction.atomic
    def destroy(self, request, pk=None):
        current = require_live_session(request)
        target = (
            Session.objects.select_for_update()
            .filter(
                id=pk,
                user=request.user,
                revoked_at__isnull=True,
                expires_at__gt=timezone.now(),
            )
            .first()
        )
        if target is None:
            raise NotFound("That signed-in session is no longer active.")
        if target.id == current.id:
            raise Conflict("Use the main sign-out action to sign out this device.")

        services.sign_out(session=target, reason="signed_out_from_session_list")
        return Response(status=status.HTTP_204_NO_CONTENT)


class SecurityStatusView(APIView):
    """GET /me/security/ — what the person needs to know about their own account.

    Written for a user, not an analyst: what is protecting the account, what is
    currently held and why, and what to do about it.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from apps.operations.configuration import value as configuration_value

        session = require_live_session(request)
        assessment = services.assess_user_risk(request.user, device=session.device)

        return Response(
            {
                "level": assessment.level,
                "reasons": list(assessment.reasons),
                "payouts_held": assessment.blocks_money_movement,
                "hold_remaining_hours": round(assessment.hold_remaining_hours, 1),
                "active_sessions": Session.objects.filter(
                    user=request.user, revoked_at__isnull=True, expires_at__gt=timezone.now()
                ).count(),
                "devices": services.signed_in_devices(request.user).count(),
                "phone_verified": request.user.is_phone_verified,
                "stolen_device_reporting_enabled": bool(
                    configuration_value("STOLEN_DEVICE_REPORTING_ENABLED", True)
                ),
            }
        )


class StepUpView(APIView):
    """POST /auth/step-up/ — prove the number again before a sensitive action."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [OtpVerifyThrottle]

    def post(self, request):
        action_name = request.data.get("action", "")
        if not action_name:
            raise ValidationFailed("Say which action needs confirming.")

        ctx = get_context()
        challenge = services.require_step_up(
            user=request.user, action=action_name, ip_address=ctx.ip_address
        )
        return Response(
            {"challenge_id": challenge.id, "expires_in": CODE_TTL_SECONDS},
            status=status.HTTP_201_CREATED,
        )
