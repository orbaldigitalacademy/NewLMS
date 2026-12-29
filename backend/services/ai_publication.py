"""Create an independent, immutable Academy release from a frozen 7A draft.

The 7B.1 collections are offline copies. Only the reviewed source is read.
Student documents are constructed field by field. No prompt, file, teaching
guide, historical content, assessment or private review note is copied.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid5
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pymongo import ReadPreference
from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from services import studio_store as store
from models.course import Course
from models.lesson import Lesson
from models.ai_outline import CourseOutline
from services.ai_assessments import Assessment, fingerprint
from services.ai_lessons import LessonContent
from services.ai_review import readiness, transition

# Match 7B.1's UUID namespace to give the same identity to a frozen position.
NS = UUID("c3b7f062-209a-4d77-a818-78c143805b51")
STUDIO_FLAG = "ORBAL_STUDIO_PUBLISHING"
PUBLICATION_ERROR = "This approved revision cannot be published. Review its source integrity."
CONFLICT = "The publication changed. Refresh the workspace before continuing."


def enabled():
    return os.getenv(STUDIO_FLAG, "").strip().lower() in ("true", "1", "yes")


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def approval_digest(d):
    # A seal covers every private input to publication, including the assessment
    # answers, fingerprints and review chain. Publication metadata changes independently.
    return digest(
        {
            k: d.get(k)
            for k in (
                "_id",
                "owner_id",
                "owner_name",
                "title",
                "level",
                "duration_weeks",
                "outline",
                "outline_status",
                "outline_stale",
                "outline_approved_by",
                "outline_approved_at",
                "lesson_content",
                "assessments",
                "revision",
                "status",
                "approved_revision",
                "review_events",
            )
            + (("approval_format", "studio_ids") if d.get("approval_format") == 2 else ())
        }
    )


def source_id(draft_id, key):
    return str(uuid5(NS, f"{draft_id}:{key}"))


def guard(ok, detail=PUBLICATION_ERROR):
    if not ok:
        raise HTTPException(409, detail)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class Listing(Strict):
    revision: int = Field(ge=1)
    category: str = Field(min_length=2, max_length=100)
    level: Literal["beginner", "intermediate", "advanced"]
    short_description: str = Field(min_length=10, max_length=320)
    price_naira: int = Field(ge=0, le=999999999)
    access: Literal["free", "paid"]
    image_url: str = Field(default="", max_length=1000)

    @field_validator("image_url")
    @classmethod
    def cover(cls, val):
        if val:
            url = urlsplit(val)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or any(x.isspace() or x == chr(92) for x in val)
            ):
                raise ValueError("Use an HTTPS cover URL without credentials or leave blank.")
        return val

    @model_validator(mode="after")
    def fee(self):
        if (self.price_naira == 0) != (self.access == "free"):
            raise ValueError("Choose free with a zero fee or paid with a positive fee in naira.")
        return self


class PublishRequest(Strict):
    listing: Listing
    preview_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed: bool
    legacy_rechecked: bool = False


class VisibilityRequest(Strict):
    version: int = Field(ge=1)
    action: Literal["withdraw", "relist"]
    reason: str = Field(min_length=3, max_length=500)
    confirmed: bool


def check_approval(d, revision):
    guard(
        d.get("status") == "approved"
        and d.get("approved_revision") == revision
        and d.get("revision") == revision,
        "Only the current administrator-approved revision can be published.",
    )
    guard(
        (d.get("job") or {}).get("status") not in ("running", "queued"),
        "Wait for generation to finish.",
    )
    guard(
        not d.get("storage_manifest"),
        "This package expects a Phase 7A source. A different draft storage format was detected.",
    )
    try:
        state, previous = "draft", 0
        ids = set()
        for event in d["review_events"]:
            guard(isinstance(event["id"], str) and event["id"] and event["id"] not in ids)
            ids.add(event["id"])
            role = "owner" if event["actor_id"] == d["owner_id"] else "admin"
            target = transition(state, event["action"], role, event.get("comment", ""))
            guard(
                event["actor_id"]
                and event["from"] == state
                and event["to"] == target
                and previous < event["revision"] <= revision
            )
            state, previous = target, event["revision"]
        guard(state == "approved" and previous == revision and d["owner_id"] and d["owner_name"].strip())
        if "approval_hash" in d:
            guard(
                d["approval_hash"] == approval_digest(d),
                "The saved course no longer matches its academic approval.",
            )
        outline = CourseOutline.model_validate(d["outline"]).validate_weeks(d["duration_weeks"])
        expected = set()
        for i, mod in enumerate(outline.modules):
            for j, _ in enumerate(mod.lessons):
                key = f"m{i}_l{j}"
                expected.add(key)
                entry = d["lesson_content"][key]
                guard(entry["reviewed"] is True)
                body = LessonContent.model_validate(entry["content"])
                guard(
                    all(
                        getattr(body, field).strip()
                        for field in ("notes", "examples", "exercises", "summary")
                    ),
                    "A lesson has an empty student section.",
                )
        guard(set(d["lesson_content"]) == expected, "Lesson content does not match the approved outline.")
        for a in d["assessments"]:
            scope = a["request"]["module"]
            guard(scope is None or (type(scope) is int and 0 <= scope < len(outline.modules)))
            guard(a["reviewed"] is True)
            Assessment.model_validate(a["assessment"])
        # Use exactly the 7A fingerprint algorithm before deriving publication IDs.
        guard(
            not readiness(d, fingerprint),
            "Some teaching content or assessments require a fresh review.",
        )
        return outline
    except (AttributeError, TypeError, KeyError, IndexError, ValueError, ValidationError):
        raise HTTPException(409, PUBLICATION_ERROR) from None


def student_body(body):
    return "\n\n".join(
        (
            body["notes"].strip(),
            "## Worked examples",
            body["examples"].strip(),
            "## Practice exercises",
            body["exercises"].strip(),
            "## Summary",
            body["summary"].strip(),
        )
    )


def render_release(d, listing):
    """Pure projection reused for preview, transaction and verification."""
    outline = check_approval(d, listing.revision)
    did = d["_id"]
    cid = source_id(did, "course")
    root = re.sub(r"[^a-z0-9]+", "-", outline.title.lower()).strip("-")[:44].strip("-") or "course"
    lessons = []
    for i, module in enumerate(outline.modules):
        mid = store.layout(d)[i]["id"]
        for j, item in enumerate(module.lessons):
            key = f"m{i}_l{j}"
            body = d["lesson_content"][key]["content"]
            row = Lesson(
                id=store.layout(d)[i]["lessons"][j],
                course_id=cid,
                title=item.title,
                description=item.summary,
                duration_minutes=item.minutes,
                order=len(lessons) + 1,
                is_preview=False,
                studio_managed=True,
                module_id=mid,
                module_title=module.title,
                module_number=i + 1,
                start_week=module.start_week,
                end_week=module.end_week,
                lesson_number=j + 1,
                learning_objectives=item.objectives,
                content_text=student_body(body),
            ).to_mongo()
            lessons.append(row)
    course = Course(
        id=cid,
        title=outline.title,
        slug=f'{root}-{cid.replace("-", "")}',
        short_description=listing.short_description,
        full_description=outline.description,
        category=listing.category,
        level=listing.level,
        price=listing.price_naira,
        currency="NGN",
        image_url=listing.image_url or None,
        instructor_id=d["owner_id"],
        instructor_name=d["owner_name"],
        instructor={"name": d["owner_name"]},
        learning_outcomes=outline.outcomes,
        requirements=outline.prerequisites,
        duration=f"{d['duration_weeks']} week" + ("s" if d["duration_weeks"] != 1 else ""),
        duration_minutes=sum(l["duration_minutes"] for l in lessons),
        lesson_count=len(lessons),
        module_count=len(outline.modules),
        is_published=True,
        studio_managed=True,
    ).to_mongo()
    for row in [course, *lessons]:
        row.pop("created_at")
        row.pop("updated_at")
    return course, lessons


def view(doc):
    return {**{k: v for k, v in doc.items() if k != "_id"}, "id": doc["_id"]}


def preview_key(d, listing, course, lessons):
    return digest(
        [
            d["_id"],
            d["revision"],
            d["review_events"][-1]["id"],
            approval_digest(d),
            listing.model_dump(),
            course,
            lessons,
        ]
    )


def status_view(pub):
    return {
        k: pub[k]
        for k in (
            "course_id",
            "revision",
            "title",
            "slug",
            "version",
            "published_at",
            "updated_at",
            "is_published",
            "lesson_count",
            "module_count",
            "price_naira",
        )
    }


async def create_indexes(db):
    await db.ai_publications.create_index("course_id", unique=True, name="oda_release_course")
    await db.ai_publication_events.create_index(
        [("draft_id", 1), ("version", -1)], unique=True, name="oda_release_audit"
    )
    await db.lessons.create_index([("course_id", 1), ("order", 1)], name="oda_course_order")
    # Courses and lessons are created in a single transaction. The immutable ID
    # keys and the draft's CAS make competing publishes converge to one release.


async def source(db, did, actor, session=None):
    d = await store.read(db, {"_id": did}, session=session)
    if not d:
        raise HTTPException(404, "Course draft not found.")
    if d.get("owner_id") == actor.id:
        raise HTTPException(403, "A different administrator must publish this course.")
    owner = await db.users.find_one(
        {"_id": d.get("owner_id")}, {"role": 1, "is_verified": 1, "blocked": 1}, session=session
    )
    guard(
        owner
        and not owner.get("blocked")
        and (
            owner.get("role") == "admin"
            or (owner.get("role") == "instructor" and owner.get("is_verified") is True)
        ),
        "The course owner must have an active instructor or administrator account.",
    )
    return d


async def preview(db, did, actor, listing):
    d = await source(db, did, actor)
    guard(
        not d.get("publication"),
        "This draft already has a publication. Refresh for its current status.",
    )
    course, lessons = render_release(d, listing)
    return {
        "preview_hash": preview_key(d, listing, course, lessons),
        "course": view(course),
        "lessons": [view(item) for item in lessons],
        "legacy_approval": "approval_hash" not in d,
        "publishing_enabled": enabled(),
    }


def check_cache_limit(exc):
    # A large migration may fail at the bulk write or at commit (MongoDB code 388).
    # Never relay a driver message, which can contain private document content.
    if getattr(exc, "code", None) == 388 or (
        isinstance(exc, BulkWriteError)
        and any(error.get("code") == 388 for error in (exc.details or {}).get("writeErrors", []))
    ):
        raise HTTPException(
            503,
            "This transaction exceeded the MongoDB storage engine cache. "
            "Ask an administrator to check database capacity before retrying.",
        ) from None


async def transaction(db, callback):
    try:
        async with await db.client.start_session() as session:
            return await session.with_transaction(
                callback,
                read_concern=ReadConcern("snapshot"),
                write_concern=WriteConcern("majority"),
                read_preference=ReadPreference.PRIMARY,
            )
    except (DuplicateKeyError, BulkWriteError) as exc:
        check_cache_limit(exc)
        # Bulk inserts wrap a duplicate key instead of raising DuplicateKeyError.
        if isinstance(exc, DuplicateKeyError) or any(
            error.get("code") == 11000 for error in (exc.details or {}).get("writeErrors", [])
        ):
            raise HTTPException(409, "A record already exists. Refresh before retrying.") from None
        raise HTTPException(
            503, "Could not confirm the lesson write. Refresh publication status before retrying."
        ) from None
    except PyMongoError as exc:
        check_cache_limit(exc)
        # Retryable commits are handled by Motor. Do not assume an ambiguous
        # commit failed and do not retry outside the transaction.
        raise HTTPException(
            503,
            "MongoDB could not confirm the transaction. Refresh publication status before retrying. A replica set is required.",
        ) from None


def event(pub, actor, action, reason):
    return {
        "_id": source_id(pub["_id"], f"publication-event-{pub['version']}"),
        "draft_id": pub["_id"],
        "course_id": pub["course_id"],
        "version": pub["version"],
        "revision": pub["revision"],
        "actor_id": actor.id,
        "actor_name": actor.name,
        "at": pub["updated_at"],
        "action": action,
        "reason": reason,
        "legacy_rechecked": pub.get("legacy_rechecked", False),
    }


def marked(pub):
    return {k: pub[k] for k in ("course_id", "version", "is_published", "updated_at")}


def require_enabled():
    if not enabled():
        raise HTTPException(
            403, "Publishing is disabled. Set ORBAL_STUDIO_PUBLISHING=true on the backend to enable it."
        )


async def publish(db, did, actor, req):
    require_enabled()
    if not req.confirmed:
        raise HTTPException(422, "Confirm the student preview first.")
    listing = req.listing

    async def commit(s):
        d = await source(db, did, actor, s)
        current = await db.ai_publications.find_one({"_id": did}, session=s)
        if current:
            guard(
                current["preview_hash"] == req.preview_hash
                and current["listing"] == listing.model_dump()
                and current["version"] == 1
                and current["is_published"],
                CONFLICT,
            )
            return status_view(current)
        guard("publication" not in d, CONFLICT)
        guard(
            "approval_hash" in d or req.legacy_rechecked,
            "This earlier approval requires an administrator to recheck the full student preview.",
        )
        course, lessons = render_release(d, listing)
        guard(
            preview_key(d, listing, course, lessons) == req.preview_hash,
            "The source or listing changed since preview. Generate a fresh preview.",
        )
        guard(
            not await db.courses.find_one(
                {"$or": [{"_id": course["_id"]}, {"slug": course["slug"]}]}, {"_id": 1}, session=s
            ),
            "A course already uses this ID or URL. Existing courses are never overwritten.",
        )
        guard(
            not await db.lessons.find_one({"course_id": course["_id"]}, {"_id": 1}, session=s),
            "Unexpected lessons already exist for this course ID.",
        )
        stamp = now()
        pub = {
            "_id": did,
            "course_id": course["_id"],
            "version": 1,
            "revision": listing.revision,
            "title": course["title"],
            "slug": course["slug"],
            "is_published": True,
            "price_naira": listing.price_naira,
            "published_at": stamp,
            "updated_at": stamp,
            "module_count": course["module_count"],
            "lesson_count": len(lessons),
            "preview_hash": req.preview_hash,
            "listing": listing.model_dump(),
            "source_hash": approval_digest(d),
            "content_hash": digest([course, lessons]),
            "approval_event": d["review_events"][-1]["id"],
            "legacy_rechecked": "approval_hash" not in d,
        }
        updated = await db.ai_course_drafts.update_one(
            {
                "_id": did,
                "status": "approved",
                "owner_id": d["owner_id"],
                "revision": listing.revision,
                "approved_revision": listing.revision,
                "publication": {"$exists": False},
                "job.status": {"$nin": ["queued", "running"]},
            },
            {"$set": {"publication": marked(pub)}},
            session=s,
        )
        guard(updated.matched_count == 1, CONFLICT)
        await db.ai_publications.insert_one(pub, session=s)
        for doc in [course, *lessons]:
            doc.update(created_at=stamp, updated_at=stamp)
        await db.courses.insert_one(course, session=s)
        await db.lessons.insert_many(lessons, ordered=True, session=s)
        await db.ai_publication_events.insert_one(event(pub, actor, "publish", ""), session=s)
        return status_view(pub)

    return await transaction(db, commit)


async def verify_release(db, pub, session):
    """Compare the approved source, the recorded release and the actual live rows."""
    d = await store.read(db, {"_id": pub["_id"]}, session=session)
    guard(d and d.get("publication") == marked(pub), CONFLICT)
    count = await db.ai_publication_events.count_documents(
        {
            "draft_id": pub["_id"],
            "course_id": pub["course_id"],
            "revision": pub["revision"],
            "version": {"$gte": 1, "$lte": pub["version"]},
        },
        session=session,
    )
    guard(count == pub["version"], "The publication audit history is incomplete.")
    try:
        listing = Listing.model_validate(pub["listing"])
    except (KeyError, ValidationError):
        raise HTTPException(409, "Stored listing is incomplete or invalid.") from None
    course, lessons = render_release(d, listing)
    guard(
        preview_key(d, listing, course, lessons) == pub["preview_hash"]
        and pub["title"] == course["title"]
        and pub["slug"] == course["slug"]
        and pub["course_id"] == course["_id"]
        and pub["price_naira"] == listing.price_naira
        and pub["revision"] == listing.revision
        and pub["lesson_count"] == len(lessons)
        and pub["module_count"] == course["module_count"],
        "Stored publication metadata differs from the original preview.",
    )
    guard(
        pub["approval_event"] == d["review_events"][-1]["id"]
        and approval_digest(d) == pub["source_hash"]
        and digest([course, lessons]) == pub["content_hash"],
        "The approved source no longer matches the release.",
    )
    row = await db.courses.find_one({"_id": pub["course_id"]}, session=session)
    guard(
        row and row.get("is_published") is pub["is_published"],
        "The live course is missing or its visibility changed.",
    )
    actual = (
        await db.lessons.find({"course_id": pub["course_id"]}, session=session)
        .sort("order", 1)
        .to_list(len(lessons) + 1)
    )
    for doc in [row, *actual]:
        doc.pop("created_at", None)
        doc.pop("updated_at", None)
    row["enrollment_count"] = 0
    row["is_published"] = True
    guard(
        digest([row, actual]) == pub["content_hash"],
        "Live content differs from the approved release. Check the stored course and lessons.",
    )
    return True


async def visibility(db, did, actor, req):
    if not req.confirmed:
        raise HTTPException(422, "Confirm the visibility change.")
    desired = req.action == "relist"
    if desired:
        require_enabled()

    async def commit(s):
        pub = await db.ai_publications.find_one({"_id": did}, session=s)
        if not pub:
            raise HTTPException(404, "Publication not found.")
        guard(pub["version"] == req.version and pub["is_published"] != desired, CONFLICT)
        if desired:
            await source(db, did, actor, s)
            await verify_release(db, pub, s)
        stamp = now()
        changed = await db.courses.update_one(
            {"_id": pub["course_id"], "studio_managed": True, "is_published": not desired},
            {"$set": {"is_published": desired, "updated_at": stamp}},
            session=s,
        )
        guard(changed.matched_count, CONFLICT)
        pub.update(is_published=desired, updated_at=stamp, version=req.version + 1)
        result = await db.ai_publications.replace_one(
            {"_id": did, "version": req.version}, pub, session=s
        )
        guard(result.matched_count, CONFLICT)
        result = await db.ai_course_drafts.update_one(
            {"_id": did, "publication.version": req.version, "publication.course_id": pub["course_id"]},
            {"$set": {"publication": marked(pub)}},
            session=s,
        )
        guard(result.matched_count, CONFLICT)
        await db.ai_publication_events.insert_one(event(pub, actor, req.action, req.reason), session=s)
        return status_view(pub)

    return await transaction(db, commit)
