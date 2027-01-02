"""Private, self-service LMS profile. Alumni listings have their own storage."""

import re

from cloudinary.uploader import upload as cloudinary_upload
from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pymongo import ReturnDocument

from auth import get_current_user
from database import db
from models.user import User, UserPublic

router = APIRouter(prefix="/profile", tags=["profile"])


class MyProfile(UserPublic):
    # These fields belong only in the account owner's profile response.
    phone_number: str | None = None
    city: str | None = None
    country: str | None = None


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bio: str | None = None
    phone_number: str | None = Field(default=None, max_length=30)
    city: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)

    @field_validator("phone_number")
    @classmethod
    def clean_phone(cls, value):
        if value is None or not value.strip():
            return None
        # Keep leading zeroes and a leading international +. Do not infer a country.
        number = re.sub(r"[ ().\-]", "", value.strip())
        if not re.fullmatch(r"(?:\+[1-9][0-9]{6,14}|[0-9]{7,15})", number):
            raise ValueError("Enter 7 to 15 digits with an optional leading +.")
        return number

    @field_validator("city", "country")
    @classmethod
    def clean_place(cls, value):
        if value is None or not value.strip():
            return None
        value = value.strip()
        if not value.isprintable() or not any(c.isalpha() for c in value):
            raise ValueError("Enter a place name on one line.")
        return value


# The shared auth model ignores private fields. Read them explicitly here only.
_PROFILE_FIELDS = ("phone_number", "city", "country", "bio", "avatar_url")
_PROJECTION = {field: 1 for field in _PROFILE_FIELDS}


async def _profile(user: User, response: Response, changes=None) -> MyProfile:
    match = {"_id": user.id, "blocked": {"$ne": True}}
    if changes:
        # A missing key is unchanged. A cleared field is removed from MongoDB.
        update = {}
        for field, value in changes.items():
            if value is None or value == "":
                update.setdefault("$unset", {})[field] = ""
            else:
                update.setdefault("$set", {})[field] = value
        doc = await db.users.find_one_and_update(
            match, update, projection=_PROJECTION, return_document=ReturnDocument.AFTER
        )
    else:
        doc = await db.users.find_one(match, _PROJECTION)

    if doc is None:
        raise HTTPException(status_code=404, detail="Profile unavailable.")
    response.headers["Cache-Control"] = "private, no-store"
    result = user.model_dump(include=set(UserPublic.model_fields))
    result.update({field: doc.get(field) for field in _PROFILE_FIELDS})
    return MyProfile(**result)


@router.get("/me", response_model=MyProfile)
async def get_my_profile(response: Response, user: User = Depends(get_current_user)):
    return await _profile(user, response)


@router.put("/me", response_model=MyProfile)
async def update_my_profile(
    response: Response,
    payload: ProfileUpdate | None = None,
    bio: str | None = None,
    user: User = Depends(get_current_user),
):
    changes = payload.model_dump(exclude_unset=True) if payload else {}
    # Older clients send only ?bio=... . Contact information goes in JSON.
    if bio is not None and "bio" not in changes:
        changes["bio"] = bio
    return await _profile(user, response, changes)


@router.post("/avatar", response_model=MyProfile)
async def upload_avatar(
    response: Response,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
):
    if file.content_type not in {"image/jpeg", "image/png", "image/webp", "image/jpg"}:
        raise HTTPException(
            status_code=400, detail="Only JPG, PNG and WebP images are allowed."
        )

    try:
        result = await run_in_threadpool(
            cloudinary_upload,
            file.file,
            folder="orbal-academy/avatars",
            resource_type="image",
        )
        avatar_url = result.get("secure_url")
        if not isinstance(avatar_url, str) or not avatar_url.startswith("https://"):
            raise ValueError("Missing secure image URL")
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="Could not upload your photo. Please try again."
        ) from exc

    return await _profile(user, response, {"avatar_url": avatar_url})
