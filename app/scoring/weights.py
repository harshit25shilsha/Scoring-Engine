"""Rule-score weights by job category.

Starting values only: override per family or group with the CATEGORY_WEIGHTS
setting (a JSON object), the same way LOCATION_ALIASES works.
Example: CATEGORY_WEIGHTS={"hr": {"skills": 0.1, "experience": 0.35}}
"""
import json
from functools import lru_cache

from app.config import settings
from app.scoring.role_relevance import family

DIMENSIONS = (
    "skills", "experience", "education", "location", "role", "project",
    "profile", "stability", "progression",
)

_TECHNICAL_PROFILE = {
    "skills": 0.35, "experience": 0.15, "education": 0.05, "location": 0.10,
    "role": 0.15, "project": 0.10, "profile": 0.05,
    "stability": 0.03, "progression": 0.02,
}
_QA = {
    "skills": 0.30, "experience": 0.15, "education": 0.05, "location": 0.10,
    "role": 0.15, "project": 0.15, "profile": 0.05,
    "stability": 0.03, "progression": 0.02,
}
_DATA = {
    "skills": 0.30, "experience": 0.15, "education": 0.10, "location": 0.10,
    "role": 0.15, "project": 0.10, "profile": 0.05,
    "stability": 0.03, "progression": 0.02,
}
_DESIGN = {
    "skills": 0.20, "experience": 0.15, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.20, "profile": 0.05,
    "stability": 0.03, "progression": 0.02,
}
_BUSINESS = {
    "skills": 0.20, "experience": 0.25, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.05, "profile": 0.05,
    "stability": 0.07, "progression": 0.03,
}
_HR = {
    "skills": 0.15, "experience": 0.25, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.05, "profile": 0.10,
    "stability": 0.07, "progression": 0.03,
}
_FINANCE = {
    "skills": 0.25, "experience": 0.20, "education": 0.10, "location": 0.10,
    "role": 0.15, "project": 0.05, "profile": 0.05,
    "stability": 0.07, "progression": 0.03,
}
_SALES = {
    "skills": 0.15, "experience": 0.25, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.05, "profile": 0.10,
    "stability": 0.07, "progression": 0.03,
}
_MARKETING = {
    "skills": 0.20, "experience": 0.20, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.10, "profile": 0.05,
    "stability": 0.07, "progression": 0.03,
}
_OPERATIONS = {
    "skills": 0.15, "experience": 0.25, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.05, "profile": 0.10,
    "stability": 0.07, "progression": 0.03,
}
_PROJECT_PRODUCT = {
    "skills": 0.15, "experience": 0.25, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.10, "profile": 0.05,
    "stability": 0.07, "progression": 0.03,
}
_SUPPORT = {
    "skills": 0.15, "experience": 0.20, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.05, "profile": 0.15,
    "stability": 0.07, "progression": 0.03,
}
_BUSINESS_ANALYSIS = {
    "skills": 0.20, "experience": 0.25, "education": 0.05, "location": 0.10,
    "role": 0.20, "project": 0.10, "profile": 0.05,
    "stability": 0.03, "progression": 0.02,
}

_PROFILES = {
    "technical": _TECHNICAL_PROFILE,
    "business": _BUSINESS,
    "software_frontend": _TECHNICAL_PROFILE,
    "software_backend": _TECHNICAL_PROFILE,
    "software_fullstack": _TECHNICAL_PROFILE,
    "mobile": _TECHNICAL_PROFILE,
    "qa_testing": _QA,
    "data_analytics": _DATA,
    "devops_cloud": _TECHNICAL_PROFILE,
    "design": _DESIGN,
    "hr": _HR,
    "talent_acquisition": _HR,
    "business_analysis": _BUSINESS_ANALYSIS,
    "finance_accounting": _FINANCE,
    "sales_business_development": _SALES,
    "marketing": _MARKETING,
    "operations_admin": _OPERATIONS,
    "project_product_management": _PROJECT_PRODUCT,
    "customer_support": _SUPPORT,
}

_TECHNICAL_FAMILIES = frozenset({
    "software_frontend", "software_backend", "software_fullstack", "mobile",
    "devops_cloud", "data_analytics", "qa_testing",
})


@lru_cache(maxsize=8)
def _overrides(source: str) -> dict:
    data = json.loads(source or "{}")
    if not isinstance(data, dict):
        raise ValueError("CATEGORY_WEIGHTS must be a JSON object")
    return data


def category_weights(job_family: str | None) -> dict[str, float]:
    """Weights for every scoring dimension; inactive dimensions are dropped later."""
    job_family = family(job_family)
    if job_family is None:
        # No role family on the job (not reprocessed yet): the configured weights.
        return {
            "skills": settings.SKILLS_WEIGHT,
            "experience": settings.EXPERIENCE_WEIGHT,
            "education": settings.EDUCATION_WEIGHT,
            "location": settings.LOCATION_WEIGHT,
            "role": 0.0,
            "project": settings.PROJECT_WEIGHT,
            "profile": settings.PROFILE_WEIGHT,
            "stability": settings.STABILITY_WEIGHT,
            "progression": settings.PROGRESSION_WEIGHT,
        }

    group = "technical" if job_family in _TECHNICAL_FAMILIES else "business"
    weights = dict(_PROFILES.get(job_family, _PROFILES[group]))
    overrides = _overrides(settings.CATEGORY_WEIGHTS)
    for key in (group, job_family):
        weights.update({
            name: float(value)
            for name, value in (overrides.get(key) or {}).items()
            if name in DIMENSIONS
        })
    return weights