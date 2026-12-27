"""Pydantic request/response shapes for the Ollie API.

The old upload/cloud models are intentionally not reused. Citations are built
from stored metadata later; no model ever supplies an ID or timestamp.
"""

from __future__ import annotations

import unicodedata
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


class JoinRequest(BaseModel):
    meeting_url: str = Field(min_length=1, max_length=500)


class ImportRequest(BaseModel):
    recording_path: str = Field(min_length=1, max_length=2000)


class ExportRequest(BaseModel):
    # Empty is allowed here so the route can return a clear `password_required`
    # error instead of a generic validation message.
    password: str = Field(default="", max_length=1024)


class ProcessRequest(BaseModel):
    from_stage: Literal["p0", "p1", "p2", "p3", "publish"] | None = None


class NoteItemUpdate(BaseModel):
    status: Literal["pending", "confirmed", "dismissed", "edited"]


class SettingsUpdate(BaseModel):
    agent_name: str | None = None
    user_name: str | None = None
    storage_path: str | None = None
    frames_per_hour: int | None = Field(default=None, ge=1, le=400)
    min_frames: int | None = Field(default=None, ge=0, le=400)
    max_frames: int | None = Field(default=None, ge=1, le=400)
    retention_days: int | None = Field(default=None, ge=0, le=3650)
    vision_model: str | None = None
    notes_model: str | None = None
    chat_enabled: bool | None = None
    # 0 until the first-run wizard is finished, 1 afterwards.
    onboarded: int | None = Field(default=None, ge=0, le=1)
    # Terms the transcriber should expect. Stored as a JSON list in the
    # settings row and passed as ASR context with the participant names.
    vocabulary: list[str] | None = Field(default=None, max_length=200)

    @field_validator("vocabulary")
    @classmethod
    def validate_vocabulary(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        terms: list[str] = []
        seen: set[str] = set()
        for term in value:
            text = str(term).strip()
            if not text:
                continue
            if len(text) > 60:
                raise ValueError("each vocabulary term must be 60 characters or fewer")
            if any(unicodedata.category(char).startswith("C") for char in text):
                raise ValueError("vocabulary terms must not contain control characters")
            key = text.casefold()
            if key not in seen:
                seen.add(key)
                terms.append(text)
        return terms

    @field_validator("agent_name", "user_name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        name = value.strip()
        if not 1 <= len(name) <= 40:
            raise ValueError("name must be 1 to 40 characters")
        if any(unicodedata.category(char).startswith("C") for char in name):
            raise ValueError("name must not contain control characters")
        return name


class SetupKeysUpdate(BaseModel):
    """Keys pasted into the setup wizard. Never echoed back or logged."""

    minimax: str | None = Field(default=None, max_length=1000)
    deepseek: str | None = Field(default=None, max_length=1000)
    # True writes OLLIE_VISION_PROVIDER=local and OLLIE_NOTES_PROVIDER=local;
    # False writes the cloud defaults back.
    use_local: bool | None = None


class SegmentOut(BaseModel):
    id: str
    meeting_id: str
    speaker_id: str | None = None
    speaker_name: str | None = None
    track_id: str | None = None
    start_ms: int
    end_ms: int
    lang: str | None = None
    script: str | None = None
    text: str | None = None
    text_roman: str | None = None
    speaker_source: str | None = None
    asr: dict[str, Any] | None = None
    flags: list[Any] | None = None


class TranscriptResponse(BaseModel):
    meeting_id: str
    total: int
    offset: int
    limit: int
    segments: list[dict[str, Any]]


class SearchResponse(BaseModel):
    query: str
    results: list[dict[str, Any]]


class MeetingSummaryOut(BaseModel):
    id: str
    meeting_code: str | None = None
    title: str | None = None
    created_at: str
    joined_at: str | None = None
    ended_at: str | None = None
    duration_ms: int | None = None
    recording_path: str | None = None
    status: str
    stage: str | None = None
    pipeline_version: str | None = None
    participants: dict[str, Any] = {}
    counts: dict[str, Any] = {}
    error: str | None = None
    source: str | None = None
    shared_by: str | None = None
    read_only: bool = False
