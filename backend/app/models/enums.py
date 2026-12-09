from enum import StrEnum


class JobStatus(StrEnum):
    NEW = "new"
    REVIEWED = "reviewed"
    APPLIED = "applied"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    ARCHIVED = "archived"


class EmploymentType(StrEnum):
    FULL_TIME = "full_time"
    PART_TIME = "part_time"
    CONTRACT = "contract"
    FREELANCE = "freelance"
    INTERNSHIP = "internship"
    TEMPORARY = "temporary"
    OTHER = "other"


class EmailStatus(StrEnum):
    UNREAD = "unread"
    READ = "read"
    PROCESSED = "processed"
    ARCHIVED = "archived"


class ApplicationStatus(StrEnum):
    DRAFT = "draft"
    READY = "ready"
    APPLIED = "applied"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"


class CollectionRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PARTIAL = "partial"


class GmailAccountStatus(StrEnum):
    CONNECTED = "connected"
    NEEDS_REAUTH = "needs_reauth"


class GmailSyncMode(StrEnum):
    FULL = "full"
    INCREMENTAL = "incremental"


class GmailSyncTrigger(StrEnum):
    MANUAL = "manual"
    SCHEDULED = "scheduled"


class GmailSyncRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PARTIAL = "partial"


class EmailDirection(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class EmailCategory(StrEnum):
    INTERVIEW = "interview"
    REJECTION = "rejection"
    REQUEST_FOR_INFORMATION = "request_for_information"
    FOLLOW_UP = "follow_up"
    APPLICATION_CONFIRMATION = "application_confirmation"
    OTHER = "other"


class EmailClassifier(StrEnum):
    RULES = "rules"
    AI = "ai"


class EmailMatchStatus(StrEnum):
    UNMATCHED = "unmatched"
    SUGGESTED = "suggested"
    AUTO = "auto"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class DraftOrigin(StrEnum):
    TEMPLATE = "template"
    USER = "user"
    AI = "ai"


class DraftStatus(StrEnum):
    # Deliberately no "sent": JobHunter never sends mail, the user sends from Gmail.
    PROPOSED = "proposed"
    CREATED_IN_GMAIL = "created_in_gmail"
    DISCARDED = "discarded"
