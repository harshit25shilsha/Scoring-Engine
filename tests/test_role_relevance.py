"""Pure-function tests: no database, Redis, Groq or network access."""
import json
from datetime import date

import pytest

from app.config import settings
from app.scoring import profile_role
from app.scoring.employment import assess_employment
from app.scoring.role_relevance import (
    assess_role,
    assess_projects,
    assess_profile,
    role_overall_cap,
    role_recommendation,
    skill_usage_factor,
)
from app.scoring.weights import category_weights

AS_OF = date(2026, 12, 1)
FRONTEND_JOB = {"role_family": "software_frontend"}


def _candidate(family, headline=None):
    return {
        "work_experience": [
            {"role_family": family, "start_date": "Jan 2020", "end_date": "Dec 2023"}
        ],
        "projects": [],
        "headline_role_family": headline or family,
    }


def test_talent_acquisition_does_not_match_a_software_job():
    role = assess_role(_candidate("talent_acquisition"), FRONTEND_JOB)

    assert role["score"] == 0.0
    evidence = json.dumps({"role": role})
    assert role_overall_cap(evidence) == 35.0
    assert "Weak fit" in role_recommendation(evidence, overall=10)


def test_qa_tester_scores_low_for_a_frontend_job():
    role = assess_role(_candidate("qa_testing"), FRONTEND_JOB)

    assert role["score"] == 25.0
    assert role_overall_cap(json.dumps({"role": role})) == 55.0


def test_frontend_developer_is_not_penalized():
    role = assess_role(_candidate("software_frontend"), FRONTEND_JOB)

    assert role["score"] == 100.0
    evidence = json.dumps({"role": role})
    assert role_overall_cap(evidence) == 100.0
    assert role_recommendation(evidence, overall=90) is None


def test_profile_alignment_is_separate_from_resume_headline():
    candidate = _candidate("software_frontend", headline="software_frontend")
    role = assess_role(candidate, FRONTEND_JOB, {"family": "qa_testing", "similarity": 0.6})
    profile = assess_profile(
        {"family": "qa_testing", "similarity": 0.6}, "software_frontend"
    )

    assert role["score"] == 100.0
    assert profile["score"] == 25.0


def test_unknown_role_family_means_no_role_assessment():
    assert assess_role(_candidate("qa_testing"), {"role_family": None}) is None
    assert assess_role(_candidate("qa_testing"), {"role_family": "other"}) is None


def test_responsibilities_add_role_context_without_skill_counting():
    candidate = _candidate("qa_testing", headline="qa_testing")
    candidate["work_experience"][0]["responsibilities"] = [
        "Designed Selenium test automation"
    ]

    role = assess_role(candidate, FRONTEND_JOB)

    assert role["components"]["work"] == 25.0
    assert role["components"]["responsibilities"] == 25.0
    assert role["components"]["title"] == 25.0


def test_project_relevance_is_scored_separately():
    candidate = {
        "projects": [
            {
                "name": "React dashboard",
                "description": "Built a React component",
                "role_family": "software_frontend",
            },
            {
                "name": "Automation suite",
                "description": "Built Selenium tests",
                "role_family": "qa_testing",
            },
        ]
    }

    project = assess_projects(candidate, "software_frontend")

    assert project["score"] == 62.5
    assert project["project_count"] == 2
    assert project["relevant_count"] == 1


def test_project_role_can_be_inferred_from_description():
    project = assess_projects(
        {"projects": [{"name": "React dashboard", "description": "React components"}]},
        "software_frontend",
    )

    assert project["score"] == 100.0


def test_profile_alignment_handles_exact_and_mismatch():
    assert assess_profile(
        {"family": "software_frontend", "source": "designation"},
        "software_frontend",
    )["score"] == 100.0
    assert assess_profile(
        {"family": "qa_testing", "source": "overview"},
        "software_frontend",
    )["score"] == 25.0
    assert assess_profile(None, "software_frontend") is None


def test_profile_mismatch_caps_score_when_role_evidence_is_missing():
    evidence = json.dumps({"profile_alignment": {"score": 0.0}})

    assert role_overall_cap(evidence) == 35.0
    assert "Weak fit" in role_recommendation(evidence, overall=35)


def test_profile_mismatch_caps_score_even_when_work_role_is_relevant():
    evidence = json.dumps({
        "role": {"score": 100.0},
        "profile_alignment": {"score": 0.0},
    })

    assert role_overall_cap(evidence) == 35.0


def test_skills_used_in_work_and_projects_receive_full_credit():
    candidate = {
        "work_experience": [
            {"responsibilities": ["Built a React user interface"]}
        ],
        "projects": [
            {"technologies": ["SQL"], "responsibilities": ["Wrote reports"]}
        ],
    }

    assert skill_usage_factor(["React", "SQL"], candidate) == 1.0
    assert skill_usage_factor(["React", "SQL"], {
        "work_experience": [{"responsibilities": ["Built a React user interface"]}],
        "projects": [],
    }) == pytest.approx(0.75)
    assert skill_usage_factor(["React"], {
        "work_experience": [],
        "projects": [],
    }) == pytest.approx(settings.LISTED_ONLY_SKILL_CREDIT)


def test_job_hopping_is_penalized():
    jobs = [
        {"company": "A", "start_date": "Jan 2022", "end_date": "Apr 2022"},
        {"company": "B", "start_date": "May 2022", "end_date": "Aug 2022"},
        {"company": "C", "start_date": "Sep 2022", "end_date": "Dec 2022"},
    ]

    result = assess_employment({"work_experience": jobs}, as_of=AS_OF)

    assert result["short_stints"] == 3
    # 3 short stints (45), 47 trailing months at half weight (23.5),
    # and two switches in one year (10).
    assert result["stability_score"] == 21.5
    assert result["job_change_frequency"] == 2.0
    assert result["frequency_penalty"] == 10.0


def test_stable_candidate_is_not_penalized():
    jobs = [{"company": "A", "start_date": "Jan 2019", "end_date": "Present"}]

    result = assess_employment({"work_experience": jobs}, as_of=AS_OF)

    assert result["stability_score"] == 100.0
    assert result["gaps"] == []
    assert result["progression"] is None


def test_gap_between_jobs_is_detected():
    jobs = [
        {"company": "A", "start_date": "Jan 2018", "end_date": "Dec 2019"},
        {"company": "B", "start_date": "Jan 2021", "end_date": "Present"},
    ]

    result = assess_employment({"work_experience": jobs}, as_of=AS_OF)

    assert result["gaps"] == [{"type": "between_jobs", "months": 12}]
    assert result["stability_score"] == 88.0


def test_internship_and_study_are_not_job_hopping():
    candidate = {
        "work_experience": [
            {
                "company": "Mind Harmonics", "designation": "Web Developer Intern",
                "start_date": "Jan 2023", "end_date": "July 2023",
            }
        ],
        "education": [{"degree": "B.Tech", "year": "Aug 2020 \u2013 June 2024"}],
    }

    result = assess_employment(candidate, as_of=AS_OF)

    assert result["short_stints"] == 0
    assert result["gaps"] == [{"type": "since_last_activity", "months": 29}]
    assert result["stability_score"] == 85.5


def test_progression_follows_seniority():
    jobs = [
        {"company": "A", "start_date": "Jan 2015", "end_date": "Dec 2018", "seniority": "junior"},
        {"company": "B", "start_date": "Jan 2019", "end_date": "Present", "seniority": "senior"},
    ]

    result = assess_employment({"work_experience": jobs}, as_of=AS_OF)

    assert result["progression"] == "growth"
    assert result["progression_score"] == 100.0


def test_no_dates_and_no_education_means_no_employment_assessment():
    assert assess_employment({"work_experience": [{"company": "A"}]}, as_of=AS_OF) is None


def test_overlapping_jobs_and_undated_roles_do_not_error():
    result = assess_employment(
        {
            "work_experience": [
                {"company": "A", "start_date": "Jan 2020", "end_date": "Dec 2022"},
                {"company": "B", "start_date": "Jun 2021", "end_date": "Dec 2023"},
                {"company": "C"},
            ]
        },
        as_of=AS_OF,
    )

    assert result["gaps"] == [{"type": "since_last_activity", "months": 35}]
    assert result["avg_tenure_months"] == 33.5


def test_no_work_history_with_education_is_not_an_error():
    result = assess_employment(
        {"education": [{"degree": "B.Tech", "year": "2024"}]},
        as_of=AS_OF,
    )

    assert result is not None
    assert result["avg_tenure_months"] is None


def test_category_weights_differ_by_category_and_fall_back_to_settings():
    assert category_weights("software_frontend")["skills"] == 0.35
    assert category_weights("hr")["skills"] == 0.15
    assert category_weights("finance_accounting")["education"] == 0.10
    assert category_weights("marketing")["experience"] == 0.20
    assert category_weights("operations_admin")["skills"] == 0.15
    assert category_weights("project_product_management")["project"] == 0.10
    assert category_weights("customer_support")["profile"] == 0.15
    assert category_weights(None)["skills"] == settings.SKILLS_WEIGHT
    assert category_weights(None)["project"] == settings.PROJECT_WEIGHT
    assert category_weights(None)["profile"] == settings.PROFILE_WEIGHT
    assert category_weights("other")["skills"] == settings.SKILLS_WEIGHT


def test_category_weights_can_be_overridden_by_setting(monkeypatch):
    monkeypatch.setattr(settings, "CATEGORY_WEIGHTS", '{"hr": {"skills": 0.1}}')

    assert category_weights("hr")["skills"] == 0.1
    assert category_weights("hr")["experience"] == 0.25
    assert category_weights("marketing")["skills"] == 0.20


@pytest.mark.asyncio
async def test_profile_role_classification_is_cached(monkeypatch):
    calls = []

    def generate_batch(_self, texts):
        calls.append(list(texts))
        family_vectors = [
            [1.0, 0.0] if name == "software_frontend" else [0.0, 1.0]
            for name in profile_role.FAMILY_DESCRIPTIONS
        ]
        return [[1.0, 0.0], [0.0, 1.0], *family_vectors]

    monkeypatch.setattr(profile_role.EmbeddingService, "__init__", lambda _self: None)
    monkeypatch.setattr(
        profile_role.EmbeddingService,
        "generate_batch",
        generate_batch,
    )
    profile_role._classify_profile_family.cache_clear()

    first = await profile_role.classify_profile_family(
        "Frontend Developer",
        "React web development",
    )
    second = await profile_role.classify_profile_family(
        "Frontend Developer",
        "React web development",
    )

    assert first == second
    assert first["family"] == "software_frontend"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_profile_role_prefers_designation_and_falls_back_to_overview(monkeypatch):
    input_vectors = {
        "QA Tester": [0.0, 0.6],
        "Frontend Developer": [1.0, 0.0],
        "Unknown": [0.4, 0.0],
    }

    def generate_batch(_self, texts):
        family_vectors = [
            [1.0, 0.0] if name == "software_frontend"
            else [0.0, 1.0] if name == "qa_testing"
            else [0.0, 0.0]
            for name in profile_role.FAMILY_DESCRIPTIONS
        ]
        return [input_vectors[text] for text in texts[:2]] + family_vectors

    monkeypatch.setattr(profile_role.EmbeddingService, "__init__", lambda _self: None)
    monkeypatch.setattr(
        profile_role.EmbeddingService,
        "generate_batch",
        generate_batch,
    )
    profile_role._classify_profile_family.cache_clear()

    designation_match = await profile_role.classify_profile_family(
        "QA Tester",
        "Frontend Developer",
    )
    overview_fallback = await profile_role.classify_profile_family(
        "Unknown",
        "Frontend Developer",
    )

    assert designation_match["family"] == "qa_testing"
    assert designation_match["source"] == "designation"
    assert overview_fallback["family"] == "software_frontend"
    assert overview_fallback["source"] == "overview"
