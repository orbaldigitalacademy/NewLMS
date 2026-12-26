"""Orbal LMS live classes. Authentication and invitation mail are handled by separate routers."""

import uuid
from datetime import datetime, timezone, timedelta

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException

from auth import get_current_user
from database import db
from models.live_classes import LiveClassStatus

router = APIRouter(
    prefix="/live-classes",
    tags=["live-classes"],
)


def _utc(value):
    date = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if not isinstance(date, datetime):
        raise ValueError("Expected an ISO timestamp")
    return date if date.tzinfo is not None else date.replace(tzinfo=timezone.utc)


def _end_time(row):
    if row.get("end_time"):
        return row["end_time"]
    # Some old schedules only have a start and a duration.
    return (_utc(row["start_time"]) + timedelta(minutes=int(row["duration_minutes"]))).isoformat()


def get_live_class_status(start_time, end_time):
    now = datetime.now(timezone.utc)
    start_time = _utc(start_time)
    end_time = _utc(end_time)
    if start_time <= now <= end_time:
        return LiveClassStatus.LIVE

    if now > end_time:
        return LiveClassStatus.COMPLETED

    return LiveClassStatus.SCHEDULED


def require_instructor_or_admin(user):
    role = user.role

    if role not in ["admin", "instructor"]:
        raise HTTPException(status_code=403, detail="Permission denied")


async def instructor_course_scope(user, course_id):
    if user.role == "instructor":
        if not user.is_verified:
            raise HTTPException(403, "Verify your instructor email first")
        if not isinstance(course_id, str) or not await db.courses.find_one(
            {"_id": course_id, "instructor_id": user.id}, {"_id": 1}
        ):
            raise HTTPException(403, "Course is not assigned to you")


async def _read_access(user, course_id):
    if user.role == "admin":
        return
    if user.role == "instructor":
        return await instructor_course_scope(user, course_id)
    if not isinstance(course_id, str) or not await db.enrollments.find_one(
        {"user_id": user.id, "course_id": course_id, "access_granted": True}, {"_id": 1}
    ):
        raise HTTPException(403, "Course access has not been granted")


async def _class_record(class_id, user, *, manage=False):
    if manage:
        require_instructor_or_admin(user)
    # The original LMS returned a public UUID in id and generated a separate MongoDB _id.
    # Prefer that public key. Older documents may only have a string or BSON _id.
    row = await db.live_classes.find_one({"id": class_id})
    if row is None:
        row = await db.live_classes.find_one({"_id": class_id})
    if row is None and ObjectId.is_valid(class_id):
        row = await db.live_classes.find_one({"_id": ObjectId(class_id)})
    if row is None or row.get("deleted") is True:
        raise HTTPException(404, "Class not found")
    await _read_access(user, row.get("course_id"))
    return row


def _public_class(row):
    data = {k: v for k, v in row.items() if k != "_id"}
    data["id"] = str(row.get("id") or row["_id"])
    data["end_time"] = _end_time(row)
    data["status"] = get_live_class_status(row["start_time"], data["end_time"])
    return data


def _active_key(row):
    return {"_id": row["_id"], "course_id": row.get("course_id"), "deleted": {"$ne": True}}


async def _class_list(scope):
    rows = (
        await db.live_classes.find({**scope, "deleted": {"$ne": True}})
        .sort("start_time", 1)
        .to_list(length=100)
    )
    return [_public_class(row) for row in rows]


@router.post("")
async def create_live_class(payload: dict, current_user=Depends(get_current_user)):

    require_instructor_or_admin(current_user)

    title = payload.get("title")
    course_id = payload.get("course_id")
    start_time = payload.get("start_time")
    meeting_url = payload.get("meeting_url", "")
    duration_minutes = payload.get("duration_minutes", 60)

    if not isinstance(title, str) or not title.strip():
        raise HTTPException(status_code=400, detail="Title is required")

    if not isinstance(course_id, str) or not course_id.strip():
        raise HTTPException(status_code=400, detail="Course ID is required")

    if not start_time:
        raise HTTPException(status_code=400, detail="Start time is required")

    meeting_url = meeting_url.strip() if isinstance(meeting_url, str) else ""

    if not (meeting_url.startswith("http://") or meeting_url.startswith("https://")):
        raise HTTPException(status_code=400, detail="meeting_url must start with http:// or https://")

    try:
        duration_minutes = int(duration_minutes)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(status_code=400, detail="Duration must be a valid number")

    if duration_minutes <= 0:
        raise HTTPException(status_code=400, detail="Duration must be greater than 0")

    try:
        start_datetime = _utc(start_time)
    except (AttributeError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid start_time format")

    if start_datetime < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="start_time cannot be in the past")

    course = await db.courses.find_one({"_id": course_id}, {"_id": 1})
    if not course:
        raise HTTPException(status_code=404, detail=f"Course not found: {course_id}")

    await instructor_course_scope(current_user, course_id)

    try:
        end_datetime = start_datetime + timedelta(minutes=duration_minutes)
    except OverflowError:
        raise HTTPException(400, "Invalid duration") from None

    live_class = {
        "id": str(uuid.uuid4()),
        "title": title,
        "description": payload.get("description", ""),
        "course_id": course_id,
        "meeting_url": meeting_url,
        "room_name": payload.get("room_name", ""),
        "start_time": start_datetime.isoformat(),
        "end_time": end_datetime.isoformat(),
        "duration_minutes": duration_minutes,
        "recording_url": "",
        "recording_available": False,
        "created_by": current_user.id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "deleted": False,
    }

    live_class["status"] = get_live_class_status(live_class["start_time"], live_class["end_time"])

    # Align Mongo and public identifiers for new rows. Earlier classes keep both original IDs.
    live_class["_id"] = live_class["id"]
    await db.live_classes.insert_one(live_class)

    return {
        "message": "Live class created",
        "id": live_class["id"],
        "status": live_class["status"],
        "start_time": live_class["start_time"],
        "end_time": live_class["end_time"],
    }


@router.put("/{class_id}")
async def update_live_class(class_id: str, payload: dict, current_user=Depends(get_current_user)):
    existing = await _class_record(class_id, current_user, manage=True)
    allowed = {
        "title",
        "description",
        "meeting_url",
        "room_name",
        "start_time",
        "end_time",
        "duration_minutes",
    }
    if current_user.role == "admin":
        allowed.update({"course_id", "recording_url", "recording_available", "status"})
    if set(payload) - allowed:
        raise HTTPException(400, "Unsupported live class update fields")
    if "course_id" in payload and (
        not isinstance(payload["course_id"], str)
        or not await db.courses.find_one({"_id": payload["course_id"]}, {"_id": 1})
    ):
        raise HTTPException(404, "Course not found")
    if "meeting_url" in payload and (
        not isinstance(payload["meeting_url"], str)
        or not payload["meeting_url"].startswith(("https://", "http://"))
    ):
        raise HTTPException(400, "Invalid meeting URL")

    payload["updated_at"] = datetime.now(timezone.utc).isoformat()

    start_time = payload.get("start_time", existing.get("start_time"))
    try:
        end_time = _end_time({**existing, **payload})
        if "duration_minutes" in payload:
            payload["duration_minutes"] = int(payload["duration_minutes"])
            if payload["duration_minutes"] <= 0:
                raise ValueError
        if "end_time" not in payload and ("start_time" in payload or "duration_minutes" in payload):
            minutes = int(payload.get("duration_minutes", existing.get("duration_minutes", 60)))
            end_time = payload["end_time"] = (_utc(start_time) + timedelta(minutes=minutes)).isoformat()
        duration = (_utc(end_time) - _utc(start_time)).total_seconds()
        if duration <= 0:
            raise ValueError
        if "end_time" in payload:
            payload["duration_minutes"] = max(1, round(duration / 60))
        payload["status"] = get_live_class_status(start_time, end_time)
    except (TypeError, AttributeError, ValueError, OverflowError):
        raise HTTPException(400, "Invalid class time or duration") from None

    result = await db.live_classes.update_one(_active_key(existing), {"$set": payload})
    if not result.matched_count:
        raise HTTPException(404, "Class not found")
    return {"message": "Live class updated"}


@router.delete("/{class_id}")
async def delete_live_class(class_id: str, current_user=Depends(get_current_user)):
    existing = await _class_record(class_id, current_user, manage=True)
    result = await db.live_classes.update_one(
        _active_key(existing),
        {"$set": {"deleted": True, "deleted_at": datetime.now(timezone.utc).isoformat()}},
    )

    if result.modified_count == 0:
        raise HTTPException(status_code=404, detail="Class not found")

    return {"message": "Live class deleted"}


@router.get("/course/{course_id}")
async def get_course_live_classes(course_id: str, current_user=Depends(get_current_user)):
    await _read_access(current_user, course_id)
    return await _class_list({"course_id": course_id})


@router.get("")
async def get_upcoming_live_classes(current_user=Depends(get_current_user)):
    if current_user.role == "admin":
        return await _class_list({})
    if current_user.role == "instructor":
        if not current_user.is_verified:
            raise HTTPException(403, "Verify your instructor email first")
        course_ids = await db.courses.distinct("_id", {"instructor_id": current_user.id})
    else:
        course_ids = await db.enrollments.distinct(
            "course_id", {"user_id": current_user.id, "access_granted": True}
        )
    return await _class_list({"course_id": {"$in": [c for c in course_ids if isinstance(c, str)]}})


@router.get("/{class_id}")
async def get_live_class(class_id: str, current_user=Depends(get_current_user)):
    return _public_class(await _class_record(class_id, current_user))


@router.post("/{class_id}/join")
async def join_live_class(class_id: str, current_user=Depends(get_current_user)):
    live_class = await _class_record(class_id, current_user)
    # The student check already ran in _read_access. Staff joining as learners also need access.
    if current_user.role in ("admin", "instructor") and not await db.enrollments.find_one(
        {"user_id": current_user.id, "course_id": live_class["course_id"], "access_granted": True},
        {"_id": 1},
    ):
        raise HTTPException(status_code=403, detail="No access")

    status = get_live_class_status(live_class["start_time"], _end_time(live_class))

    if status != LiveClassStatus.LIVE:
        raise HTTPException(status_code=400, detail="Class is not live")

    existing_attendance = await db.attendance.find_one(
        {"class_id": class_id, "user_id": current_user.id, "left_at": {"$exists": False}}
    )

    if not existing_attendance:
        await db.attendance.insert_one(
            {
                "_id": str(uuid.uuid4()),
                "class_id": class_id,
                "user_id": current_user.id,
                "joined_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    return {"meeting_url": live_class["meeting_url"], "status": status}


@router.post("/{class_id}/leave")
async def leave_live_class(class_id: str, current_user=Depends(get_current_user)):
    attendance = await db.attendance.find_one(
        {"class_id": class_id, "user_id": current_user.id, "left_at": {"$exists": False}}
    )

    if not attendance:
        raise HTTPException(status_code=404, detail="Attendance record not found")

    leave_time = datetime.now(timezone.utc)

    join_time = _utc(attendance["joined_at"])

    duration = (leave_time - join_time).total_seconds() / 60

    changed = await db.attendance.update_one(
        {"_id": attendance["_id"], "user_id": current_user.id, "left_at": {"$exists": False}},
        {"$set": {"left_at": leave_time.isoformat(), "duration_minutes": round(duration, 2)}},
    )

    if not changed.matched_count:
        raise HTTPException(404, "Attendance record not found")
    return {"message": "Attendance updated", "duration_minutes": round(duration, 2)}


@router.get("/{class_id}/attendance")
async def get_attendance(class_id: str, current_user=Depends(get_current_user)):
    await _class_record(class_id, current_user, manage=True)

    records = await db.attendance.find({"class_id": class_id}, {"_id": 0}).to_list(length=1000)

    return records


@router.put("/{class_id}/recording")
async def add_recording(class_id: str, payload: dict, current_user=Depends(get_current_user)):
    existing = await _class_record(class_id, current_user, manage=True)

    recording_url = payload.get("recording_url")

    if not isinstance(recording_url, str) or not recording_url.strip():
        raise HTTPException(status_code=400, detail="Recording URL required")

    result = await db.live_classes.update_one(
        _active_key(existing), {"$set": {"recording_url": recording_url, "recording_available": True}}
    )

    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Class not found")

    return {"message": "Recording added"}
