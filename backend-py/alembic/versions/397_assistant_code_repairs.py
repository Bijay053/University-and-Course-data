"""Assistant-drafted scraper code repairs, validated in a sandbox before release."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "397_assistant_code_repairs"
down_revision = "396_fee_intake_applicability"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "assistant_code_repairs",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("university_id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("field", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="queued"),
        sa.Column("phase", sa.Text(), nullable=False, server_default=""),
        sa.Column("request", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("diagnosis", postgresql.JSONB()),
        sa.Column("edits", postgresql.JSONB()),
        sa.Column("patch", sa.Text()),
        sa.Column("patch_sha256", sa.Text()),
        sa.Column("base_revision", sa.Text()),
        sa.Column("validation", postgresql.JSONB()),
        sa.Column("error", sa.Text()),
        sa.Column("approved_by", sa.Integer()),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.Column("release_token", sa.Text()),
        sa.Column("release_revision", sa.Text()),
        sa.Column("release", postgresql.JSONB()),
        sa.Column("reextraction", postgresql.JSONB()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_assistant_code_repairs_university_id", "assistant_code_repairs", ["university_id"])
    op.create_index("ix_assistant_code_repairs_job_id", "assistant_code_repairs", ["job_id"])
    # At most one repair per university may hold or wait for a production release.
    op.create_index(
        "uq_assistant_code_repairs_release_slot", "assistant_code_repairs", ["university_id"],
        unique=True, postgresql_where=sa.text("status IN ('release_approved', 'releasing')"),
    )


def downgrade():
    # Release history is audit evidence; refuse to discard it silently.
    if op.get_bind().execute(sa.text(
            "SELECT EXISTS (SELECT 1 FROM assistant_code_repairs WHERE status <> 'failed')")).scalar():
        raise RuntimeError("Cannot downgrade while assistant code-repair history exists.")
    op.drop_table("assistant_code_repairs")
