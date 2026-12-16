from typing import Any

from app.parsers.skill_parser import canonical_skill, normalize_skill, skill_in_text


def _as_text_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item.strip()]


def _statement_claims(value: Any) -> dict[str, list[tuple[str, str]]]:
    if not isinstance(value, list):
        return {}
    claims: dict[str, list[tuple[str, str]]] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        statement = item.get("statement")
        skill = item.get("skill")
        claim = item.get("claim")
        if not all(isinstance(part, str) and part.strip() for part in (statement, skill, claim)):
            continue
        normalized_claim = claim.strip().casefold()
        if normalized_claim not in {"present", "missing"}:
            continue
        key = normalize_skill(statement)
        claims.setdefault(key, []).append((normalize_skill(canonical_skill(skill)), normalized_claim))
    return claims


def reconcile_review_with_skill_facts(
    strengths: Any,
    weaknesses: Any,
    present_skills: list[str],
    absent_skills: list[str],
    skill_claims: Any = None,
) -> tuple[list[str], list[str]]:
    """Keep skill claims only when their structured claim agrees with rule evidence."""
    present = {normalize_skill(canonical_skill(skill)) for skill in present_skills}
    absent = {normalize_skill(canonical_skill(skill)) for skill in absent_skills}
    all_job_skills = list(present_skills) + list(absent_skills)
    claims_by_statement = _statement_claims(skill_claims)

    def filter_statements(statements: Any, expected_claim: str) -> tuple[list[str], bool]:
        kept: list[str] = []
        dropped = False
        for statement in _as_text_list(statements):
            mentioned = [
                (normalize_skill(canonical_skill(skill)), skill)
                for skill in all_job_skills
                if skill_in_text(skill, normalize_skill(statement))
            ]
            claims = claims_by_statement.get(normalize_skill(statement), [])
            if not mentioned and not claims:
                kept.append(statement)
                continue

            by_skill = {skill: claim for skill, claim in claims}
            fact_skills = present if expected_claim == "present" else absent
            claim_skills = set(by_skill)
            mentioned_skills = {skill for skill, _ in mentioned}
            contradicted = (
                not claim_skills
                or not claim_skills <= fact_skills
                or any(claim != expected_claim for claim in by_skill.values())
                or not mentioned_skills <= claim_skills
            )
            if contradicted:
                dropped = True
            else:
                kept.append(statement)
        return kept, dropped

    kept_strengths, dropped_strength = filter_statements(strengths, "present")
    kept_weaknesses, dropped_weakness = filter_statements(weaknesses, "missing")

    if (dropped_strength or dropped_weakness) and absent_skills:
        kept_weaknesses.append(
            "Job skills not found in the resume: " + ", ".join(absent_skills)
        )

    return kept_strengths, kept_weaknesses
