"""Durable Mongo-backed outline queue, with single-claim and bounded paid dispatch."""

import logging
from datetime import datetime, timedelta, timezone
from pymongo import ReturnDocument
from database import db
from services import studio_store as store
from services.ai_outline_provider import config, generate_outline, GenerationError

logger = logging.getLogger(__name__)
BUSY = ("queued", "running")
DEFAULT_LIMIT = 10


def utc():
    return datetime.now(timezone.utc)


def month_key():
    return utc().strftime("%Y_%m")


def quota_summary(doc, month=None):
    month = month or month_key()
    policy = (doc or {}).get("ai_policy") or {}
    limit = policy.get("monthly_generation_limit", DEFAULT_LIMIT)
    used = ((doc or {}).get("ai_outline_usage") or {}).get(month, 0)
    return {
        "month": month.replace("_", "-"),
        "limit": limit,
        "used": used,
        "remaining": max(0, limit - used),
        "allowed": policy.get("generation_allowed", True),
    }


async def reserve_attempt(actor_id):
    """One atomic conditional increment against the current account policy and quota."""
    month = month_key()
    path = "ai_outline_usage." + month
    return await db.users.find_one_and_update(
        {
            "_id": actor_id,
            "blocked": {"$ne": True},
            "$or": [{"role": "admin"}, {"role": "instructor", "is_verified": True}],
            "ai_policy.generation_allowed": {"$ne": False},
            "$expr": {
                "$lt": [
                    {"$ifNull": ["$" + path, 0]},
                    {"$ifNull": ["$ai_policy.monthly_generation_limit", DEFAULT_LIMIT]},
                ]
            },
        },
        {"$inc": {path: 1}},
        projection={"_id": 1},
        return_document=ReturnDocument.AFTER,
    )


async def create_outline_indexes():
    await db.ai_course_drafts.create_index([("job.status", 1), ("job.queued_at", 1)])
    await db.ai_course_drafts.create_index([("job.status", 1), ("job.lease_until", 1)])


async def expire_jobs():
    stamp = utc().isoformat()
    await db.ai_course_drafts.update_many(
        {
            "job.status": "running",
            "job.kind": {"$nin": ["lessons", "assessment"]},
            "job.lease_until": {"$lte": stamp},
        },
        {
            "$set": {
                "job.status": "failed",
                "job.finished_at": stamp,
                "job.error": "Generation interrupted or worker restarted. Retry explicitly; a charge may have occurred.",
                "updated_at": stamp,
            },
            "$inc": {"revision": 1},
        },
    )


async def claim_job():
    current = utc()
    return await db.ai_course_drafts.find_one_and_update(
        {
            "status": {"$in": ["draft", "changes_requested"]},
            "job.status": "queued",
            "job.kind": {"$nin": ["lessons", "assessment"]},
        },
        {
            "$set": {
                "job.status": "running",
                "job.started_at": current.isoformat(),
                "job.lease_until": (current + timedelta(seconds=240)).isoformat(),
                "updated_at": current.isoformat(),
            }
        },
        sort=[("job.queued_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


def claim_filter(draft):
    return {
        "_id": draft["_id"],
        "job.id": draft["job"]["id"],
        "job.status": "running",
        "job.lease_until": {"$gt": utc().isoformat()},
    }


async def finish(draft, *, outline=None, error=None, usage=None):
    stamp = utc().isoformat()
    updates = {
        "job.status": "succeeded" if outline is not None else "failed",
        "job.finished_at": stamp,
        "job.error": error,
        "job.usage": usage or {},
        "updated_at": stamp,
    }
    if outline is not None:
        updates.update(
            outline=outline,
            outline_status="review",
            outline_stale=False,
            outline_updated_at=stamp,
            outline_approved_at=None,
            outline_approved_by=None,
        )
    if outline is None:
        await db.ai_course_drafts.update_one(
            store.lease(draft), {"$set": updates, "$inc": {"revision": 1}}
        )
        return

    def done(d):
        store.check(not d.get("lesson_content") and not d.get("assessments"))
        d["studio_ids"] = store.fresh_layout(outline)
        for k, v in updates.items():
            if k.startswith("job."):
                d["job"][k[4:]] = v
            else:
                d[k] = v

    await store.change(db, store.lease(draft), done, worker=True)


async def process_outline_job():
    """Called by existing APScheduler. Never retries a running/ambiguous paid call."""
    await expire_jobs()
    if not config()["generation_available"]:
        # Leave queued work intact while AI is disabled. Owners can cancel it.
        return
    draft = await claim_job()
    if not draft:
        return
    actor = draft["job"]["requested_by"]
    try:
        if "studio_store" in draft:
            hydrated = await store.read(db, store.lease(draft))
            if not hydrated:
                return
            draft = hydrated
        # Check current access as well as authorization at enqueue.
        user = await db.users.find_one({"_id": actor}, {"role": 1, "blocked": 1, "is_verified": 1})
        if (
            not user
            or user.get("blocked")
            or (
                user.get("role") != "admin"
                and (
                    user.get("role") != "instructor"
                    or not user.get("is_verified")
                    or draft["owner_id"] != actor
                )
            )
        ):
            await finish(draft, error="The requesting account is no longer authorized.")
            return
        current = config()
        if not current["generation_available"]:
            await finish(draft, error="AI generation is disabled.")
            return
        # Reserve before dispatch, even if the network/provider later fails.
        reserved = await reserve_attempt(actor)
        if not reserved:
            await finish(draft, error="AI allowance exhausted or generation disabled for this account.")
            return
        marked = await db.ai_course_drafts.update_one(
            claim_filter(draft), {"$set": {"job.attempt_reserved": True, "job.model": current["model"]}}
        )
        if not marked.matched_count:
            return  # fail closed; reservation remains consumed
        outline, usage = await generate_outline(draft, current["model"])
        await finish(draft, outline=outline, usage=usage)
    except GenerationError as exc:
        await finish(draft, error=str(exc), usage=exc.usage)
    except Exception as exc:
        # Do not log prompts, API keys, provider bodies or exception strings.
        logger.error("Outline job failed (%s)", type(exc).__name__)
        await finish(
            draft, error="Generation failed unexpectedly. Contact the administrator or retry explicitly."
        )
