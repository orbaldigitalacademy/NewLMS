from typing import Optional, List
from pydantic import BaseModel, Field
from .base import BaseDocument

class ReorderItem(BaseModel):
    lesson_id: str
    order: int = Field(..., ge=0)

class LessonResource(BaseModel):
    name: str
    url: str
    type: str = "pdf"  # pdf, link, file


class Lesson(BaseDocument):
    studio_managed: bool = False
    module_id: Optional[str] = None
    module_title: Optional[str] = None
    module_number: Optional[int] = None
    lesson_number: Optional[int] = None
    start_week: Optional[int] = None
    end_week: Optional[int] = None
    learning_objectives: List[str] = Field(default_factory=list)
    course_id: str
    title: str
    description: Optional[str] = None
    order: int = 0
    content_text: Optional[str] = None  # rich text or markdown
    video_url: Optional[str] = None
    video_public_id: Optional[str] = None
    duration_minutes: int = 0
    resources: List[LessonResource] = Field(default_factory=list)
    is_preview: bool = False


class LessonCreate(BaseModel):
    course_id: str
    title: str
    description: Optional[str] = None
    order: int = 0
    content_text: Optional[str] = None
    video_url: Optional[str] = None
    video_public_id: Optional[str] = None
    duration_minutes: int = 0
    resources: List[LessonResource] = Field(default_factory=list)
    is_preview: bool = False


class LessonUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    order: Optional[int] = None
    content_text: Optional[str] = None
    video_url: Optional[str] = None
    video_public_id: Optional[str] = None
    duration_minutes: Optional[int] = None
    resources: Optional[List[LessonResource]] = None
    is_preview: Optional[bool] = None
