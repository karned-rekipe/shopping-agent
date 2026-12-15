from pydantic import Field, field_validator

from arclith.domain.models.entity import Entity


class AgentRun(Entity):
    tenant_id: str | None = None
    membership_id: str | None = None
    user_id: str | None = None
    request_id: str | None = None
    name: str = Field(
        ...,
        description="Nom de l'ingrédient",
        examples=["Ingrédient 1", "Ingrédient 2"],
    )

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("AgentRun name cannot be empty")
        return stripped
