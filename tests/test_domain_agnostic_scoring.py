import json
from datetime import date
from pathlib import Path

import pytest

from app.config import settings
from app.parsers.skill_parser import canonical_skill, normalize_skill
from app.services import rule_scoring_service
from app.scoring.rule_engine import (
    combine_weighted_scores,
    derive_experience_years,
    evaluate_location,
    score_skills,
)


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "scoring_pairs.json"
SCORING_PAIRS = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize("pair", SCORING_PAIRS, ids=lambda pair: f"{pair['industry']}-{pair['level']}")
def test_diverse_resume_jd_pairs(pair):
    jd = pair["jd"]
    result = score_skills(
        candidate_skills=pair["resume"]["skills"],
        required_skills=jd["required_skills"],
        preferred_skills=jd["preferred_skills"],
        candidate_text=pair["resume"]["text"],
    )

    present = {
        normalize_skill(canonical_skill(skill))
        for skill in result["matched"] + result["matched_preferred"]
    }
    missing = {
        normalize_skill(canonical_skill(skill))
        for skill in result["missing"] + result["missing_preferred"]
    }
    assert {
        normalize_skill(canonical_skill(skill)) for skill in pair["expected_present"]
    } <= present
    assert {
        normalize_skill(canonical_skill(skill)) for skill in pair["expected_missing"]
    } <= missing
    if not jd["required_skills"] and not jd["preferred_skills"]:
        assert result["confidence"] == "no_requirement_stated"


def test_embedding_matches_use_the_configured_normalized_key_and_keep_span():
    requirement = "Client relationship management (CRM)"
    span = "Managed customer accounts and long-term client relationships."

    result = score_skills(
        candidate_skills=["Customer account management"],
        required_skills=[requirement],
        candidate_text=span,
        semantic_matches={
            "client relationship management (crm)": "Customer account management"
        },
        text_evidence={"client relationship management (crm)": span},
    )

    assert result["matched"] == [requirement]
    assert result["evidence"][requirement] == span

@pytest.mark.asyncio
async def test_embedding_evidence_obeys_configured_threshold_and_records_nearest_span(monkeypatch):
    vectors = {
        "Business analysis": [0.9, 0.1],
        "Requirements analysis": [1.0, 0.0],
        "Interviewed users and documented needs.": [0.8, 0.6],
    }

    class StubEmbeddingService:
        def generate_batch(self, texts):
            return [vectors[text] for text in texts]

    monkeypatch.setattr(rule_scoring_service, "EmbeddingService", StubEmbeddingService)
    monkeypatch.setattr(settings, "SKILL_MATCH_SIMILARITY_THRESHOLD", 0.85)
    monkeypatch.setattr(settings, "SKILL_EVIDENCE_SIMILARITY_THRESHOLD", 0.85)

    matches, evidence, searches = await rule_scoring_service.RuleScoringService._semantic_skill_evidence(
        ["Business analysis"],
        ["Requirements analysis"],
        "Interviewed users and documented needs.",
    )

    assert matches["requirements analysis"] == "Business analysis"
    assert evidence == {}
    assert searches["Requirements analysis"]["closest_span"] == (
        "Interviewed users and documented needs."
    )
    assert searches["Requirements analysis"]["matched"] is False


def test_fuzzy_full_text_evidence_finds_typo_and_does_not_match_substrings():
    found = score_skills([], ["Project management"], candidate_text="Project managment delivery")
    not_found = score_skills([], ["Java"], candidate_text="JavaScript application development")

    assert found["matched"] == ["Project management"]
    assert found["evidence"]["Project management"] == "Project managment delivery"
    assert not_found["missing"] == ["Java"]


def test_experience_periods_merge_overlaps_and_include_current_roles():
    roles = [
        {"start_date": "Jan 2020", "end_date": "Dec 2022"},
        {"start_date": "01/2022", "end_date": "Present"},
        {"start_date": "2021", "end_date": "2021", "employment_type": "internship"},
    ]

    years = derive_experience_years(roles, as_of=date(2024, 12, 1))

    assert years == pytest.approx(5.0)


def test_open_ended_claim_is_a_lower_bound_over_dated_experience():
    years = derive_experience_years(
        [{"start_date": "Jan 2020", "end_date": "Dec 2022"}],
        stated_years=4,
        resume_text="Más de 4 años de experiencia profesional.",
        as_of=date(2023, 1, 1),
        stated_is_lower_bound=True,
    )

    assert years == 4.0


def test_location_aliases_are_configurable_and_multiple_locations_are_checked(monkeypatch):
    monkeypatch.setattr(settings, "LOCATION_ALIASES", '{"Munich":"München"}')

    result = evaluate_location(
        candidate_city="München",
        candidate_state=None,
        candidate_country="Germany",
        job_city=None,
        job_state=None,
        job_country=None,
        job_location_text="Vienna / Munich",
        work_type="HYBRID",
    )

    assert result["tier"] == "exact_city"


def test_missing_dimensions_renormalize_remaining_weights():
    assert combine_weighted_scores([(80.0, 0.25), (100.0, 0.75)]) == pytest.approx(95.0)
    assert combine_weighted_scores([(80.0, 0.25)]) == pytest.approx(80.0)
