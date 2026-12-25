"""Visibility and access policies shared by course, lesson and enrolment routes."""

from fastapi import HTTPException


def studio_hidden(course):
    return bool(course and course.get("studio_managed") and course.get("is_published") is not True)


async def granted(db, user, course_id):
    if not user:
        return False
    if user.role == "admin":
        return True
    return bool(
        await db.enrollments.find_one(
            {"course_id": course_id, "user_id": user.id, "access_granted": True}, {"_id": 1}
        )
    )


async def assert_visible(db, course, user):
    if not course or (studio_hidden(course) and not await granted(db, user, course["_id"])):
        raise HTTPException(404, "Course not found")


def assert_manual(doc):
    if doc and doc.get("studio_managed"):
        raise HTTPException(
            409,
            "This release is managed in AI Course Studio. Its approved content cannot be edited here.",
        )
