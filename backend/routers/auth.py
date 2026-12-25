"""Auth router - register, verify email, resend verification, login, me."""

from __future__ import annotations

import hashlib
import html
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

import resend
from urllib.parse import quote

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    status,
)
from pydantic import BaseModel, EmailStr, SecretStr

from auth import get_current_user
from database import db
from models.user import (
    AuthResponse,
    User,
    UserLogin,
    UserPublic,
    UserRegister,
    UserRole,
)
from utils.security import create_access_token, hash_password, verify_password
from services import account_activation as activation

router = APIRouter(prefix="/auth", tags=["auth"])

logger = logging.getLogger(__name__)


# -------------------------------------------------------------------
# Configuration
# -------------------------------------------------------------------

FRONTEND_URL = os.getenv(
    "FRONTEND_URL",
    "http://localhost:3000",
).rstrip("/")

resend.api_key = os.getenv("RESEND_API_KEY")

# Sender for registration and email verification
EMAIL_FROM = os.getenv(
    "EMAIL_FROM",
    "Orbal Digital Academy <admin@orbalacademy.com>"
)

# Sender for password reset emails
PASSWORD_RESET_EMAIL_FROM = os.getenv(
    "PASSWORD_RESET_EMAIL_FROM",
    EMAIL_FROM
)

# -------------------------------------------------------------------
# Response models
# -------------------------------------------------------------------

class MessageResponse(BaseModel):
    message: str


class RegisterRequest(UserRegister):
    next: str | None = None


class ResendVerificationRequest(BaseModel):
    email: EmailStr
    next: str | None = None


# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_public(user: User) -> UserPublic:
    role = user.role.value if isinstance(user.role, UserRole) else user.role

    return UserPublic(
        id=user.id,
        email=user.email,
        name=user.name,
        role=role,
        avatar_url=user.avatar_url,
        bio=user.bio,
        blocked=user.blocked,
        is_verified=user.is_verified,
        verified_at=user.verified_at,
        created_at=user.created_at,
    )


def _role_value(user: User) -> str:
    return user.role.value if isinstance(user.role, UserRole) else user.role


class VerificationLink(BaseModel):
    token: SecretStr


class ActivationRequest(VerificationLink):
    new_password: SecretStr | None = None


@router.post("/register", response_model=MessageResponse, status_code=status.HTTP_201_CREATED)
async def register(data: RegisterRequest, background_tasks: BackgroundTasks):
    await activation.create(db, background_tasks, data, UserRole.STUDENT, next_path=data.next)
    return MessageResponse(message="Registration successful. Check your email to verify your account.")


@router.post("/verification-info")
async def verification_info(data: VerificationLink):
    doc = await activation.inspect_link(db, data.token.get_secret_value())
    return {"password_required": activation.needs_setup(doc)}


async def _confirm(token, password=None):
    doc, setup = await activation.consume(db, token, password)
    if setup:
        return {
            "message": "Email verified and password saved. Sign in to continue.",
            "sign_in_required": True,
        }
    # Preserve the existing self-registration sign-in and course redirect.
    role = doc.get("role", "student")
    token = create_access_token({"sub": str(doc["_id"]), "email": doc["email"], "role": role})
    return {
        "message": "Your email has been verified.",
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": str(doc["_id"]),
            "email": doc["email"],
            "name": doc.get("name"),
            "role": role,
            "is_verified": True,
        },
    }


@router.post("/verify-email")
async def activate_account(data: ActivationRequest):
    password = data.new_password.get_secret_value() if data.new_password is not None else None
    return await _confirm(data.token.get_secret_value(), password)


@router.get("/verify-email", deprecated=True)
async def verify_email(token: str):
    # Compatibility for old registration clients only. Never completes an invitation.
    return await _confirm(token)


@router.post("/resend-verification", response_model=MessageResponse)
async def resend_verification(data: ResendVerificationRequest, background_tasks: BackgroundTasks):
    background_tasks.add_task(activation.public_resend, db, str(data.email).strip().lower(), data.next)
    return MessageResponse(message=activation.PUBLIC_MESSAGE)


@router.post(
    "/login",
    response_model=AuthResponse,
)
async def login(data: UserLogin):
    email = data.email.strip().lower()

    document = await db.users.find_one({"email": email})

    if not document:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    user = User.from_mongo(document)

    if not verify_password(data.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if user.blocked:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been blocked",
        )

    if not user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Your email address has not been verified. "
                "Please check your email or request a new "
                "verification link."
            ),
        )

    token = create_access_token(
        {
            "sub": user.id,
            "role": _role_value(user),
        }
    )

    return AuthResponse(
        access_token=token,
        user=_to_public(user),
    )


# -------------------------------------------------------------------
# Current user
# -------------------------------------------------------------------

@router.get(
    "/me",
    response_model=UserPublic,
)
async def me(
    user: User = Depends(get_current_user),
):
    return _to_public(user)


# ============================================================
# FORGOT PASSWORD & RESET PASSWORD
# Orbal Digital Academy LMS
# ============================================================


RESET_TOKEN_EXPIRE_MINUTES = int(
    os.getenv("RESET_TOKEN_EXPIRE_MINUTES", "30")
)

RESET_REQUEST_COOLDOWN_SECONDS = 60


# ------------------------------------------------------------
# Request models
# ------------------------------------------------------------

class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


# ------------------------------------------------------------
# Generate secure password reset token
# ------------------------------------------------------------

def _create_password_reset_token():
    raw_token = secrets.token_urlsafe(32)

    token_hash = hashlib.sha256(
        raw_token.encode("utf-8")
    ).hexdigest()

    expires_at = _utc_now() + timedelta(
        minutes=RESET_TOKEN_EXPIRE_MINUTES
    )

    return raw_token, token_hash, expires_at


# ------------------------------------------------------------
# Send password reset email using Resend
# ------------------------------------------------------------

def send_password_reset_email(
    recipient_email: str,
    recipient_name: str,
    reset_url: str,
) -> bool:

    try:
        safe_name = html.escape(recipient_name)
        safe_url = html.escape(reset_url, quote=True)

        email_html = f"""
        <!DOCTYPE html>
        <html lang="en">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport"
                  content="width=device-width, initial-scale=1">
        </head>

        <body style="
            margin:0;
            padding:0;
            background:#f4f6fa;
            font-family:Arial,Helvetica,sans-serif;
            color:#17253e;
        ">

        <table role="presentation"
               width="100%"
               cellpadding="0"
               cellspacing="0">

            <tr>
                <td align="center" style="padding:30px 12px;">

                    <table role="presentation"
                           width="100%"
                           cellpadding="0"
                           cellspacing="0"
                           style="
                               max-width:600px;
                               background:#ffffff;
                               border-radius:12px;
                               overflow:hidden;
                           ">

                        <tr>
                            <td style="
                                background:#17315c;
                                padding:30px;
                                text-align:center;
                            ">

                                <h1 style="
                                    color:#ffffff;
                                    margin:0;
                                    font-size:25px;
                                ">
                                    ORBAL DIGITAL ACADEMY
                                </h1>

                                <p style="
                                    color:#dce7fa;
                                    font-size:14px;
                                ">
                                    Learning Management System
                                </p>

                            </td>
                        </tr>

                        <tr>
                            <td style="padding:35px 30px;">

                                <h2 style="
                                    color:#17315c;
                                    margin-top:0;
                                ">
                                    Reset Your Password
                                </h2>

                                <p>Hello <strong>{safe_name}</strong>,</p>

                                <p style="line-height:1.7;">
                                    We received a request to reset
                                    the password associated with
                                    your Orbal Digital Academy account.
                                </p>

                                <p style="line-height:1.7;">
                                    Click the button below to
                                    create a new password.
                                </p>

                                <div style="
                                    text-align:center;
                                    margin:35px 0;
                                ">

                                    <a href="{safe_url}"
                                       style="
                                           background:#0B5ED7;
                                           color:#ffffff;
                                           padding:15px 30px;
                                           border-radius:7px;
                                           text-decoration:none;
                                           font-weight:bold;
                                           display:inline-block;
                                       ">
                                        Reset My Password
                                    </a>

                                </div>

                                <p style="
                                    font-size:14px;
                                    color:#666666;
                                ">
                                    This password reset link will
                                    expire in
                                    {RESET_TOKEN_EXPIRE_MINUTES}
                                    minutes.
                                </p>

                                <p style="
                                    font-size:14px;
                                    color:#666666;
                                ">
                                    If you did not request a
                                    password reset, you can
                                    safely ignore this email.
                                </p>

                                <hr style="
                                    border:0;
                                    border-top:1px solid #eeeeee;
                                    margin:30px 0;
                                ">

                                <p style="
                                    font-size:12px;
                                    color:#888888;
                                ">
                                    For assistance, contact
                                    Orbal Digital Academy support.
                                </p>

                            </td>
                        </tr>

                        <tr>
                            <td style="
                                background:#f1f4f8;
                                text-align:center;
                                padding:20px;
                                font-size:12px;
                                color:#777777;
                            ">
                                © Orbal Digital Academy.
                                All rights reserved.
                            </td>
                        </tr>

                    </table>

                </td>
            </tr>

        </table>

        </body>
        </html>
        """

        response = resend.Emails.send({
            "from": PASSWORD_RESET_EMAIL_FROM,
            "to": [recipient_email],
            "subject": (
                "Reset Your Password | "
                "Orbal Digital Academy"
            ),
            "html": email_html,
            "text": (
                f"Hello {recipient_name},\n\n"
                "We received a request to reset your password.\n\n"
                f"Reset your password here:\n{reset_url}\n\n"
                f"This link expires in "
                f"{RESET_TOKEN_EXPIRE_MINUTES} minutes.\n\n"
                "If you did not request this, ignore this email.\n\n"
                "Orbal Digital Academy"
            ),
        })

        logger.info(
            "Password reset email accepted by Resend for %s",
            recipient_email
        )

        return True

    except Exception:
        logger.exception(
            "Failed to send password reset email to %s",
            recipient_email
        )
        return False


# ------------------------------------------------------------
# FORGOT PASSWORD ENDPOINT
# ------------------------------------------------------------

@router.post(
    "/forgot-password",
    response_model=MessageResponse
)
async def forgot_password(
    data: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
):

    email = data.email.strip().lower()

    generic_message = (
        "If an account exists with this email address, "
        "a password reset link will be sent."
    )

    document = await db.users.find_one({
        "email": email
    })

    # Do not disclose whether the account exists.
    if not document or document.get("blocked"):
        return MessageResponse(message=generic_message)
    if not document.get("is_verified"):
        background_tasks.add_task(activation.public_resend, db, email, None)
        return MessageResponse(message=generic_message)

    now = _utc_now()

    last_sent = document.get("password_reset_sent_at")

    if last_sent:
        if last_sent.tzinfo is None:
            last_sent = last_sent.replace(
                tzinfo=timezone.utc
            )

        seconds_elapsed = (
            now - last_sent
        ).total_seconds()

        if seconds_elapsed < RESET_REQUEST_COOLDOWN_SECONDS:
            return MessageResponse(message=generic_message)

    raw_token, token_hash, expires_at = (
        _create_password_reset_token()
    )

    # Atomic cooldown check: only one concurrent request
    # can claim the reset window for this user.
    cutoff = now - timedelta(
        seconds=RESET_REQUEST_COOLDOWN_SECONDS
    )

    result = await db.users.update_one(
        {
            "_id": document["_id"],
            "is_verified": True, "blocked": {"$ne": True},
            "$or": [
                {"password_reset_sent_at": {"$exists": False}},
                {"password_reset_sent_at": {"$lte": cutoff}}
            ]
        },
        {
            "$set": {
                "password_reset_token_hash": token_hash,
                "password_reset_expires_at": expires_at,
                "password_reset_sent_at": now
            }
        }
    )

    if result.modified_count == 0:
        return MessageResponse(message=generic_message)

    reset_url = (
        f"{FRONTEND_URL}/reset-password"
        f"?token={quote(raw_token, safe='')}"
    )

    background_tasks.add_task(
        send_password_reset_email,
        email,
        document.get("name", "Student"),
        reset_url
    )

    return MessageResponse(message=generic_message)


# ------------------------------------------------------------
# RESET PASSWORD ENDPOINT
# ------------------------------------------------------------

@router.post(
    "/reset-password",
    response_model=MessageResponse
)
async def reset_password(data: ResetPasswordRequest):

    if len(data.new_password) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must contain at least 8 characters."
        )

    if len(data.new_password.encode("utf-8")) > 72:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must not exceed 72 UTF-8 bytes."
        )

    if not data.token or len(data.token) > 256:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired password reset link."
        )

    token_hash = hashlib.sha256(
        data.token.encode("utf-8")
    ).hexdigest()

    now = _utc_now()

    # Hash password before consuming the token.
    new_password_hash = hash_password(
        data.new_password
    )

    # Atomically verify expiry and consume the token.
    # This prevents two requests from using one token.
    result = await db.users.update_one(
        {
            "is_verified": True, "blocked": {"$ne": True},
            "password_reset_token_hash": token_hash,
            "password_reset_expires_at": {
                "$gt": now
            }
        },
        {
            "$set": {
                "password_hash": new_password_hash,
                "password_changed_at": now
            },
            "$unset": {
                "password_reset_token_hash": "",
                "password_reset_expires_at": "",
                "password_reset_sent_at": ""
            }
        }
    )

    if result.modified_count == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Invalid or expired password reset link. "
                "Please request a new one."
            )
        )

    return MessageResponse(
        message=(
            "Your password has been reset successfully. "
            "You can now log in with your new password."
        )
    )
