"""Assistant-drafted scraper code/YAML repairs and their release lifecycle.

A row records one diagnosis → sandbox draft → validation → owner-approved
release → pending-row re-extraction attempt. Edits are stored verbatim with
their SHA-256 so the host release runner can prove it is publishing exactly
the change that passed validation.
"""
from datetime import datetime

from sqlalchemy import DateTime, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AssistantCodeRepair(Base):
    __tablename__ = "assistant_code_repairs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    university_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    job_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[int] = mapped_column(Integer, nullable=False)
    field: Mapped[str] = mapped_column(Text, nullable=False)
    # queued | diagnosing | drafting | validating | passed | failed |
    # no_code_change | release_approved | releasing | released |
    # release_failed | reextracting | completed
    status: Mapped[str] = mapped_column(Text, nullable=False, default="queued")
    phase: Mapped[str] = mapped_column(Text, nullable=False, default="")
    request: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    diagnosis: Mapped[dict | None] = mapped_column(JSONB)
    edits: Mapped[list | None] = mapped_column(JSONB)
    patch: Mapped[str | None] = mapped_column(Text)
    patch_sha256: Mapped[str | None] = mapped_column(Text)
    base_revision: Mapped[str | None] = mapped_column(Text)
    validation: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    approved_by: Mapped[int | None] = mapped_column(Integer)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    release_token: Mapped[str | None] = mapped_column(Text)
    release_revision: Mapped[str | None] = mapped_column(Text)
    release: Mapped[dict | None] = mapped_column(JSONB)
    reextraction: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
