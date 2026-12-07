"""Closed reflection output contract; no storage or execution authority."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ReflectionFinding(BaseModel):
    """Model proposes prose and references; it cannot assign counts or authority."""

    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["finding.v1"]
    kind: Literal["observation", "hypothesis", "pattern", "insight"]
    statement: str = Field(min_length=1, max_length=4000)
    supporting_input_ids: list[str] = Field(min_length=1, max_length=100)
    opposing_input_ids: list[str] = Field(max_length=100)
    unknowns: list[str] = Field(max_length=20)
    proposed_next_step: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_references(self):
        references = self.supporting_input_ids + self.opposing_input_ids
        if len(references) != len(set(references)):
            raise ValueError("each input must have exactly one role")
        if not self.statement.strip() or not self.proposed_next_step.strip():
            raise ValueError("finding text must not be blank")
        if any(not item.strip() or len(item) > 1000 for item in self.unknowns):
            raise ValueError("unknowns must be nonblank and bounded")
        return self
