from app.models.course_offering import CourseOffering
from app.models.source_access import UniversitySourceAccess
from app.models.agent_spend import AgentSpend
from app.models.course_error_report import CourseErrorReport
from app.models.code_repair import AssistantCodeRepair
"""Re-export every model so ``from app.models import University`` works
everywhere (and so Alembic autogenerate sees them). Models are mapped
column-for-column to the existing Postgres schema; we never own DDL — the
existing Drizzle migrations remain the source of truth.
"""
from app.models.academic_level_option import AcademicLevelOption
from app.models.discovery_failure_alert import DiscoveryFailureAlert
from app.models.discovery_url_cache import DiscoveryUrlCache
from app.models.central_page_cache import CentralPageCache
from app.models.academic_requirement import AcademicRequirement
from app.models.acronym import CourseAcronymOption
from app.models.assessment_note import AssessmentNote
from app.models.audit import CourseAuditLog
from app.models.bulk_session import BulkSession
from app.models.course import Course
from app.models.course_id_alias import CourseIdAlias
from app.models.english_requirement import EnglishRequirement
from app.models.evidence import ScrapedFieldEvidence
from app.models.fee import Fee
from app.models.fee_intake_applicability import FeeIntakeApplicability
from app.models.field_approval import CourseFieldApproval
from app.models.field_conflict import FieldConflict
from app.models.import_job import ImportJob
from app.models.intake import Intake
from app.models.scholarship import Scholarship
from app.models.scrape_feedback import ScrapeFeedback
from app.models.scrape_run_alert import ScrapeRunAlert
from app.models.scrape_run_metrics import ScrapeRunMetrics
from app.models.scrape_run_summary import ScrapeRunSummary
from app.models.gemini_call_log import GeminiCallLog
from app.models.scrape_runtime import ScrapeRuntimeJob, ScrapeRuntimeLog
from app.models.scraped_course import ScrapedCourse
from app.models.scrape_assistant import ScrapeAssistantThread
from app.models.dated_catalogue_review_history import DatedCatalogueReviewHistory
from app.models.scraping_change import ScrapingChange
from app.models.performance_ledger import ScrapePerformanceLedger
from app.models.field_verification import FieldVerificationResult
from app.models.scraper_config_history import ScraperConfigHistory
from app.models.scraping_job import ScrapingJob
from app.models.university import University
from app.models.university_field_baseline import UniversityFieldBaseline
from app.models.user import PasswordResetToken, User, UserPermission
from app.models.course_snapshot import CourseSnapshot
from app.models.course_change_event import CourseChangeEvent
from app.models.course_pathway import CoursePathway
from app.models.course_accreditation import CourseAccreditation
from app.models.university_location import UniversityLocation
from app.models.country_pattern import CountryPattern
from app.models.university_watcher import UniversityWatcher
from app.models.publishing_ledger import PublishingLedger
from app.models.page_snapshot import PageSnapshot
from app.models.agent_recovery import AgentRecoveryResult
from app.models.ai_repair_audit import AIRepairAudit
from app.models.eligibility_policy import EligibilityPolicySettings

__all__ = [
    "AgentRecoveryResult",
    "AssistantCodeRepair",
    "AIRepairAudit",
    "AcademicLevelOption",
    "DiscoveryFailureAlert",
    "GeminiCallLog",
    "AcademicRequirement",
    "CentralPageCache",
    "DiscoveryUrlCache",
    "AssessmentNote",
    "BulkSession",
    "Course",
    "CourseIdAlias",
    "CourseAcronymOption",
    "CourseAuditLog",
    "CourseFieldApproval",
    "EnglishRequirement",
    "Fee",
    "FeeIntakeApplicability",
    "FieldConflict",
    "FieldVerificationResult",
    "ImportJob",
    "Intake",
    "Scholarship",
    "ScrapeFeedback",
    "ScrapeRunAlert",
    "ScrapeRunMetrics",
    "ScrapeRunSummary",
    "ScrapeRuntimeJob",
    "ScrapeRuntimeLog",
    "ScrapedCourse",
    "DatedCatalogueReviewHistory",
    "ScrapePerformanceLedger",
    "ScraperConfigHistory",
    "ScrapedFieldEvidence",
    "ScrapingChange",
    "ScrapingJob",
    "University",
    "UniversityFieldBaseline",
    "CourseSnapshot",
    "CourseChangeEvent",
    "CoursePathway",
    "CourseAccreditation",
    "UniversityLocation",
    "CountryPattern",
    "UniversityWatcher",
    "PageSnapshot",
    "EligibilityPolicySettings",
]
