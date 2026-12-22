from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from urllib.parse import quote_plus
class Settings(BaseSettings):

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        extra="ignore"
    )

    # Application
    APP_NAME: str = Field(...)
    APP_VERSION: str = Field(...)
    APP_ENV: str = Field(...)
    DEBUG: bool = Field(default=False)

    # PostgreSQL
    POSTGRES_HOST: str
    POSTGRES_PORT: int
    POSTGRES_DB: str
    POSTGRES_USER: str
    POSTGRES_PASSWORD: str

    # MySQL
    MYSQL_HOST: str
    MYSQL_PORT: int
    MYSQL_DB: str
    MYSQL_USER: str
    MYSQL_PASSWORD: str

    # Scheduler
    SYNC_INTERVAL_MINUTES: int = 5
    SYNC_FRESHNESS_TARGET_MINUTES: int = Field(default=10, gt=0)
    SYNC_OVERLAP_MINUTES: int = Field(default=5, ge=0)
    STATUS_RECONCILIATION_INTERVAL_HOURS: int = Field(default=24, gt=0)
    SOURCE_ID_RECONCILIATION_INTERVAL_HOURS: int = Field(default=24, gt=0)
    SOURCE_ID_RECONCILIATION_BATCH_SIZE: int = Field(default=500, gt=0)
    RESUME_S3_RECONCILIATION_INTERVAL_HOURS: int = Field(default=24, gt=0)
    S3_HEAD_CHECK_CONCURRENCY: int = Field(default=20, ge=1)
    PROCESSING_CLAIM_TIMEOUT_MINUTES: int = Field(default=30, gt=0)
    WORKFLOW_WORKER_ENABLED: bool = True
    WORKFLOW_SCHEDULER_ENABLED: bool = False
    WORKFLOW_WORKER_CONCURRENCY: int = Field(default=3, ge=1)
    MAX_CONCURRENT_SCORING_JOBS: int = Field(default=1, ge=1)
    RULE_SCORE_PAGE_SIZE: int = Field(default=100, ge=1)
    PROFILE_ROLE_CACHE_SIZE: int = Field(default=4096, ge=1)
    WORKER_METRICS_HOST: str = "127.0.0.1"
    WORKER_METRICS_PORT: int = Field(default=8001, ge=1, le=65535)

    # AWS
    AWS_ACCESS_KEY: str = ""
    AWS_SECRET_KEY: str = ""
    AWS_BUCKET_NAME: str = ""
    AWS_REGION: str = ""

    # Groq
    GROQ_API_KEY: str = ""
    GROQ_MAX_REQUESTS_PER_MINUTE: int = Field(default=0, ge=0)
    
    MYSQL_TIMEZONE: str = "Asia/Kolkata"
    
    # Embedding
    
    EMBEDDING_MODEL_NAME: str =""
    EMBEDDINGS_DIMENSIONS: int = 384
    
    GROQ_BATCH_DELAY_SECONDS: float
    
    SKILLS_WEIGHT: float
    EXPERIENCE_WEIGHT: float
    EDUCATION_WEIGHT: float
    LOCATION_WEIGHT: float
    RULE_SCORE_WEIGHT: float
    SEMANTIC_SCORE_WEIGHT: float

    # Share of the skills score contributed by preferred-skill coverage when the JD
    # lists preferred skills (required skills contribute the remainder).
    PREFERRED_SKILLS_WEIGHT: float = Field(default=0.15, ge=0.0, le=0.5)
    PREFERRED_SKILLS_WEIGHT_MAX: float = Field(default=0.5, ge=0.0, le=1.0)
    SKILL_UNCERTAIN_SCORE: float = Field(default=50.0, ge=0.0, le=100.0)
    SKILL_MATCH_SIMILARITY_THRESHOLD: float = Field(default=0.82, ge=0.0, le=1.0)
    SKILL_EVIDENCE_SIMILARITY_THRESHOLD: float = Field(default=0.78, ge=0.0, le=1.0)
    SKILL_FUZZY_MATCH_THRESHOLD: float = Field(default=0.88, ge=0.0, le=1.0)
    SKILL_EVIDENCE_MAX_SPANS: int = Field(default=256, gt=0)

    EXPERIENCE_UNVERIFIED_CAP: float = Field(default=90.0, ge=0.0, le=100.0)
    EXPERIENCE_LOWER_BOUND_AT_MAX_CAP: float = Field(default=90.0, ge=0.0, le=100.0)
    EXPERIENCE_UNVERIFIABLE_SCORE: float = Field(default=50.0, ge=0.0, le=100.0)
    EXPERIENCE_SHORTFALL_PENALTY_PER_YEAR: float = Field(default=30.0, ge=0.0)
    EXPERIENCE_OVERQUALIFIED_PENALTY_PER_YEAR: float = Field(default=10.0, ge=0.0)
    EDUCATION_UNVERIFIABLE_SCORE: float = Field(default=40.0, ge=0.0, le=100.0)

    LOCATION_ALIASES: str = "{}"
    LOCATION_REMOTE_SCORE: float = Field(default=100.0, ge=0.0, le=100.0)
    LOCATION_EXACT_MATCH_SCORE: float = Field(default=100.0, ge=0.0, le=100.0)
    LOCATION_REGION_MATCH_SCORE: float = Field(default=70.0, ge=0.0, le=100.0)
    LOCATION_SAME_COUNTRY_SCORE: float = Field(default=50.0, ge=0.0, le=100.0)
    LOCATION_UNKNOWN_SCORE: float = Field(default=50.0, ge=0.0, le=100.0)
    LOCATION_ONSITE_UNKNOWN_SCORE: float = Field(default=30.0, ge=0.0, le=100.0)
    LOCATION_MISMATCH_SCORE: float = Field(default=30.0, ge=0.0, le=100.0)
    LOCATION_ONSITE_MISMATCH_SCORE: float = Field(default=20.0, ge=0.0, le=100.0)
    NO_ACTIVE_DIMENSIONS_SCORE: float = Field(default=50.0, ge=0.0, le=100.0)

    ROLE_WORK_WEIGHT: float = Field(default=0.4, ge=0.0)
    ROLE_TITLE_WEIGHT: float = Field(default=0.4, ge=0.0)
    ROLE_PROJECT_WEIGHT: float = Field(default=0.2, ge=0.0)
    ROLE_RESPONSIBILITY_WEIGHT: float = Field(default=0.2, ge=0.0)
    # Below this role relevance, the LLM recommendation is replaced.
    ROLE_REVIEW_THRESHOLD: float = Field(default=75.0, ge=0.0, le=100.0)

    # Profile designation/overview classification (embedding similarity).
    PROFILE_FAMILY_MIN_SIMILARITY: float = Field(default=0.45, ge=0.0, le=1.0)

    # Employment stability.
    SHORT_STINT_MONTHS: int = Field(default=12, ge=1)
    SWITCH_PENALTY_PER_STINT: float = Field(default=15.0, ge=0.0)
    SWITCH_PENALTY_CAP: float = Field(default=45.0, ge=0.0)
    GAP_MIN_MONTHS: int = Field(default=3, ge=1)
    GAP_PENALTY_PER_MONTH: float = Field(default=1.0, ge=0.0)
    GAP_PENALTY_CAP: float = Field(default=40.0, ge=0.0)
    # A gap running up to today counts at this share, because the resume date is unknown.
    TRAILING_GAP_FACTOR: float = Field(default=0.5, ge=0.0, le=1.0)
    JOB_CHANGE_RATE_THRESHOLD_PER_YEAR: float = Field(default=1.0, ge=0.0)
    JOB_CHANGE_PENALTY_PER_CHANGE: float = Field(default=10.0, ge=0.0)
    JOB_CHANGE_PENALTY_CAP: float = Field(default=30.0, ge=0.0)

    # Weights used when the job has no role family yet (not reprocessed).
    STABILITY_WEIGHT: float = Field(default=0.1, ge=0.0)
    PROGRESSION_WEIGHT: float = Field(default=0.05, ge=0.0)
    PROJECT_WEIGHT: float = Field(default=0.1, ge=0.0)
    PROFILE_WEIGHT: float = Field(default=0.1, ge=0.0)

    # JSON overrides per family or group, e.g. {"hr": {"skills": 0.1}}.
    CATEGORY_WEIGHTS: str = "{}"

    # Share of the overall score kept when role relevance is zero.
    ROLE_GATE_FLOOR: float = Field(default=0.1, ge=0.0, le=1.0)
    ROLE_OVERALL_CAP_FLOOR: float = Field(default=55.0, ge=0.0, le=100.0)
    ROLE_OVERALL_CAP_BONUS: float = Field(default=30.0, ge=0.0, le=100.0)
    LISTED_ONLY_SKILL_CREDIT: float = Field(default=0.5, ge=0.0, le=1.0)

    FALLBACK_EMBEDDING_BASE_WEIGHT: float = Field(default=0.2, ge=0.0, le=1.0)
    FALLBACK_EMBEDDING_MAX_WEIGHT: float = Field(default=0.5, ge=0.0, le=1.0)

    AUTO_PROCESSING_INTERVAL_MINUTES: int
    
    AUTO_SCORING_INTERVAL_MINUTES: int
    MAX_JOBS_PER_SCORING_CYCLE: int
    
    SEMANTIC_REVIEW_TOP_N_PER_JOB: int
    SEMANTIC_REVIEW_MIN_RULE_SCORE: float
    GROQ_MODEL: str
    
    # API AUTH
    # SECRET_KEY: str
    
    # Redis
    REDIS_URL: str
    RESCORE_LOCK_TTL_SECONDS: int
    DAILY_TOKEN_LIMIT: int
    
    CACHE_TTL_SECONDS:int

    @property
    def postgres_url(self) -> str:
        return (
            f"postgresql+asyncpg://"
            f"{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}"
            f"/{self.POSTGRES_DB}"
        )

    @property
    def mysql_url(self) -> str:
        password = quote_plus(self.MYSQL_PASSWORD)

        return (
            f"mysql+aiomysql://"
            f"{self.MYSQL_USER}:{password}"
            f"@{self.MYSQL_HOST}:{self.MYSQL_PORT}"
            f"/{self.MYSQL_DB}"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()