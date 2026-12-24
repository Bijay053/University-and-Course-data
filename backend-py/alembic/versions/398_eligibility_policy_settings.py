"""Versioned plain-English eligibility and TBC policy rules in portal settings."""
import json
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "398_eligibility_policy_settings"
down_revision = "397_assistant_code_repairs"
branch_labels = None
depends_on = None

SEED_RULES = [
    {
        "id": "include-full-time-pgce",
        "kind": "include",
        "title": "Include full-time on-campus PGCE with international fee",
        "plainEnglish": "Include full-time, on-campus PGCE courses that publish an international tuition fee in Pending Review.",
        "enabled": True,
        "reasonCode": "pgce_international_eligible",
        "match": {
            "target": "title_and_url",
            "anyPatterns": [r"\bpgce\b"],
            "excludePatterns": [r"\b(?:international\s+pgce|ipgce|salaried\s+pgce)\b"],
            "requireFullTime": True,
            "requireOnCampus": True,
            "requireInternationalFee": True,
            "tbcField": None,
        },
    },
    {
        "id": "exclude-ipgce",
        "kind": "exclude",
        "title": "Exclude International PGCE (iPGCE)",
        "plainEnglish": "Exclude International PGCE / iPGCE programmes because they are delivered online/offshore and not eligible for UK Student visas.",
        "enabled": True,
        "reasonCode": "online_only",
        "match": {
            "target": "title_and_url",
            "anyPatterns": [r"\b(?:international\s+pgce|ipgce)\b"],
            "excludePatterns": [],
            "requireFullTime": False,
            "requireOnCampus": False,
            "requireInternationalFee": False,
            "tbcField": None,
        },
    },
    {
        "id": "exclude-work-based-apprenticeship",
        "kind": "exclude",
        "title": "Exclude apprenticeships, Assessment Only, and work-based routes",
        "plainEnglish": "Exclude degree/higher apprenticeships, Assessment Only, School Direct, salaried PGCE, PGCLTHE, and workplace-based employer-sponsored courses.",
        "enabled": True,
        "reasonCode": "workplace_based",
        "match": {
            "target": "title_and_url",
            "anyPatterns": [
                r"\b(?:degree\s+apprenticeship|higher\s+apprenticeship|apprenticeship|assistant\s+practitioner)\b",
                r"\b(?:assessment\s+only(?:\s+route)?(?:\s+to\s+qts)?|school\s+direct|salaried\s+pgce|pgclthe|learning\s+and\s+teaching\s+in\s+higher\s+education)\b",
            ],
            "excludePatterns": [],
            "requireFullTime": False,
            "requireOnCampus": False,
            "requireInternationalFee": False,
            "tbcField": None,
        },
    },
    {
        "id": "exclude-uk-registration-required",
        "kind": "exclude",
        "title": "Exclude courses requiring existing UK professional registration",
        "plainEnglish": "Exclude post-registration, Return to Practice, SCPHN, district/school nursing, and shortened nursing/midwifery courses requiring existing UK NMC/HCPC registration.",
        "enabled": True,
        "reasonCode": "requires_uk_registration_workplace",
        "match": {
            "target": "title_and_url",
            "anyPatterns": [
                r"\breturn\s+to\s+(?:nursing|midwifery|healthcare|clinical|social\s+work|practice)\b",
                r"\b(?:scphn|specialist\s+community\s+public\s+health\s+nurs\w*|post[- ]?registration|district\s+nurs\w*|health\s+visit(?:ing|or)|school\s+nurs\w*)\b",
            ],
            "excludePatterns": [],
            "requireFullTime": False,
            "requireOnCampus": False,
            "requireInternationalFee": False,
            "tbcField": None,
        },
    },
    {
        "id": "exclude-short-non-visa",
        "kind": "exclude",
        "title": "Exclude short non-visa courses (SKE, CELTA, DELTA)",
        "plainEnglish": "Exclude Subject Knowledge Enhancement (SKE), CELTA, and DELTA short courses that do not sponsor a Student visa.",
        "enabled": True,
        "reasonCode": "short_non_visa_course",
        "match": {
            "target": "title_and_url",
            "anyPatterns": [r"\b(?:subject\s+knowledge\s+enhancement|ske|celta|delta)\b"],
            "excludePatterns": [],
            "requireFullTime": False,
            "requireOnCampus": False,
            "requireInternationalFee": False,
            "tbcField": None,
        },
    },
    {
        "id": "tbc-missing-fee",
        "kind": "tbc",
        "title": "Missing international fee = TBC by university",
        "plainEnglish": "Treat an unpublished international tuition fee as non-blocking TBC by university instead of holding the course.",
        "enabled": True,
        "reasonCode": "fee_tbc",
        "match": {
            "target": "any",
            "anyPatterns": [],
            "excludePatterns": [],
            "requireFullTime": False,
            "requireOnCampus": False,
            "requireInternationalFee": False,
            "tbcField": "fee",
        },
    },
    {
        "id": "tbc-missing-english",
        "kind": "tbc",
        "title": "Missing IELTS / English requirement = TBC by university",
        "plainEnglish": "Treat an unpublished IELTS or English score as non-blocking TBC by university instead of holding the course.",
        "enabled": True,
        "reasonCode": "english_tbc",
        "match": {
            "target": "any",
            "anyPatterns": [],
            "excludePatterns": [],
            "requireFullTime": False,
            "requireOnCampus": False,
            "requireInternationalFee": False,
            "tbcField": "english",
        },
    },
    {
        "id": "tbc-missing-intake",
        "kind": "tbc",
        "title": "Missing intake months = TBC by university",
        "plainEnglish": "Treat unpublished intake/start months as non-blocking TBC by university instead of holding the course.",
        "enabled": True,
        "reasonCode": "intake_tbc",
        "match": {
            "target": "any",
            "anyPatterns": [],
            "excludePatterns": [],
            "requireFullTime": False,
            "requireOnCampus": False,
            "requireInternationalFee": False,
            "tbcField": "intake",
        },
    },
]


def upgrade():
    op.create_table(
        "eligibility_policy_settings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("version", sa.Integer(), nullable=False, unique=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("rules", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("restored_from_version", sa.Integer(), nullable=True),
        sa.Column("revalidation_summary", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_eligibility_policy_settings_is_active", "eligibility_policy_settings", ["is_active"])
    op.create_index("uq_eligibility_policy_active", "eligibility_policy_settings", ["is_active"],
                    unique=True, postgresql_where=sa.text("is_active = true"))
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "INSERT INTO eligibility_policy_settings (version, is_active, rules, summary) "
            "VALUES (1, true, CAST(:rules AS jsonb), :summary) "
            "ON CONFLICT (version) DO NOTHING"
        ),
        {
            "rules": json.dumps(SEED_RULES),
            "summary": "Initial UK Student-visa eligibility and TBC policy rules.",
        },
    )


def downgrade():
    op.drop_index("uq_eligibility_policy_active", table_name="eligibility_policy_settings")
    op.drop_index("ix_eligibility_policy_settings_is_active", table_name="eligibility_policy_settings")
    op.drop_table("eligibility_policy_settings")
