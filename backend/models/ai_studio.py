"""Phase 1 private course planning and policy schemas."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

class InstructorCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    password: str = Field(min_length=12, max_length=72)

    @model_validator(mode="after")
    def bcrypt_limit(self):
        if len(self.password.encode("utf-8")) > 72:
            raise ValueError("Password must be at most 72 UTF-8 bytes")
        return self

class InstructorPolicy(StrictModel):
    generation_allowed: bool = True
    monthly_generation_limit: int = Field(default=10, ge=0, le=1000)

class Assignment(StrictModel):
    instructor_id: str | None = Field(default=None, max_length=100)

class DraftInput(StrictModel):
    title: str = Field(min_length=2, max_length=200)
    source_type: Literal["topic", "syllabus"] = "topic"
    syllabus: str = Field(default="", max_length=50000)
    audience: str = Field(default="", max_length=500)
    level: Literal["beginner", "intermediate", "advanced", "mixed", "postgraduate"] = "beginner"
    duration_weeks: int = Field(default=12, ge=1, le=52)
    approach: Literal["theory_practical", "project_based", "theory", "practical"] = "theory_practical"
    depth: Literal["concise", "standard", "comprehensive", "academic"] = "comprehensive"
    outputs: list[Literal["lecture_notes", "worked_examples", "quizzes", "assignments", "capstone", "teaching_guide", "slides", "datasets"]] = Field(default_factory=lambda: ["lecture_notes", "worked_examples", "quizzes"], max_length=8)

    @model_validator(mode="after")
    def check_source(self):
        if self.source_type == "syllabus" and not self.syllabus:
            raise ValueError("Paste a syllabus before saving")
        if self.source_type == "topic" and self.syllabus:
            raise ValueError("Syllabus must be empty for topic drafts")
        return self

class DraftUpdate(DraftInput):
    revision: int = Field(ge=1)
