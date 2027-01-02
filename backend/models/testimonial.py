"""A testimonial holds its own consented, public snapshot of the LMS identity."""

from datetime import datetime
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .base import BaseDocument

Visibility = Literal["short", "full", "private"]
ReviewStatus = Literal["pending", "approved", "rejected", "withdrawn"]


class Testimonial(BaseDocument):
    user_id: Optional[str] = None
    user_name: str
    avatar_url: Optional[str] = None
    content: str
    video_url: Optional[str] = None
    rating: int = Field(default=5, ge=1, le=5)
    is_approved: bool = False
    is_featured: bool = False
    status: ReviewStatus = "pending"
    course_id: Optional[str] = None
    course_title: Optional[str] = None
    verified_enrollment: bool = False
    name_visibility: Optional[Visibility] = None
    consented_at: Optional[datetime] = None
    revision: int = 0

    @model_validator(mode="before")
    @classmethod
    def legacy_status(cls, v):
        if isinstance(v, dict) and not v.get("status"):
            v = {**v, "status": "approved" if v.get("is_approved") else "pending"}
        return v


class TestimonialCreate(BaseModel):
    # Browser submissions cannot set an author's ID, avatar, course label or status.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=1800)
    rating: int = Field(strict=True, ge=1, le=5)
    video_url: Optional[str] = Field(default=None, max_length=1500)
    name_visibility: Visibility = "short"
    show_photo: bool = Field(default=False, strict=True)
    course_id: Optional[str] = Field(default=None, max_length=200)
    consent: bool = Field(strict=True)
    profile_version: str = Field(pattern=r"^[0-9a-f]{64}$")


class TestimonialUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Keep the original boolean PATCH interface for existing admin clients.
    is_approved: Optional[bool] = None
    is_featured: Optional[bool] = None
    status: Optional[Literal["pending", "approved", "rejected"]] = None
    revision: Optional[int] = Field(default=None, ge=0)
