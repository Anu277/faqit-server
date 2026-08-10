"""Wire and storage models.

The client is the source of truth for question *content*; the server is the source of
truth for what it already holds. That split is why sync is a two-step check-then-push
rather than a blind upload: the device asks which fingerprints are missing and sends
only those.
"""

from datetime import datetime, timezone
from typing import Annotated

from pydantic import BaseModel, Field, field_validator

Fingerprint = Annotated[str, Field(min_length=8, max_length=64, pattern=r"^[a-f0-9]+$")]


class QuestionIn(BaseModel):
    """One generated question, as the app stores it."""

    fingerprint: Fingerprint
    topic: str = Field(min_length=1, max_length=64)
    subtopic: str = Field(min_length=1, max_length=200)
    tier: int = Field(ge=1, le=3)
    text: str = Field(min_length=8, max_length=4000)
    options: list[str] = Field(min_length=4, max_length=4)
    correct: int = Field(ge=0, le=3)
    why: str = Field(min_length=1, max_length=4000)
    faq: bool = False

    # Free-form tags. The app sends topic/subtopic; anything else is additive.
    tags: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("options")
    @classmethod
    def options_are_distinct(cls, v: list[str]) -> list[str]:
        cleaned = [o.strip() for o in v]
        if any(not o for o in cleaned):
            raise ValueError("options must not be blank")
        if len({o.lower() for o in cleaned}) != 4:
            raise ValueError("options must be distinct")
        return cleaned

    def to_document(self, device_id: str) -> dict:
        """Storage shape. Tags are normalised here so queries stay case-insensitive."""
        tags = {t.strip().lower() for t in ([*self.tags, self.topic, self.subtopic]) if t.strip()}
        return {
            "_id": self.fingerprint,
            "topic": self.topic,
            "subtopic": self.subtopic,
            "tier": self.tier,
            "text": self.text,
            "options": self.options,
            "correct": self.correct,
            "why": self.why,
            "faq": self.faq,
            "tags": sorted(tags),
            "device_id": device_id,
            "created_at": datetime.now(timezone.utc),
        }


class RegisterRequest(BaseModel):
    """One install identifying itself.

    device_id is generated on the device and never derived from hardware identifiers —
    it counts installs, which is the actual question ("how many people use this"),
    and it survives nothing more than an uninstall.
    """

    device_id: str = Field(min_length=8, max_length=128)
    username: str = Field(min_length=1, max_length=40)
    app_version: str = Field(default="", max_length=32)

    # Coarse, and only what helps reproduce a bug report. Deliberately NOT a fine-grained
    # fingerprint: no build id, no screen metrics, no locale, no advertising id. Those
    # add nothing to a crash report and everything to identifiability.
    manufacturer: str = Field(default="", max_length=40)
    model: str = Field(default="", max_length=60)
    android: str = Field(default="", max_length=16)
    sdk: int = Field(default=0, ge=0, le=100)

    @field_validator("username")
    @classmethod
    def tidy(cls, v: str) -> str:
        cleaned = " ".join(v.split())
        if not cleaned:
            raise ValueError("username must not be blank")
        return cleaned


class RegisterResponse(BaseModel):
    username: str
    device_id: str
    returning: bool = Field(description="False the first time this device is seen")
    total_users: int


class ReviewIn(BaseModel):
    """A rating from one device.

    Keyed by device rather than appended, so a person can change their mind and the
    average reflects opinions rather than how many times someone tapped submit.
    """

    device_id: str = Field(min_length=8, max_length=128)
    username: str = Field(default="", max_length=40)
    rating: int = Field(ge=1, le=5)
    text: str = Field(default="", max_length=2000)
    app_version: str = Field(default="", max_length=32)


class ReviewResponse(BaseModel):
    saved: bool
    updated: bool = Field(description="True when this device had already reviewed")
    average: float
    total: int


class CheckRequest(BaseModel):
    """Step one: 'here is what I have, what are you missing?'"""

    device_id: str = Field(min_length=4, max_length=128)
    fingerprints: list[Fingerprint] = Field(max_length=5000)


class CheckResponse(BaseModel):
    up_to_date: bool
    held: int = Field(description="How many of the sent fingerprints the server already has")
    missing: list[str] = Field(description="Send question bodies for exactly these")
    total_in_bank: int


class PushRequest(BaseModel):
    device_id: str = Field(min_length=4, max_length=128)
    questions: list[QuestionIn] = Field(max_length=500)


class PushResponse(BaseModel):
    accepted: int
    duplicates: int
    rejected: int
    total_in_bank: int


class QuestionOut(BaseModel):
    fingerprint: str
    topic: str
    subtopic: str
    tier: int
    text: str
    options: list[str]
    correct: int
    why: str
    faq: bool
    tags: list[str]

    @classmethod
    def from_document(cls, doc: dict) -> "QuestionOut":
        return cls(fingerprint=doc["_id"], **{k: doc[k] for k in (
            "topic", "subtopic", "tier", "text", "options", "correct", "why", "faq", "tags"
        )})
