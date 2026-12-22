import json
import re
import unicodedata
from collections.abc import Sequence
from datetime import date, datetime
from functools import lru_cache
from typing import Any
from app.config import settings
from app.parsers.skill_parser import (
    canonical_skill,
    find_skill_evidence,
    merge_skills,
    normalize_skill,
)

def _normalize(text: Any) -> str:
    return normalize_skill(canonical_skill(text))


def _extract_alternatives(skill_phrase: str) -> list[str]:
    skill_phrase = _normalize(skill_phrase)
    if not skill_phrase:
        return []
    
    base = re.sub(r"\(.*?\)", "", skill_phrase).strip()
    tokens = [base] if base else []

    paren_match = re.search(r"\((.*?)\)", skill_phrase)
    if paren_match:
        inner = paren_match.group(1)
        inner = re.sub(r"\bor\b|\band\b", ",", inner, flags=re.IGNORECASE)
        parts = [p.strip() for p in inner.split(",") if p.strip()]
        tokens.extend(parts)

    return [_normalize(t) for t in tokens if t]


def _skill_matches(candidate_skills: Sequence[object], required_skill: str) -> bool:
    candidate_norm = [_normalize(s) for s in candidate_skills if _normalize(s)]
    alternatives = _extract_alternatives(required_skill)

    for alt in alternatives:
        for cand in candidate_norm:
            if _tokens_match(alt, cand):
                return True
    return False


def _tokens_match(alt: str, cand: str) -> bool:
    """
    Exact match, or one is a whole-word-bounded substring of the other —
    e.g. 'react' matches inside 'react native' (word boundary respected),
    but 'java' does NOT match inside 'javascript' (no word boundary there).
    """
    if alt == cand:
        return True

    # word-boundary-aware substring check using regex, not raw `in`
    pattern = r'\b' + re.escape(alt) + r'\b'
    if re.search(pattern, cand):
        return True

    pattern = r'\b' + re.escape(cand) + r'\b'
    if re.search(pattern, alt):
        return True

    return False


def _skill_key(skill: str) -> str:
    return normalize_skill(canonical_skill(skill))


def skill_presence(
    candidate_skills: Sequence[object],
    skill: str,
    candidate_text: str = "",
    semantic_matches: dict[str, str] | None = None,
    text_evidence: dict[str, str] | None = None,
) -> str | None:
    """Return the strongest source supporting a skill, if any."""
    if _skill_matches(candidate_skills, skill):
        return "skills"
    if text_evidence and _skill_key(skill) in text_evidence:
        return "text"
    if semantic_matches and _skill_key(skill) in semantic_matches:
        return "semantic"
    if candidate_text and find_skill_evidence(
        skill,
        candidate_text,
        settings.SKILL_FUZZY_MATCH_THRESHOLD,
        settings.SKILL_EVIDENCE_MAX_SPANS,
    ):
        return "text"
    return None


def classify_skill_presence(
    candidate_skills: list[str],
    job_skills: list[str],
    candidate_text: str | None = None,
    semantic_matches: dict[str, str] | None = None,
    text_evidence: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Splits job skills into (present, absent) using the same logic as score_skills."""
    present, absent = [], []
    for skill in merge_skills(job_skills or []):
        if skill_presence(
            candidate_skills, skill, candidate_text or "", semantic_matches, text_evidence
        ):
            present.append(skill)
        else:
            absent.append(skill)
    return present, absent


def score_skills(
    candidate_skills: Sequence[object],
    required_skills: Sequence[object],
    preferred_skills: Sequence[object] | None = None,
    extraction_uncertain: bool = False,
    candidate_text: str | None = None,
    preferred_weight: float | None = None,
    semantic_matches: dict[str, str] | None = None,
    text_evidence: dict[str, str] | None = None,
) -> dict:
    # Canonicalize + dedupe so "JavaScript (ES6+)" and "JavaScript" count once, and a
    # skill listed as both required and preferred counts as required only.
    required_skills = merge_skills(required_skills or [])
    required_keys = {_normalize(skill) for skill in required_skills}
    preferred_skills = [
        skill for skill in merge_skills(preferred_skills or [])
        if _normalize(skill) not in required_keys
    ]

    if not required_skills and not preferred_skills:
        return {
            "score": (
                settings.SKILL_UNCERTAIN_SCORE if extraction_uncertain else 100.0
            ),
            "matched": [],
            "missing": [],
            "matched_preferred": [],
            "missing_preferred": [],
            "matched_from_text": [],
            "evidence": {},
            "confidence": (
                "low_extraction" if extraction_uncertain else "no_requirement_stated"
            ),
        }

    matched, missing, matched_from_text = [], [], []
    evidence: dict[str, str] = {}
    for skill in required_skills:
        source = skill_presence(
            candidate_skills, skill, candidate_text or "", semantic_matches, text_evidence
        )
        if source is None:
            missing.append(skill)
        else:
            matched.append(skill)
            if source == "text":
                matched_from_text.append(skill)
            span = (text_evidence or {}).get(_skill_key(skill))
            if span:
                evidence[skill] = span
            elif candidate_text:
                lexical_span = find_skill_evidence(
                    skill,
                    candidate_text,
                    settings.SKILL_FUZZY_MATCH_THRESHOLD,
                    settings.SKILL_EVIDENCE_MAX_SPANS,
                )
                if lexical_span:
                    evidence[skill] = lexical_span

    required_pct = (len(matched) / len(required_skills) * 100) if required_skills else 100.0

    matched_preferred, missing_preferred = [], []
    for skill in preferred_skills:
        source = skill_presence(
            candidate_skills, skill, candidate_text or "", semantic_matches, text_evidence
        )
        if source is None:
            missing_preferred.append(skill)
        else:
            matched_preferred.append(skill)
            if source == "text":
                matched_from_text.append(skill)
            span = (text_evidence or {}).get(_skill_key(skill))
            if span:
                evidence[skill] = span
            elif candidate_text:
                lexical_span = find_skill_evidence(
                    skill,
                    candidate_text,
                    settings.SKILL_FUZZY_MATCH_THRESHOLD,
                    settings.SKILL_EVIDENCE_MAX_SPANS,
                )
                if lexical_span:
                    evidence[skill] = lexical_span

    # Preferred coverage owns a fixed share of the score, so it can still differentiate
    # candidates who meet every required skill (the old additive bonus was clipped away
    # at 100 for exactly those candidates).
    if preferred_skills and required_skills:
        weight = settings.PREFERRED_SKILLS_WEIGHT if preferred_weight is None else preferred_weight
        weight = min(max(weight, 0.0), settings.PREFERRED_SKILLS_WEIGHT_MAX)
        preferred_pct = (len(matched_preferred) / len(preferred_skills)) * 100
        score = required_pct * (1 - weight) + preferred_pct * weight
    elif preferred_skills:
        score = (len(matched_preferred) / len(preferred_skills)) * 100
    else:
        score = required_pct

    return {
        "score": round(min(100.0, score), 2),
        "matched": matched,
        "missing": missing,
        "matched_preferred": matched_preferred,
        "missing_preferred": missing_preferred,
        "matched_from_text": matched_from_text,
        "evidence": evidence,
        "confidence": "matched",
    }


_OPEN_ENDED_EXPERIENCE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)"
    r"|(?:over|more than|at least|minimum of)\s+(\d+(?:\.\d+)?)\s*(?:years?|yrs?)"
    r"|(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\s+or\s+more",
    re.IGNORECASE,
)


def detect_open_ended_experience(text: str | None, candidate_years: Any) -> bool:
    """
    True when the resume states the candidate's total experience as a lower bound
    ("2+ years", "over 2 years") and that stated figure equals the extracted value.
    """
    if not text or candidate_years is None:
        return False
    try:
        years = float(candidate_years)
    except (TypeError, ValueError):
        return False
    for match in _OPEN_ENDED_EXPERIENCE_RE.finditer(text):
        value = next((g for g in match.groups() if g is not None), None)
        if value is not None and abs(float(value) - years) < 0.01:
            return True
    return False


def experience_is_verified(work_experience: Any) -> bool:
    """True only when every non-empty work entry has a parseable dated interval."""
    if not isinstance(work_experience, list):
        return False
    entries = [
        entry for entry in work_experience
        if isinstance(entry, dict)
        and any(str(entry.get(field) or "").strip() for field in (
            "company", "designation", "title", "duration", "start_date", "end_date",
            "start", "end",
        ))
    ]
    return bool(entries) and all(_experience_interval(entry) is not None for entry in entries)


_MONTHS = {
    month.casefold(): index for index, month in enumerate(
        ("January", "February", "March", "April", "May", "June",
         "July", "August", "September", "October", "November", "December"), 1
    )
}
_MONTHS.update({name[:3].casefold(): number for name, number in _MONTHS.items()})


def _parse_month(value: Any, end_of_period: bool = False) -> tuple[int, int] | None:
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.year, value.month
    text = str(value).strip().casefold()
    text = re.sub(r"\b([a-z]{3})\.", r"\1", text)
    iso_date = re.match(r"^(\d{4})-(\d{2})-\d{2}$", text)
    if iso_date:
        year, month = map(int, iso_date.groups())
        return (year, month) if 1 <= month <= 12 else None
    if re.fullmatch(r"\d{4}", text):
        return int(text), 12 if end_of_period else 1
    match = re.fullmatch(r"(\d{1,2})[/-](\d{4})", text)
    if match:
        month, year = map(int, match.groups())
        return (year, month) if 1 <= month <= 12 else None
    match = re.fullmatch(r"(\d{4})[-/](\d{1,2})", text)
    if match:
        year, month = map(int, match.groups())
        return (year, month) if 1 <= month <= 12 else None
    match = re.fullmatch(r"([a-z]+)[,\s]+(\d{4})", text)
    if match and match.group(1) in _MONTHS:
        return int(match.group(2)), _MONTHS[match.group(1)]
    match = re.fullmatch(r"(\d{4})\s+([a-z]+)", text)
    if match and match.group(2) in _MONTHS:
        return int(match.group(1)), _MONTHS[match.group(2)]
    return None


def _experience_interval(
    entry: Any, as_of: date | None = None
) -> tuple[int, int] | None:
    if not isinstance(entry, dict):
        return None
    as_of = as_of or date.today()
    start = _parse_month(entry.get("start_date") or entry.get("start"))
    end_value = entry.get("end_date") or entry.get("end")
    end = _parse_month(end_value, end_of_period=True)
    if end is None and str(end_value or "").strip().casefold() in {
        "present", "current", "now", "ongoing"
    }:
        end = (as_of.year, as_of.month)

    if start is None or end is None:
        duration = str(entry.get("duration") or "").strip()
        match = re.search(
            r"(.+?)\s*(?:-|–|—|\bto\b)\s*(.+)", duration, flags=re.IGNORECASE
        )
        if match:
            start = start or _parse_month(match.group(1))
            right = match.group(2).strip()
            end = end or (
                (as_of.year, as_of.month)
                if right.casefold() in {"present", "current", "now", "ongoing"}
                else _parse_month(right, end_of_period=True)
            )

    if start is None or end is None:
        return None
    start_index = start[0] * 12 + start[1] - 1
    end_index = end[0] * 12 + end[1] - 1
    return (start_index, end_index) if end_index >= start_index else None


def derive_experience_years(
    work_experience: Any,
    stated_years: Any = None,
    resume_text: str | None = None,
    as_of: date | None = None,
    stated_is_lower_bound: bool = False,
) -> float | None:
    """Union dated work intervals so concurrent jobs do not double-count time."""
    intervals = sorted(
        interval for interval in (
            _experience_interval(entry, as_of) for entry in (work_experience or [])
        ) if interval is not None
    ) if isinstance(work_experience, list) else []

    total_months = 0
    if intervals:
        current_start, current_end = intervals[0]
        for start, end in intervals[1:]:
            if start <= current_end + 1:
                current_end = max(current_end, end)
            else:
                total_months += current_end - current_start + 1
                current_start, current_end = start, end
        total_months += current_end - current_start + 1
        dated_years = total_months / 12
        if stated_is_lower_bound or detect_open_ended_experience(resume_text, stated_years):
            try:
                return max(dated_years, float(stated_years))
            except (TypeError, ValueError):
                return dated_years
        return dated_years

    try:
        return float(stated_years) if stated_years is not None else None
    except (TypeError, ValueError):
        return None


def classify_experience(
    candidate_years: float | None,
    min_years: float | None,
    max_years: float | None,
) -> str:
    if min_years is None and max_years is None:
        return "within_range"
    if candidate_years is None:
        return "unverifiable"
    if min_years is not None and candidate_years < min_years:
        return "underqualified"
    if max_years is not None and candidate_years > max_years:
        return "overqualified"
    return "within_range"


def score_experience(
    candidate_years: float | None,
    min_years: float | None,
    max_years: float | None,
    *,
    is_lower_bound: bool = False,
    verified: bool = True,
) -> float:
    if min_years is None and max_years is None:
        return 100.0
    if candidate_years is None:
        return settings.EXPERIENCE_UNVERIFIABLE_SCORE

    if (min_years is None or candidate_years >= min_years) and (
        max_years is None or candidate_years <= max_years
    ):
        score = 100.0
    elif min_years is not None and candidate_years < min_years:
        shortfall = min_years - candidate_years
        score = max(0.0, 100 - shortfall * settings.EXPERIENCE_SHORTFALL_PENALTY_PER_YEAR)
    else:
        # overqualified case
        excess = candidate_years - max_years
        score = max(0.0, 100 - excess * settings.EXPERIENCE_OVERQUALIFIED_PENALTY_PER_YEAR)

    # "2+ years" sitting at a JD maximum of 2 may really be above the range.
    if is_lower_bound and max_years is not None and candidate_years >= max_years:
        score = min(score, settings.EXPERIENCE_LOWER_BOUND_AT_MAX_CAP)

    # A stated total with no dated roles behind it is self-declared, not verified.
    if not verified:
        score = min(score, settings.EXPERIENCE_UNVERIFIED_CAP)

    return score


def score_education(candidate_education: list[dict], required_education: list[str]) -> float:
    required_education = [requirement for requirement in required_education if _normalize(requirement)]
    if not required_education:
        return 100.0
    if not candidate_education:
        return settings.EDUCATION_UNVERIFIABLE_SCORE

    candidate_degrees = [
        _normalize(e.get("degree", "") if isinstance(e, dict) else e)
        for e in candidate_education
    ]
    candidate_degrees = [degree for degree in candidate_degrees if degree]

    for requirement in required_education:
        req_norm = _normalize(requirement)
        for degree in candidate_degrees:
            if req_norm in degree or degree in req_norm:
                return 100.0

    return settings.EDUCATION_UNVERIFIABLE_SCORE


def _fold_place(place: Any) -> str:
    text = unicodedata.normalize("NFKD", str(place or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^\w\s]", " ", text.casefold())
    return re.sub(r"\s+", " ", text).strip()


@lru_cache(maxsize=32)
def _location_alias_map(source: str) -> dict[str, str]:
    aliases = json.loads(source or "{}")
    if not isinstance(aliases, dict):
        raise ValueError("LOCATION_ALIASES must be a JSON object")
    return {
        _fold_place(alias): _fold_place(canonical)
        for alias, canonical in aliases.items()
    }


def _norm_place(value: Any) -> str:
    text = _fold_place(value)
    return _location_alias_map(settings.LOCATION_ALIASES).get(text, text)


def has_location_requirement(
    job_city: str | None,
    job_state: str | None,
    job_country: str | None,
    job_location_text: str | None,
    work_type: str | None,
) -> bool:
    place_text = re.sub(
        r"\b(?:remote|hybrid|on[\s-]?site|in[\s-]?person|work from home)\b",
        " ",
        str(job_location_text or ""),
        flags=re.IGNORECASE,
    )
    return bool(
        job_city or job_state or job_country or place_text.strip()
        or re.search(r"\bremote\b", str(work_type or ""), flags=re.IGNORECASE)
    )


def evaluate_location(
    candidate_city: str | None, candidate_state: str | None, candidate_country: str | None,
    job_city: str | None, job_state: str | None, job_country: str | None,
    job_location_text: str | None, work_type: str | None,
    resume_text: str | None = None,
) -> dict:
    """
    Returns {"score", "tier", "confidence"}.

    confidence:
      high          - remote role (location is irrelevant)
      corroborated  - the matched place is also mentioned in the resume text
      profile_only  - the match rests on the candidate profile fields alone
      unknown       - location data is missing on either side (neutral score, not a mismatch)
    """
    combined_location_text = f"{job_location_text or ''} {work_type or ''}".casefold()
    remote = bool(re.search(r"\bremote\b", combined_location_text))
    if remote:
        return {
            "score": settings.LOCATION_REMOTE_SCORE,
            "tier": "remote",
            "confidence": "high",
        }

    c_city, c_state, c_country = (
        _norm_place(candidate_city), _norm_place(candidate_state), _norm_place(candidate_country)
    )
    j_city, j_state, j_country = (
        _norm_place(job_city), _norm_place(job_state), _norm_place(job_country)
    )
    is_onsite = bool(re.search(r"\b(on[\s-]?site|in[\s-]?person)\b", str(work_type or ""), re.I))
    neutral = (
        settings.LOCATION_ONSITE_UNKNOWN_SCORE if is_onsite
        else settings.LOCATION_UNKNOWN_SCORE
    )

    # Missing data is not evidence of a mismatch.
    job_place_text = re.sub(
        r"\b(?:remote|hybrid|on[\s-]?site|in[\s-]?person|work from home)\b",
        " ",
        _norm_place(job_location_text),
        flags=re.IGNORECASE,
    ).strip()
    if not (c_city or c_state or c_country) or not (
        j_city or j_state or j_country or job_place_text
    ):
        return {"score": neutral, "tier": "no_data", "confidence": "unknown"}

    haystack = f" {_norm_place(resume_text)} " if resume_text else ""
    job_text = _norm_place(job_location_text)
    job_regions = [
        _norm_place(part) for part in re.split(
            r"[;|/\n]|\s+\b(?:or|and)\b\s+",
            " ".join(filter(None, (job_city, job_state, job_country, job_location_text))),
            flags=re.IGNORECASE,
        ) if _norm_place(part)
    ]

    def confidence_for(place: str) -> str:
        return "corroborated" if haystack and f" {place} " in haystack else "profile_only"

    city_match = bool(c_city and (
        c_city == j_city
        or any(c_city == place or re.search(r"(?<!\w)" + re.escape(c_city) + r"(?!\w)", place)
               for place in job_regions)
        or re.search(r"(?<!\w)" + re.escape(c_city) + r"(?!\w)", job_text)
    ))
    if city_match:
        return {
            "score": settings.LOCATION_EXACT_MATCH_SCORE,
            "tier": "exact_city",
            "confidence": confidence_for(c_city),
        }
    region_match = bool(c_state and (
        c_state == j_state
        or any(c_state == place or re.search(r"(?<!\w)" + re.escape(c_state) + r"(?!\w)", place)
               for place in job_regions)
        or re.search(r"(?<!\w)" + re.escape(c_state) + r"(?!\w)", job_text)
    ))
    if region_match:
        return {
            "score": settings.LOCATION_REGION_MATCH_SCORE,
            "tier": "state_match",
            "confidence": confidence_for(c_state),
        }

    country_match = bool(c_country and (
        c_country == j_country
        or re.search(r"(?<!\w)" + re.escape(c_country) + r"(?!\w)", job_text)
    ))
    if country_match:
        return {
            "score": settings.LOCATION_SAME_COUNTRY_SCORE,
            "tier": "country_match",
            "confidence": "profile_only",
        }

    return {
        "score": (
            settings.LOCATION_ONSITE_MISMATCH_SCORE if is_onsite
            else settings.LOCATION_MISMATCH_SCORE
        ),
        "tier": "mismatch",
        "confidence": "profile_only",
    }


def score_location(
    candidate_city: str | None, candidate_state: str | None, candidate_country: str | None,
    job_city: str | None, job_state: str | None, job_country: str | None,
    job_location_text: str | None, work_type: str | None,
) -> float:
    return evaluate_location(
        candidate_city, candidate_state, candidate_country,
        job_city, job_state, job_country,
        job_location_text, work_type,
    )["score"]


def combine_weighted_scores(
    dimensions: list[tuple[float, float]],
) -> float:
    """Combine only active dimensions, renormalizing their configured weights."""
    total_weight = sum(weight for _, weight in dimensions)
    if total_weight <= 0:
        return settings.NO_ACTIVE_DIMENSIONS_SCORE
    return sum(score * weight for score, weight in dimensions) / total_weight