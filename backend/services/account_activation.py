"""Orbal account invitations and verification shared by Auth, Admin and Studio."""

from __future__ import annotations

import hashlib
import html
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from math import ceil
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import resend
from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from starlette.concurrency import run_in_threadpool

from models.user import User, UserRole
from utils.security import hash_password

log = logging.getLogger(__name__)
COOLDOWN_SECONDS = 60
TTL_HOURS = max(1, int(os.environ.get("EMAIL_VERIFICATION_EXPIRE_HOURS", "24")))
PENDING = {"is_verified": {"$ne": True}, "blocked": {"$ne": True}}
BAD_LINK = "This link is invalid, expired or already used. Request a new verification email."
PUBLIC_MESSAGE = (
    "If this account needs verification, we’ll email a link. "
    "Check your inbox and spam folder. Allow a minute before trying again."
)


def now():
    return datetime.now(timezone.utc)


def utc(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            return utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            pass
    return None


def retry_after(doc):
    sent = utc(doc.get("verification_sent_at"))
    if not sent:
        return 0
    return max(0, ceil((sent + timedelta(seconds=COOLDOWN_SECONDS) - now()).total_seconds()))


def safe_next(value):
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
        or len(value) > 1200
        or "\\" in value
        or any(ord(c) < 32 for c in value)
    ):
        return "/dashboard"
    return value


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def needs_setup(doc):
    # Older unverified records cannot reliably tell us who chose their password.
    return not (doc.get("verification_kind") == "registration" and doc.get("role") == "student")


def issue(email, kind, requested_by, stamp):
    raw = secrets.token_urlsafe(32)
    return raw, {
        "verification_kind": kind,
        "verification_token_hash": digest(raw),
        "verification_token_expires_at": stamp + timedelta(hours=TTL_HOURS),
        "verification_sent_at": stamp,
        "verification_target": email,
        "verification_dispatch_id": str(uuid4()),
        "verification_delivery": "queued",
        "verification_requested_by": requested_by,
    }


def activation_url(token, destination):
    origin = os.environ.get("FRONTEND_URL", "").strip().rstrip("/")
    parts = urlsplit(origin)
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parts.hostname
        or parts.port == 0
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path
        or any(ch.isspace() or ch == "\\" for ch in origin)
        or not (parts.scheme == "https" or (parts.scheme == "http" and local))
    ):
        raise ValueError("Invalid frontend origin")
    # Fragments are read by the app and never sent in the initial HTTP request.
    return origin + "/verify-email#" + urlencode({"token": token, "next": safe_next(destination)})


def send_mail(address, name, url, setup):
    """Return success only when the existing Resend provider accepts the request."""
    subject = (
        "Set your Orbal Digital Academy password"
        if setup
        else "Verify your Orbal Digital Academy email"
    )
    line = (
        "Set your own password to verify this email address and activate your account."
        if setup
        else "Please confirm this email address to finish your registration."
    )
    label = "Set password and activate" if setup else "Verify my email"
    expiry = (
        f"This link expires in {TTL_HOURS} hour" + ("" if TTL_HOURS == 1 else "s") + " and works once."
    )
    footer = "If you did not expect this email, you can ignore it."
    content = f"""
    <div style="background:#f1f5fb;padding:28px 14px;font:16px/1.6 Arial,sans-serif;color:#183451">
      <div style="max-width:560px;margin:auto;background:white;border-radius:14px;overflow:hidden">
        <div style="background:#102b5b;color:white;padding:20px 28px;font-weight:bold">Orbal Digital Academy</div>
        <div style="padding:26px">
          <p>Hello {html.escape(name)},</p><p>{line}</p>
          <p><a style="display:inline-block;padding:12px 18px;background:#07509a;color:white;text-decoration:none;border-radius:7px"
          href="{html.escape(url,quote=True)}">{label}</a></p>
          <p>{expiry} Use only the latest email.</p>
          <p style="font-size:14px;color:#506377">{footer}</p>
        </div>
      </div>
    </div>"""
    result = resend.Emails.send(
        {
            "from": os.getenv("EMAIL_FROM", "Orbal Digital Academy <admin@orbalacademy.com>"),
            "to": [address],
            "subject": subject,
            "html": content,
            "text": f"Hello {name},\n\n{line}\n\n{label}\n{url}\n\n{expiry} Use only the latest email.\n{footer}\n\nOrbal Digital Academy",
        }
    )
    return bool(result.get("id") if isinstance(result, dict) else getattr(result, "id", None))


async def deliver(db, record, raw, destination):
    # If another request has already rotated or consumed the link, skip this send.
    key = {
        "_id": record["_id"],
        "email": record["email"],
        "verification_dispatch_id": record["verification_dispatch_id"],
        "verification_token_hash": record["verification_token_hash"],
        **PENDING,
    }
    try:
        if not await db.users.find_one(key, {"_id": 1}):
            return
        ok = await run_in_threadpool(
            send_mail,
            record["email"],
            record.get("name") or "there",
            activation_url(raw, destination),
            needs_setup(record),
        )
    except Exception:
        ok = False
    if not ok:
        log.warning("Verification mail failed for dispatch %s", record["verification_dispatch_id"])
    try:
        await db.users.update_one(
            key, {"$set": {"verification_delivery": "accepted" if ok else "failed"}}
        )
    except Exception:
        log.warning(
            "Could not record verification delivery for dispatch %s", record["verification_dispatch_id"]
        )


async def create(db, background, data, role, actor_id=None, next_path=None):
    """A self-registrant supplies a password. An invited user always sets their own."""
    name, email = data.name.strip(), str(data.email).strip().lower()
    if not name:
        raise HTTPException(422, "Enter a name.")
    existing = await db.users.find_one({"email": email}, {"is_verified": 1})
    if existing:
        if not actor_id and not existing.get("is_verified"):
            raise HTTPException(
                400, "An account exists. Request a new verification email from the login page."
            )
        raise HTTPException(400, "Email already registered")
    kind = "setup" if actor_id else "registration"
    secret = secrets.token_urlsafe(32) if actor_id else data.password
    if len(secret.encode("utf-8")) > 72:
        raise HTTPException(422, "Password must fit within 72 UTF-8 bytes.")
    user = User(
        email=email,
        name=name,
        role=role,
        is_verified=False,
        password_hash=await run_in_threadpool(hash_password, secret),
    )
    doc = user.to_mongo()
    # The original LMS has an instructor role but no AI Studio package.
    # Keep authentication independent of Studio and use its real policy when installed.
    if role == UserRole.INSTRUCTOR and find_spec("models.ai_studio") is not None:
        from models.ai_studio import InstructorPolicy

        doc["ai_policy"] = InstructorPolicy().model_dump()
    raw, fields = issue(email, kind, actor_id or "registration", now())
    doc.update(fields)
    try:
        await db.users.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(
            409, "Could not create the account. Check whether the email is already registered."
        ) from None
    background.add_task(deliver, db, doc, raw, next_path)
    return user


async def rotate(db, query, requested_by):
    """Claim one send slot with a compare-and-set on the previous hash and timestamp."""
    doc = await db.users.find_one(
        {**query, **PENDING},
        {
            "email": 1,
            "name": 1,
            "role": 1,
            "verification_kind": 1,
            "verification_sent_at": 1,
            "verification_token_hash": 1,
        },
    )
    if not doc:
        return None
    wait = retry_after(doc)
    if wait:
        raise HTTPException(
            429, f"Please wait {wait} seconds before resending.", headers={"Retry-After": str(wait)}
        )
    raw, fields = issue(
        doc["email"], "setup" if needs_setup(doc) else "registration", requested_by, now()
    )
    match = {
        "_id": doc["_id"],
        "email": doc["email"],
        **PENDING,
        "verification_token_hash": doc.get("verification_token_hash"),
        "verification_sent_at": doc.get("verification_sent_at"),
    }
    current = await db.users.find_one_and_update(
        match,
        {"$set": fields},
        projection={
            "email": 1,
            "name": 1,
            "role": 1,
            "verification_kind": 1,
            "verification_dispatch_id": 1,
            "verification_token_hash": 1,
        },
        return_document=ReturnDocument.AFTER,
    )
    if not current:
        raise HTTPException(409, "Account changed. Refresh the verification status.")
    return current, raw


async def public_resend(db, email, next_path):
    # Run even the account lookup after the generic HTTP response.
    try:
        result = await rotate(db, {"email": email}, "self")
        if result:
            await deliver(db, *result, next_path)
    except HTTPException:
        return
    except Exception:
        log.warning("Unable to complete the public verification request")


def token_filter(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z0-9_-]{24,200}", raw):
        raise HTTPException(400, BAD_LINK)
    return {
        "verification_token_hash": digest(raw),
        "verification_token_expires_at": {"$gt": now()},
        **PENDING,
    }


async def inspect_link(db, raw):
    doc = await db.users.find_one(
        token_filter(raw), {"email": 1, "role": 1, "verification_kind": 1, "verification_target": 1}
    )
    if not doc or doc.get("verification_target", doc.get("email")) != doc.get("email"):
        raise HTTPException(400, BAD_LINK)
    return doc


async def consume(db, raw, new_password=None):
    doc = await inspect_link(db, raw)
    setup = needs_setup(doc)
    values = {"is_verified": True}
    if setup:
        if (
            not isinstance(new_password, str)
            or len(new_password) < 12
            or not new_password.strip()
            or len(new_password.encode("utf-8")) > 72
        ):
            raise HTTPException(
                400, "Choose a password of at least 12 characters and at most 72 UTF-8 bytes."
            )
        values["password_hash"] = await run_in_threadpool(hash_password, new_password)
        values["password_changed_at"] = now()
    elif new_password is not None:
        raise HTTPException(400, "Use the password you chose at registration.")
    values["verified_at"] = now()
    unset = {
        key: ""
        for key in (
            "verification_token_hash",
            "verification_token_expires_at",
            "verification_target",
            "verification_dispatch_id",
            "verification_delivery",
            "verification_kind",
            "password_reset_token_hash",
            "password_reset_expires_at",
            "password_reset_sent_at",
        )
    }
    # Recheck expiry, identity, state and the exact token after any slow password work.
    key = {
        **token_filter(raw),
        "_id": doc["_id"],
        "email": doc["email"],
        "role": doc.get("role"),
        "verification_kind": doc.get("verification_kind"),
    }
    confirmed = await db.users.find_one_and_update(
        key,
        {"$set": values, "$unset": unset},
        projection={"name": 1, "email": 1, "role": 1},
        return_document=ReturnDocument.AFTER,
    )
    if not confirmed:
        raise HTTPException(400, BAD_LINK)
    return confirmed, setup
