"""
Unit tests for the scoring-accuracy fixes (candidate 3 vs job 9002).
Pure functions only: no database, Redis, Groq or network access.
"""
import pytest

from app.config import settings
from app.parsers.skill_parser import (
    canonical_skill,
    extract_known_skills,
    merge_skills,
    normalize_skill,
)
from app.scoring.review_guard import reconcile_review_with_skill_facts
from app.scoring.rule_engine import (
    classify_experience,
    classify_skill_presence,
    detect_open_ended_experience,
    evaluate_location,
    experience_is_verified,
    score_experience,
    score_location,
    score_skills,
)

# Excerpts of candidate 3's real resume text.
RESUME_TEXT = """Vishal - MERN Developer
Professional Summary
Highly self-motivated with around 2+ years of experience in Mern Stack Development
Technical Details
HTML , CSS , JavaScript , React JS , Tailwind CSS , Boostrap, Node JS, Express JS
Database MongoDb
Others Postman, GitHub
2- Swabi - A rental Booking Application
Technologies: React JS, TailwindCss, Git.
Advanced Tools: Utilizing advanced React tools like Redux Toolkit to
streamline state management and enhance the overall functionality.
"""

# Skills exactly as stored for candidate 3 (extracted from the skills table only).
STALE_STORED_SKILLS = [
    "HTML", "CSS", "JavaScript", "React JS", "Tailwind CSS", "Bootstrap", "Node JS",
    "Express JS", "MongoDb", "Postman", "VS code", "Java", "Springboot",
]

# Job 9002 as stored.
JD_REQUIRED = ["HTML", "CSS", "JavaScript (ES6+)", "React", "JavaScript"]
JD_PREFERRED = ["Redux", "RESTful APIs", "Git", "Tailwind", "Material-UI"]


# ---- Fix 1/2/3: full-resume extraction, false-missing detection, normalization -------

def test_full_resume_scan_recovers_skills_missing_from_stored_list():
    merged = merge_skills(STALE_STORED_SKILLS, extract_known_skills(RESUME_TEXT))
    assert "Git" in merged
    assert "Redux" in merged  # "Redux Toolkit" in the Swabi project


def test_candidate_3_preferred_skills_are_not_falsely_missing():
    skills = merge_skills(STALE_STORED_SKILLS, extract_known_skills(RESUME_TEXT))
    result = score_skills(skills, JD_REQUIRED, JD_PREFERRED, candidate_text=RESUME_TEXT)

    assert result["missing"] == []
    assert {"Redux", "Git", "Tailwind"} <= set(result["matched_preferred"])
    assert "Material-UI" in result["missing_preferred"]


def test_javascript_qualifier_is_deduplicated():
    assert canonical_skill("JavaScript (ES6+)") == "JavaScript"
    assert merge_skills(["JavaScript (ES6+)", "JavaScript"]) == ["JavaScript"]

    skills = merge_skills(STALE_STORED_SKILLS, extract_known_skills(RESUME_TEXT))
    result = score_skills(skills, JD_REQUIRED, JD_PREFERRED, candidate_text=RESUME_TEXT)
    assert result["matched"] == ["HTML", "CSS", "JavaScript", "React"]


def test_real_alternatives_in_parentheses_are_preserved():
    assert canonical_skill("Selenium (or Playwright)") == "Selenium (or Playwright)"


def test_html5_and_css3_match_html_and_css():
    result = score_skills(["HTML5", "CSS3", "React.js"], ["HTML", "CSS", "React"])
    assert result["missing"] == []
    assert result["score"] == 100.0


def test_unknown_skill_is_found_in_resume_text_but_not_inside_other_words():
    found = score_skills(["Python"], ["Figma"], candidate_text="Designed screens in Figma and Sketch")
    assert found["matched"] == ["Figma"]
    assert found["matched_from_text"] == ["Figma"]

    not_found = score_skills([], ["Git"], candidate_text="digital transformation projects")
    assert not_found["missing"] == ["Git"]


def test_tailwind_css_and_tailwind_normalize_to_the_same_skill():
    assert normalize_skill(canonical_skill("Tailwind CSS")) == normalize_skill(canonical_skill("Tailwind"))


def test_classify_skill_presence_splits_job_skills():
    skills = merge_skills(STALE_STORED_SKILLS, extract_known_skills(RESUME_TEXT))
    present, absent = classify_skill_presence(skills, JD_REQUIRED + JD_PREFERRED, RESUME_TEXT)
    assert {"Redux", "Git", "Tailwind"} <= set(present)
    assert "Material-UI" in absent


# ---- Fix: preferred skills scoring -------------------------------------------------

def test_preferred_coverage_differentiates_candidates_with_all_required_skills():
    required = ["HTML", "CSS", "React"]
    preferred = ["Redux", "Git", "Tailwind", "Material-UI"]
    none_preferred = score_skills(["HTML", "CSS", "React"], required, preferred)
    some_preferred = score_skills(["HTML", "CSS", "React", "Git", "Redux"], required, preferred)
    all_preferred = score_skills(
        ["HTML", "CSS", "React", "Git", "Redux", "Tailwind", "Material-UI"], required, preferred
    )
    assert none_preferred["score"] < some_preferred["score"] < all_preferred["score"] == 100.0


def test_candidate_3_skills_score_with_default_weight():
    skills = merge_skills(STALE_STORED_SKILLS, extract_known_skills(RESUME_TEXT))
    result = score_skills(skills, JD_REQUIRED, JD_PREFERRED, candidate_text=RESUME_TEXT)
    # required 100% * 0.85 + preferred 3/5 (Redux, Git, Tailwind) * 0.15
    assert result["score"] == pytest.approx(94.0)


def test_skill_listed_as_required_and_preferred_counts_once_as_required():
    result = score_skills(["React"], ["React"], ["React", "Git"])
    assert result["matched"] == ["React"]
    assert result["missing_preferred"] == ["Git"]


# ---- Fix: experience parsing --------------------------------------------------------

def test_open_ended_experience_is_detected_from_resume_text():
    assert detect_open_ended_experience(RESUME_TEXT, 2) is True
    assert detect_open_ended_experience(RESUME_TEXT, 3) is False
    assert detect_open_ended_experience("2 years of experience", 2) is False
    assert detect_open_ended_experience(None, 2) is False


def test_experience_is_verified_only_with_dated_roles():
    undated = [{"company": None, "designation": "Frontend Developer", "duration": None}]
    dated = [{"company": "Acme", "designation": "Developer", "duration": "Jan 2023 - Dec 2024"}]
    assert experience_is_verified(undated) is False
    assert experience_is_verified(dated) is True
    assert experience_is_verified(dated + undated) is False
    assert experience_is_verified(None) is False


def test_experience_scores_reflect_confidence():
    assert score_experience(2, 0, 2) == 100.0
    assert score_experience(2, 0, 2, is_lower_bound=True) == 90.0
    assert score_experience(2, 0, 2, is_lower_bound=True, verified=False) == 90.0
    assert score_experience(1.5, 0, 2, verified=False) == 90.0
    assert score_experience(1, 0, 2, is_lower_bound=True) == 100.0  # well inside the range
    assert score_experience(None, 0, 2) == 50.0
    assert score_experience(5, None, None) == 100.0


def test_experience_result_label_is_independent_of_confidence_caps():
    assert classify_experience(2, 0, 2) == "within_range"
    assert classify_experience(None, 0, 2) == "unverifiable"
    assert classify_experience(0.5, 1, 3) == "underqualified"
    assert classify_experience(4, 1, 3) == "overqualified"


# ---- Fix: location confidence --------------------------------------------------------

def _loc(**overrides):
    args = dict(
        candidate_city="Noida", candidate_state="Uttar Pradesh", candidate_country="India",
        job_city="Noida", job_state="Uttar Pradesh", job_country="India",
        job_location_text="Noida, Uttar Pradesh, India", work_type="ONSITE",
    )
    args.update(overrides)
    return evaluate_location(**args)


def test_location_confidence_distinguishes_profile_only_from_corroborated():
    profile_only = _loc()
    assert (profile_only["score"], profile_only["tier"], profile_only["confidence"]) == (
        100.0, "exact_city", "profile_only"
    )
    corroborated = _loc(resume_text="Currently based in Noida, India")
    assert corroborated["confidence"] == "corroborated"


def test_location_matching_ignores_accents_and_uses_configured_aliases(monkeypatch):
    monkeypatch.setattr(settings, "LOCATION_ALIASES", '{"Gurgaon":"Gurugram"}')
    assert _loc(candidate_city="Jālaun", job_city="Jalaun")["tier"] == "exact_city"
    assert _loc(candidate_city="Gurgaon", job_city="Gurugram")["tier"] == "exact_city"


def test_missing_candidate_location_is_neutral_not_a_mismatch():
    result = _loc(candidate_city=None, candidate_state=None, candidate_country=None)
    assert result["tier"] == "no_data"
    assert result["confidence"] == "unknown"
    assert result["score"] == 30.0  # onsite neutral
    assert _loc(
        candidate_city=None, candidate_state=None, candidate_country=None, work_type="HYBRID"
    )["score"] == 50.0


def test_location_tiers_and_backward_compatible_wrapper():
    assert _loc(candidate_city="Meerut")["tier"] == "state_match"
    assert _loc(candidate_city="Mumbai", candidate_state="Maharashtra")["tier"] == "country_match"
    assert _loc(candidate_city="Mumbai", candidate_state="Maharashtra", candidate_country="UK")["tier"] == "mismatch"
    assert _loc(job_location_text="Remote", work_type="REMOTE")["score"] == 100.0
    assert score_location(
        "Noida", "Uttar Pradesh", "India", "Noida", "Uttar Pradesh", "India", "Noida", "ONSITE"
    ) == 100.0


# ---- Fix: inaccurate LLM review evidence ---------------------------------------------

def test_review_statements_contradicting_resume_facts_are_removed():
    present = ["Redux", "Git", "Tailwind", "React"]
    absent = ["Material-UI", "REST API"]
    strengths = [
        "Proficient in React and Tailwind CSS",
        "Hands-on experience with Material-UI",
    ]
    weaknesses = [
        "No explicit mention of Redux or Material\u2011UI, which are preferred UI libraries",
        "Git version\u2011control experience is not listed on the resume",
        "Professional work history lacks company details",
    ]
    skill_claims = [
        {"statement": strengths[0], "skill": "React", "claim": "present"},
        {"statement": strengths[0], "skill": "Tailwind", "claim": "present"},
        {"statement": strengths[1], "skill": "Material-UI", "claim": "present"},
        {"statement": weaknesses[0], "skill": "Redux", "claim": "missing"},
        {"statement": weaknesses[0], "skill": "Material-UI", "claim": "missing"},
        {"statement": weaknesses[1], "skill": "Git", "claim": "missing"},
    ]

    kept_strengths, kept_weaknesses = reconcile_review_with_skill_facts(
        strengths, weaknesses, present, absent, skill_claims
    )

    assert kept_strengths == ["Proficient in React and Tailwind CSS"]
    assert "Professional work history lacks company details" in kept_weaknesses
    assert not any("Redux" in w and "No explicit" in w for w in kept_weaknesses)
    assert not any("Git version" in w for w in kept_weaknesses)
    assert kept_weaknesses[-1] == "Job skills not found in the resume: Material-UI, REST API"


def test_review_is_untouched_when_it_agrees_with_the_facts():
    strengths = ["Strong React fundamentals"]
    weaknesses = ["No explicit mention of Material-UI"]
    assert reconcile_review_with_skill_facts(
        strengths,
        weaknesses,
        ["React"],
        ["Material-UI"],
        [
            {"statement": strengths[0], "skill": "React", "claim": "present"},
            {"statement": weaknesses[0], "skill": "Material-UI", "claim": "missing"},
        ],
    ) == (strengths, weaknesses)