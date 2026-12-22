"""Role relevance: does the candidate's background match the job's role family?

Families are assigned once, at extraction time, by the resume and JD extractors.
Everything here is deterministic, so it applies to every scored pair, including
pairs that never get an LLM review.
"""
import json
from typing import Any

from app.config import settings
from app.parsers.skill_parser import find_skill_evidence
from app.scoring.rule_engine import derive_experience_years

ROLE_FAMILIES = (
    "software_frontend", "software_backend", "software_fullstack", "mobile",
    "qa_testing", "data_analytics", "devops_cloud", "design", "hr",
    "talent_acquisition", "business_analysis", "finance_accounting",
    "sales_business_development", "marketing", "operations_admin",
    "project_product_management", "customer_support", "other",
)

_ROLE_TERMS = {
    "software_frontend": (
        "frontend", "react", "angular", "vue", "javascript", "typescript",
        "html", "css", "user interface",
    ),
    "software_backend": (
        "backend", "api", "server", "database", "microservices", "spring",
        "django", "node",
    ),
    "software_fullstack": (
        "full stack", "fullstack", "front end and back end",
    ),
    "mobile": (
        "mobile", "android", "ios", "react native", "flutter",
    ),
    "qa_testing": (
        "quality assurance", "test automation", "selenium", "playwright",
        "cypress", "manual testing", "test cases",
    ),
    "data_analytics": (
        "data analysis", "analytics", "sql", "tableau", "power bi",
        "dashboard", "reporting",
    ),
    "devops_cloud": (
        "devops", "cloud", "aws", "azure", "gcp", "kubernetes",
        "docker", "ci/cd", "terraform",
    ),
    "design": (
        "ui ux", "user experience", "figma", "graphic design",
    ),
    "hr": (
        "human resources", "employee relations", "payroll", "onboarding",
        "hr policy",
    ),
    "talent_acquisition": (
        "talent acquisition", "recruitment", "recruiting", "sourcing",
        "candidate", "hiring",
    ),
    "business_analysis": (
        "business analysis", "requirements", "stakeholder", "process mapping",
    ),
    "finance_accounting": (
        "finance", "accounting", "taxation", "audit", "bookkeeping",
    ),
    "sales_business_development": (
        "sales", "business development", "lead generation", "closing",
        "account management",
    ),
    "marketing": (
        "marketing", "campaign", "seo", "content", "brand", "social media",
    ),
    "operations_admin": (
        "operations", "administration", "logistics", "process coordination",
    ),
    "project_product_management": (
        "project management", "product management", "roadmap", "stakeholder",
        "agile", "scrum",
    ),
    "customer_support": (
        "customer support", "customer success", "helpdesk", "ticket",
        "service",
    ),
}

# Partial credit between related families. Unlisted pairs score 0.
_RELATED = {
    frozenset(pair): value for pair, value in {
        ("software_frontend", "software_fullstack"): 0.85,
        ("software_backend", "software_fullstack"): 0.85,
        ("software_frontend", "mobile"): 0.6,
        ("software_frontend", "software_backend"): 0.35,
        ("software_frontend", "design"): 0.3,
        ("software_frontend", "qa_testing"): 0.25,
        ("software_backend", "qa_testing"): 0.25,
        ("software_fullstack", "qa_testing"): 0.25,
        ("software_backend", "devops_cloud"): 0.4,
        ("data_analytics", "business_analysis"): 0.5,
        ("hr", "talent_acquisition"): 0.7,
        ("business_analysis", "project_product_management"): 0.5,
        ("sales_business_development", "marketing"): 0.4,
        ("sales_business_development", "customer_support"): 0.4,
    }.items()
}

_RELEVANT_AFFINITY = 0.5

# Using a tool on the right also proves the skill on the left.
_PROVEN_BY = {"git": ("GitHub", "GitLab")}


def family(value: Any) -> str | None:
    """A known family, or None. "other" counts as unknown so it never penalizes."""
    text = str(value or "").strip().lower()
    return text if text in ROLE_FAMILIES and text != "other" else None


def affinity(job_family: str, candidate_family: str) -> float:
    if job_family == candidate_family:
        return 1.0
    return _RELATED.get(frozenset((job_family, candidate_family)), 0.0)


def _dicts(value: Any) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _text(value: Any) -> str:
    if isinstance(value, list):
        return "\n".join(str(item) for item in value if item)
    return str(value or "")


def infer_family(text: Any) -> str | None:
    """Infer a role family from role/domain wording, with ties left unknown."""
    normalized = _text(text).casefold()
    matches = [
        (sum(normalized.count(term) for term in terms), name)
        for name, terms in _ROLE_TERMS.items()
    ]
    matches.sort(reverse=True)
    if not matches or matches[0][0] == 0:
        return None
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return None
    return matches[0][1]


def _responsibility_score(entries: list[dict], job_family: str) -> float | None:
    text = "\n".join(
        _text(entry.get("responsibilities"))
        for entry in entries
        if entry.get("responsibilities")
    )
    if not text.strip():
        return None
    inferred = infer_family(text)
    return affinity(job_family, inferred) if inferred else 0.0


def assess_role(candidate: dict, job: dict, profile: dict | None = None) -> dict | None:
    """Return 0-100 relevance, or None when either side has no role data."""
    job_family = family(job.get("role_family"))
    if job_family is None:
        return None

    components: dict[str, float] = {}

    work = []
    for entry in _dicts(candidate.get("work_experience")):
        entry_family = family(entry.get("role_family"))
        if entry_family:
            # Weight by duration; an undated role counts as one month.
            years = derive_experience_years([entry]) or 1 / 12
            work.append((years, affinity(job_family, entry_family)))
    if work:
        components["work"] = sum(y * a for y, a in work) / sum(y for y, _ in work)

    responsibility = _responsibility_score(
        _dicts(candidate.get("work_experience")), job_family
    )
    if responsibility is not None:
        components["responsibilities"] = responsibility

    headline = family(candidate.get("headline_role_family"))
    if headline:
        components["title"] = affinity(job_family, headline)

    weights = {
        "work": settings.ROLE_WORK_WEIGHT,
        "title": settings.ROLE_TITLE_WEIGHT,
        "responsibilities": settings.ROLE_RESPONSIBILITY_WEIGHT,
    }
    total = sum(weights[name] for name in components)
    if total <= 0:
        return None

    score = sum(value * weights[name] for name, value in components.items()) / total
    return {
        "job_family": job_family,
        "score": round(score * 100, 2),
        "components": {name: round(v * 100, 2) for name, v in components.items()},
        "profile": profile,
    }


def assess_projects(candidate: dict, job_family: str | None) -> dict | None:
    """Score project role/domain relevance independently from work history."""
    target = family(job_family)
    if target is None:
        return None

    projects = _dicts(candidate.get("projects"))
    scores = []
    for project in projects:
        project_family = family(project.get("role_family"))
        if project_family is None:
            project_family = infer_family(
                "\n".join([
                    _text(project.get("name")),
                    _text(project.get("description")),
                    _text(project.get("technologies")),
                    _text(project.get("responsibilities")),
                ])
            )
        if project_family:
            scores.append(affinity(target, project_family))

    if not scores:
        return None
    return {
        "job_family": target,
        "score": round(sum(scores) / len(scores) * 100, 2),
        "project_count": len(projects),
        "classified_count": len(scores),
        "relevant_count": sum(score >= _RELEVANT_AFFINITY for score in scores),
    }


def assess_profile(profile: dict | None, job_family: str | None) -> dict | None:
    """Score designation/overview alignment independently from work history."""
    target = family(job_family)
    profile_family = family(profile.get("family")) if isinstance(profile, dict) else None
    if target is None or profile_family is None:
        return None
    return {
        "job_family": target,
        "profile_family": profile_family,
        "score": round(affinity(target, profile_family) * 100, 2),
        "source": profile.get("source"),
        "similarity": profile.get("similarity"),
    }


def relevant_work(work_experience: Any, job_family: str) -> list[dict] | None:
    """Roles relevant to the job, or None when no role has a family (old data)."""
    classified = [
        (entry, entry_family)
        for entry in _dicts(work_experience)
        if (entry_family := family(entry.get("role_family")))
    ]
    if not classified:
        return None
    return [
        entry for entry, entry_family in classified
        if affinity(job_family, entry_family) >= _RELEVANT_AFFINITY
    ]


def skill_usage_factor(matched_skills: list[str], candidate: dict) -> float:
    """Give partial credit to skills that are listed but not used in work or projects."""
    lines: list[str] = []
    for project in _dicts(candidate.get("projects")):
        lines.append(str(project.get("name") or ""))
        lines.append(str(project.get("description") or ""))
        responsibilities = project.get("responsibilities")
        if isinstance(responsibilities, list):
            lines.extend(str(item) for item in responsibilities)
        technologies = project.get("technologies")
        if isinstance(technologies, list):
            lines.append(", ".join(str(item) for item in technologies))
    for entry in _dicts(candidate.get("work_experience")):
        for key in ("responsibilities", "technologies"):
            values = entry.get(key)
            if isinstance(values, list):
                lines.extend(str(item) for item in values)

    usage_text = "\n".join(line for line in lines if line.strip())
    if not matched_skills:
        return 1.0
    if not usage_text:
        return settings.LISTED_ONLY_SKILL_CREDIT

    used = sum(
        1 for skill in matched_skills
        if any(
            find_skill_evidence(
                form,
                usage_text,
                settings.SKILL_FUZZY_MATCH_THRESHOLD,
                settings.SKILL_EVIDENCE_MAX_SPANS,
            )
            for form in (skill, *_PROVEN_BY.get(str(skill).strip().lower(), ()))
        )
    )
    listed_only = len(matched_skills) - used
    return (used + settings.LISTED_ONLY_SKILL_CREDIT * listed_only) / len(matched_skills)


def _relevance_score(evidence_json: str | None) -> float | None:
    try:
        evidence = json.loads(evidence_json)
    except (TypeError, ValueError):
        return None

    scores = []
    for key in ("role", "profile_alignment"):
        try:
            scores.append(float(evidence[key]["score"]))
        except (TypeError, ValueError, KeyError):
            continue
    return min(scores) if scores else None


def role_recommendation(evidence_json: str | None, overall: float) -> str | None:
    """Replacement recommendation for low role relevance, else None."""
    score = _relevance_score(evidence_json)
    if score is None or score >= settings.ROLE_REVIEW_THRESHOLD:
        return None
    if overall >= 50:
        return f"Moderate fit: role relevance {score:.0f}/100, review before interview."
    return (
        f"Weak fit: role relevance {score:.0f}/100, "
        "background does not match this role well."
    )


def role_gate_factor(evidence_json: str | None) -> float:
    """Multiplier for the overall score; 1.0 when there is no role data."""
    score = _relevance_score(evidence_json)
    if score is None:
        return 1.0
    floor = settings.ROLE_GATE_FLOOR
    return floor + (1 - floor) * score / 100


def role_overall_cap(evidence_json: str | None) -> float:
    """Cap overall score for role mismatch without multiplying the rule score twice."""
    score = _relevance_score(evidence_json)
    if score is None:
        return 100.0
    return min(
        100.0,
        max(
            settings.ROLE_OVERALL_CAP_FLOOR,
            score + settings.ROLE_OVERALL_CAP_BONUS,
        ),
    )