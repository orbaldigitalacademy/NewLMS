"""Optional review mail outbox. The in-app notification is the source of record."""

import os
from datetime import datetime, timezone, timedelta
from uuid import uuid4
from urllib.parse import urlsplit, quote
import httpx
from pymongo import ReturnDocument


def enabled():
    return os.getenv("ORBAL_STUDIO_REVIEW_EMAIL", "").lower() == "true"


def now():
    return datetime.now(timezone.utc)


async def enqueue(db, d, s):
    if not enabled():
        return
    e = d["review_events"][-1]
    query = {"_id": d["owner_id"]} if e["action"] not in ("submit", "resubmit") else {"role": "admin"}
    async for u in db.users.find(
        {**query, "is_verified": True, "blocked": {"$ne": True}}, {"_id": 1}, session=s
    ):
        if u["_id"] == e["actor_id"]:
            continue
        await db.studio_mail.insert_one(
            {
                "_id": e["id"] + "-" + str(u["_id"]),
                "user_id": u["_id"],
                "draft_id": d["_id"],
                "action": e["action"],
                "state": "pending",
                "tries": 0,
                "due": now(),
                "created": now(),
            },
            session=s,
        )


async def process():
    from database import db

    await deliver(db)


async def deliver(db):
    key = os.getenv("RESEND_API_KEY", "").strip()
    site = os.getenv("FRONTEND_URL", "").rstrip("/")
    parts = urlsplit(site)
    if (
        not enabled()
        or not key
        or parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.query
        or parts.fragment
    ):
        return
    stamp = now()
    token = str(uuid4())
    row = await db.studio_mail.find_one_and_update(
        {"state": {"$in": ["pending", "sending"]}, "due": {"$lte": stamp}},
        {
            "$set": {"state": "sending", "lease": token, "due": stamp + timedelta(minutes=3)},
            "$inc": {"tries": 1},
        },
        sort=[("due", 1)],
        return_document=ReturnDocument.AFTER,
    )
    if not row:
        return
    result = {"state": "skipped"}
    user = await db.users.find_one({"_id": row["user_id"], "is_verified": True, "blocked": {"$ne": True}})
    draft = await db.ai_course_drafts.find_one({"_id": row["draft_id"]}, {"owner_id": 1})
    if (
        user
        and draft
        and user.get("email")
        and (
            user["role"] == "admin" or (user["role"] == "instructor" and draft["owner_id"] == user["_id"])
        )
    ):
        if row["tries"] > 5 or stamp - row["created"].replace(tzinfo=timezone.utc) > timedelta(hours=20):
            result = {"state": "failed"}
        else:
            message = {
                "from": os.getenv("EMAIL_FROM", "Orbal Digital Academy <noreply@orbalacademy.com>"),
                "to": [user["email"]],
                "subject": "Course Studio review update",
                "text": "Course review update — "
                + row["action"].replace("_", " ")
                + ". Sign in to see the review and next steps.\n"
                + site
                + "/instructor/studio/"
                + quote(row["draft_id"], safe="")
                + "/outline",
            }
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    res = await client.post(
                        "https://api.resend.com/emails",
                        json=message,
                        headers={
                            "Authorization": "Bearer " + key,
                            "Idempotency-Key": "studio/" + row["_id"],
                        },
                    )
                    res.raise_for_status()
                result = {"state": "sent", "sent_at": now()}
            except httpx.HTTPError:
                result = {
                    "state": "pending" if row["tries"] < 5 else "failed",
                    "due": stamp + timedelta(minutes=2 ** row["tries"]),
                }
    await db.studio_mail.update_one(
        {"_id": row["_id"], "lease": token}, {"$set": result, "$unset": {"lease": ""}}
    )
