"""Bounded, structured curriculum data; not full lesson content."""

from typing import Annotated
from pydantic import Field, StringConstraints, model_validator
from models.ai_studio import StrictModel

Title = Annotated[str, StringConstraints(min_length=2, max_length=200)]
Detail = Annotated[str, StringConstraints(min_length=2, max_length=600)]


class LessonOutline(StrictModel):
    title: Title
    summary: Detail
    objectives: list[Detail] = Field(min_length=1, max_length=4)
    minutes: int = Field(ge=5, le=480)


class ModuleOutline(StrictModel):
    title: Title
    description: Detail
    start_week: int = Field(ge=1, le=52)
    end_week: int = Field(ge=1, le=52)
    objectives: list[Detail] = Field(min_length=1, max_length=5)
    lessons: list[LessonOutline] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def chronology(self):
        if self.end_week < self.start_week:
            raise ValueError("Module end week precedes start week")
        return self


class CourseOutline(StrictModel):
    title: Title
    description: Annotated[str, StringConstraints(min_length=2, max_length=1800)]
    outcomes: list[Detail] = Field(min_length=1, max_length=12)
    prerequisites: list[Detail] = Field(max_length=12)
    modules: list[ModuleOutline] = Field(min_length=1, max_length=24)
    assessment_plan: list[Detail] = Field(max_length=12)

    def validate_weeks(self, weeks: int):
        next_week = 1
        for module in self.modules:
            if module.start_week != next_week or module.end_week > weeks:
                raise ValueError("Modules must cover consecutive weeks without gaps or overlap")
            next_week = module.end_week + 1
        if next_week != weeks + 1:
            raise ValueError("Modules must cover the complete requested course duration")
        if sum(len(m.lessons) for m in self.modules) > 72:
            raise ValueError("Maximum 72 lessons per outline")
        return self


class RevisionInput(StrictModel):
    revision: int = Field(ge=1)


# Keep the generation schema and sealed outline free of transport metadata.
class SavedLesson(LessonOutline):
    stable_id: str | None = None


class SavedModule(ModuleOutline):
    stable_id: str | None = None
    lessons: list[SavedLesson] = Field(min_length=1, max_length=8)


class SavedOutline(CourseOutline):
    modules: list[SavedModule] = Field(min_length=1, max_length=24)


class OutlineEdit(RevisionInput):
    outline: SavedOutline
