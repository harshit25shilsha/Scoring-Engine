"""Classify the candidate profile (designation, overview) into a role family.

Uses the local embedding model, so it costs no Groq tokens and covers every
scored pair. Vectors are cached by EmbeddingService.
"""
import asyncio
import math
from functools import lru_cache

from app.config import settings
from app.config.logging import logger
from app.embeddings.embedding_service import EmbeddingService

FAMILY_DESCRIPTIONS = {
    "software_frontend": "frontend web developer building user interfaces with HTML, CSS, JavaScript and React",
    "software_backend": "backend software developer building APIs, services and databases",
    "software_fullstack": "full stack software developer working on both frontend and backend web applications",
    "mobile": "mobile app developer for Android and iOS",
    "qa_testing": "software quality assurance tester, test automation engineer, manual and automated testing",
    "data_analytics": "data analyst, data scientist or data engineer working with data, SQL and analytics",
    "devops_cloud": "devops or cloud engineer managing infrastructure, CI/CD pipelines and deployments",
    "design": "UI/UX or graphic designer creating user experience and visual design",
    "hr": "human resources professional managing employee relations, payroll, policies and onboarding",
    "talent_acquisition": "talent acquisition recruiter sourcing candidates and hiring for open positions",
    "business_analysis": "business analyst gathering requirements and analysing business processes",
    "finance_accounting": "finance and accounting professional handling bookkeeping, audits, taxation and financial reporting",
    "sales_business_development": "sales or business development executive generating leads and closing deals",
    "marketing": "marketing professional running campaigns, SEO, content and brand promotion",
    "operations_admin": "operations or administration executive managing office, logistics and process coordination",
    "project_product_management": "project manager or product manager planning delivery, roadmaps and stakeholders",
    "customer_support": "customer support or customer success executive helping customers resolve issues",
}


@lru_cache(maxsize=settings.PROFILE_ROLE_CACHE_SIZE)
def _classify_profile_family(
    designation: str | None,
    overview: str | None,
) -> dict | None:
    """Cached deterministic classification for a designation/overview pair."""
    texts = [
        (source, text.strip())
        for source, text in (("designation", designation or ""), ("overview", (overview or "")[:600]))
        if text.strip()
    ]
    if not texts:
        return None

    families = list(FAMILY_DESCRIPTIONS)
    inputs = [text for _, text in texts] + [FAMILY_DESCRIPTIONS[name] for name in families]
    vectors = EmbeddingService().generate_batch(inputs)
    family_vectors = vectors[len(texts):]
    best_match = None
    for (source, _), vector in zip(texts, vectors):
        similarity, family = max(
            (math.fsum(a * b for a, b in zip(vector, family_vector)), name)
            for name, family_vector in zip(families, family_vectors)
        )
        if similarity >= settings.PROFILE_FAMILY_MIN_SIMILARITY:
            match = {
                "family": family,
                "similarity": similarity,
                "source": source,
            }
            if source == "designation":
                return {
                    "family": match["family"],
                    "similarity": round(match["similarity"], 4),
                    "source": match["source"],
                }
            if best_match is None:
                best_match = match
    if best_match is not None:
        return {
            "family": best_match["family"],
            "similarity": round(best_match["similarity"], 4),
            "source": best_match["source"],
        }
    return None


async def classify_profile_family(
    designation: str | None,
    overview: str | None,
) -> dict | None:
    """Best family for the designation, else the overview; None on error."""
    try:
        return await asyncio.to_thread(
            _classify_profile_family,
            designation,
            overview,
        )
    except Exception as exc:
        # Never let this block scoring: the profile component is simply left out.
        logger.warning(f"[profile-role] classification failed: {exc}")
    return None