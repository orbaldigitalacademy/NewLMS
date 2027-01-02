"""Public stories, LMS-backed submission, withdrawal and administrator review."""

import hashlib
import json
from datetime import datetime, timezone
from math import ceil
import re
from typing import Literal, Optional
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pymongo import ReturnDocument

from auth import get_current_user, require_admin
from database import db
from models.testimonial import (
    ReviewStatus,
    Testimonial,
    TestimonialCreate,
    TestimonialUpdate,
)
from models.user import User

router = APIRouter(prefix="/testimonials", tags=["testimonials"])
VISIBLE = {"is_approved": True, "status": {"$in": [None, "approved"]}}
SAFE_FIELDS = {
    "user_name",
    "avatar_url",
    "rating",
    "content",
    "video_url",
    "created_at",
    "is_featured",
    "is_approved",
    "course_title",
    "verified_enrollment",
}
PROJECT = {k: 1 for k in SAFE_FIELDS}
STATS = [
    {"$match": VISIBLE},
    {"$group": {"_id": "$rating", "count": {"$sum": 1}}},
]


def utcnow():
    return datetime.now(timezone.utc)


def rating_summary(rows):
    counts = {str(i): 0 for i in range(1, 6)}
    for row in rows:
        if str(row["_id"]) in counts:
            counts[str(row["_id"])] = row["count"]
    n = sum(counts.values())
    points = sum(int(k) * v for k, v in counts.items())
    return {
        "total": n,
        "average_rating": round(points / n, 1) if n else 0,
        "counts": counts,
    }


def image_url(raw):
    if not isinstance(raw, str) or "\\" in raw or any(ord(c) < 32 for c in raw):
        return None
    if raw.startswith("/images/") and ".." not in raw:
        return raw
    try:
        parts = urlsplit(raw)
        if (
            parts.scheme == "https"
            and parts.hostname
            and not parts.username
            and not parts.password
        ):
            return raw
    except ValueError:
        pass
    return None


def video_url(raw):
    if (
        not isinstance(raw, str)
        or not raw
        or "\\" in raw
        or any(ord(c) < 32 for c in raw)
    ):
        return None
    try:
        u = urlsplit(raw.strip())
        if (
            u.scheme != "https"
            or not u.hostname
            or u.username
            or u.password
            or u.port not in (None, 443)
        ):
            return None
        name = u.hostname.lower()
        bits = u.path.strip("/").split("/")
        if name in {"youtu.be", "www.youtu.be"}:
            code = bits[0]
        elif name in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "www.youtube-nocookie.com",
        }:
            if bits[0] in ("shorts", "embed", "live") and len(bits) > 1:
                code = bits[1]
            else:
                code = parse_qs(u.query).get("v", [""])[0]
        elif u.path.lower().endswith((".mp4", ".webm")):
            return raw.strip()
        else:
            return None
        if re.fullmatch("[a-zA-Z0-9_-]{11}", code):
            return "https://www.youtube.com/watch?v=" + code
    except ValueError:
        pass
    return None


def public_story(doc):
    item = {k: doc.get(k) for k in SAFE_FIELDS}
    item.update(
        id=str(doc["_id"]),
        avatar_url=image_url(doc.get("avatar_url")),
        video_url=video_url(doc.get("video_url")),
        verified_enrollment=bool(
            doc.get("verified_enrollment") and doc.get("course_title")
        ),
    )
    return item


def private_story(doc):
    story = Testimonial.from_mongo(doc)
    return dict(public_story(doc), status=story.status, revision=story.revision)


@router.get("")
async def list_testimonials(
    response: Response,
    page: int = Query(1, ge=1, le=100000),
    limit: int = Query(6, ge=1, le=100),
    overview: bool = False,
    rating: Optional[int] = Query(None, ge=1, le=5),
    course: Optional[str] = Query(None, max_length=400),
    q: str = Query("", max_length=90),
    videos: bool = False,
    order: Literal["featured", "new", "high", "low"] = "new",
):
    response.headers["Cache-Control"] = "no-store"
    query = dict(VISIBLE)
    if rating:
        query["rating"] = rating
    if course:
        query["course_title"] = course
    if videos:
        query["video_url"] = {"$type": "string", "$ne": ""}
    if q.strip():
        value = {"$regex": re.escape(q.strip()), "$options": "i"}
        query["$or"] = [
            {key: value} for key in ("user_name", "content", "course_title")
        ]
    sort = [("created_at", -1), ("_id", -1)]
    if order == "featured":
        sort.insert(0, ("is_featured", -1))
    elif order != "new":
        sort.insert(0, ("rating", -1 if order == "high" else 1))
    total = await db.testimonials.count_documents(query)
    docs = (
        await db.testimonials.find(query, PROJECT)
        .sort(sort)
        .skip((page - 1) * limit)
        .limit(limit)
        .to_list(limit)
    )
    result = {
        "data": [public_story(d) for d in docs],
        "page": page,
        "pages": max(1, ceil(total / limit)),
        "total": total,
    }
    if overview:
        # Always calculate across every approved document, even for filtered pages.
        result["summary"] = rating_summary(
            await db.testimonials.aggregate(STATS).to_list(10)
        )
        result["courses"] = sorted(
            x
            for x in await db.testimonials.distinct("course_title", VISIBLE)
            if isinstance(x, str) and x
        )
        result["has_videos"] = bool(
            await db.testimonials.find_one(
                {**VISIBLE, "video_url": {"$type": "string", "$ne": ""}}, {"_id": 1}
            )
        )
    return result


@router.get("/average-rating")
async def average_rating():
    return {
        "average_rating": rating_summary(
            await db.testimonials.aggregate(STATS).to_list(10)
        )["average_rating"]
    }


async def author_options(user):
    # Show a public label only if it is based on a confirmed LMS enrolment.
    ids = await db.enrollments.distinct(
        "course_id",
        {"user_id": user.id, "access_granted": True, "payment_status": "approved"},
    )
    courses = [
        {"id": str(d["_id"]), "title": d["title"]}
        async for d in db.courses.find({"_id": {"$in": ids}}, {"title": 1}).sort(
            "title", 1
        )
        if d.get("title")
    ]
    parts = user.name.split()
    full = " ".join(parts)
    if not full or "@" in full or re.search(r"\d{5}", full):
        full = "Orbal student"
        parts = full.split()
    names = {
        "short": parts[0] + (" " + parts[-1][:1] + "." if len(parts) > 1 else ""),
        "full": full,
        "private": "Orbal student",
    }
    data = {
        "names": names,
        "avatar_url": image_url(user.avatar_url),
        "courses": courses,
    }
    encoded = json.dumps(
        [str(user.id), data], sort_keys=True, ensure_ascii=False
    ).encode("utf8")
    return dict(data, profile_version=hashlib.sha256(encoded).hexdigest())


@router.get("/me")
async def my_testimonials(response: Response, user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    own = (
        await db.testimonials.find({"user_id": user.id, "status": {"$ne": "withdrawn"}})
        .sort("created_at", -1)
        .to_list(None)
    )
    return {**await author_options(user), "stories": [private_story(d) for d in own]}


@router.post("", status_code=201)
async def create_testimonial(
    data: TestimonialCreate, user: User = Depends(get_current_user)
):
    if not data.consent:
        raise HTTPException(422, "Please agree to share the preview before submitting.")
    options = await author_options(user)
    if options["profile_version"] != data.profile_version:
        raise HTTPException(
            409,
            "Your profile or courses changed. Review the updated preview before submitting.",
        )
    title = next(
        (c["title"] for c in options["courses"] if data.course_id == c["id"]), None
    )
    if data.course_id and not title:
        raise HTTPException(403, "Choose a course from your confirmed enrolments.")
    url = video_url(data.video_url)
    if data.video_url and not url:
        raise HTTPException(
            422, "Use an HTTPS YouTube link or a direct HTTPS MP4 or WebM video."
        )
    doc = Testimonial(
        user_id=user.id,
        user_name=options["names"][data.name_visibility],
        avatar_url=(
            options["avatar_url"]
            if data.show_photo and data.name_visibility != "private"
            else None
        ),
        course_id=data.course_id or None,
        course_title=title,
        verified_enrollment=bool(title),
        consented_at=utcnow(),
        name_visibility=data.name_visibility,
        content=data.content,
        rating=data.rating,
        video_url=url,
        is_approved=False,
        status="pending",
    ).to_mongo()
    await db.testimonials.insert_one(doc)
    return private_story(doc)


@router.post("/{testimonial_id}/withdraw")
async def withdraw(testimonial_id: str, user: User = Depends(get_current_user)):
    now = utcnow().isoformat()
    # Unpublish atomically. A stale approval cannot restore a withdrawn story.
    result = await db.testimonials.update_one(
        {"_id": testimonial_id, "user_id": user.id, "status": {"$ne": "withdrawn"}},
        {
            "$set": {
                "is_approved": False,
                "is_featured": False,
                "status": "withdrawn",
                "updated_at": now,
                "withdrawn_at": now,
            },
            "$inc": {"revision": 1},
        },
    )
    if not result.matched_count:
        raise HTTPException(404, "Story not found.")
    return {"status": "withdrawn"}


@router.get("/admin")
async def admin_list_testimonials(
    response: Response,
    is_approved: Optional[bool] = None,
    status: Optional[ReviewStatus] = None,
    user: User = Depends(require_admin),
):
    response.headers["Cache-Control"] = "private, no-store"
    query = {}
    if status == "approved":
        query.update(VISIBLE)
    elif status == "pending":
        query.update(
            {"status": {"$in": [None, "pending"]}, "is_approved": {"$ne": True}}
        )
    elif status:
        query["status"] = status
    if is_approved is not None:
        query = {"$and": [query, {"is_approved": is_approved}]}
    return [
        private_story(d)
        async for d in db.testimonials.find(query).sort("created_at", -1).limit(1000)
    ]


@router.patch("/{testimonial_id}")
async def update_testimonial(
    testimonial_id: str, data: TestimonialUpdate, user: User = Depends(require_admin)
):
    doc = await db.testimonials.find_one({"_id": testimonial_id})
    if not doc:
        raise HTTPException(404, "Story not found.")
    item = Testimonial.from_mongo(doc)
    if item.status == "withdrawn" or (
        data.revision is not None and item.revision != data.revision
    ):
        raise HTTPException(409, "Story changed. Refresh the review list.")
    state = data.status or item.status
    if data.is_approved is not None:
        if data.status and (data.status == "approved") != data.is_approved:
            raise HTTPException(422, "Choose one approval decision.")
        state = "approved" if data.is_approved else "pending"
    if data.is_featured and state != "approved":
        raise HTTPException(409, "Approve a testimonial before featuring it.")
    featured = bool(item.is_featured if data.is_featured is None else data.is_featured)
    expected = {
        "_id": testimonial_id,
        "status": {"$ne": "withdrawn"},
        "revision": item.revision if item.revision else {"$in": [0, None]},
    }
    updated = await db.testimonials.find_one_and_update(
        expected,
        {
            "$set": {
                "is_approved": state == "approved",
                "status": state,
                "is_featured": featured and state == "approved",
                "reviewed_by": user.id,
                "updated_at": utcnow().isoformat(),
            },
            "$inc": {"revision": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "Story changed. Refresh the review list.")
    return private_story(updated)


@router.delete("/{testimonial_id}", status_code=204)
async def delete_testimonial(testimonial_id: str, user: User = Depends(require_admin)):
    if not (await db.testimonials.delete_one({"_id": testimonial_id})).deleted_count:
        raise HTTPException(404, "Story not found.")
