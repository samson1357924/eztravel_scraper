"""Validation shared by persisted notification history and delivery."""

from pydantic import ConfigDict, Field, model_validator

from .contracts import TaskSpec
from .database import utc
from .dto import EventPayload


class _StoredAlert(EventPayload):
    # SQLite holds integer amounts, including values serialized as strings
    # for browsers. Validate the JSON before any wire conversion or formatting.
    model_config = ConfigDict(strict=True, extra="forbid")

    task_id: str = Field(min_length=1)
    origin: str = Field(pattern=r"^[A-Z]{3,4}$")
    destination: str = Field(pattern=r"^[A-Z]{3,4}$")
    version: int = Field(ge=1, le=1)
    task_version: int = Field(gt=0)
    generation: int = Field(ge=0)
    summary_count: int | None = Field(default=None, gt=0, le=366)

    @model_validator(mode="after")
    def check_event(self):
        if self.origin == self.destination:
            raise ValueError("invalid route")
        if not self.reasons or len(set(self.reasons)) != len(self.reasons):
            raise ValueError("invalid alert reasons")
        summary = "summary" in self.reasons
        if (self.summary_date is not None) != summary or (
            self.summary_count is not None
        ) != summary:
            raise ValueError("inconsistent alert summary")
        return self


def parse_alert_payload(raw: bytes | str) -> dict:
    event = _StoredAlert.model_validate_json(raw)
    payload = event.model_dump(exclude_unset=True)
    payload["observed_at"] = utc(event.observed_at)
    for field in ("departure_date", "summary_date"):
        if payload.get(field) is not None:
            payload[field] = payload[field].isoformat()
    return payload


def validate_delivery(payload, run):
    """Check the original run identity before reserving or sending a delivery."""
    spec = TaskSpec.model_validate_json(run["snapshot"])
    if (
        payload["task_id"] != run["task_id"]
        or payload["task_version"] != run["task_version"]
        or payload["origin"] != spec.origin
        or payload["destination"] != spec.destination
        or payload["mode"] != spec.mode
        or payload["source"] not in spec.sources
    ):
        raise ValueError("alert does not match run snapshot")
    return spec
