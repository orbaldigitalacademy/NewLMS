"""Admin router - dashboard stats, user/payment/contact management.

Implements every `/admin/*` endpoint referenced in the frontend `api.js`.
"""
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import List, Literal, Optional
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
import re

from auth import require_admin
from database import db
from models.course import Course
from models.enrollment import AdminEnrollRequest
from models.enrollment import Enrollment
from models.payment import Payment, PaymentReviewRequest
from models.testimonial import Testimonial
from models.user import (AdminCreateUser, User, UserPublic, UserRole,)
from routers.enrollments import _create_enrollment
from services import account_activation as activation
from pydantic import BaseModel


router = APIRouter(prefix="/admin", tags=["admin"])


def _hidden_for_enrollment(course: dict) -> bool:
    """Keep the Studio visibility rule even on a standalone LMS sharing course data."""
    if find_spec("services.ai_catalogue") is not None:
        from services.ai_catalogue import studio_hidden

        return studio_hidden(course)
    return bool(course.get("studio_managed") and course.get("is_published") is not True)
