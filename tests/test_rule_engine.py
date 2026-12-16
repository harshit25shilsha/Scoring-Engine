from app.config import settings
from app.scoring.rule_engine import (
    score_skills,
    score_experience,
    score_education,
    score_location,
)


class TestScoreSkills:
    def test_exact_match(self):
        result = score_skills(
            candidate_skills=["Python", "Docker", "Kubernetes"],
            required_skills=["Python", "Docker"],
        )
        assert result["score"] == 100.0
        assert set(result["matched"]) == {"Python", "Docker"}
        assert result["missing"] == []

    def test_partial_match(self):
        result = score_skills(
            candidate_skills=["Python"],
            required_skills=["Python", "Docker"],
        )
        assert result["score"] == 50.0
        assert result["matched"] == ["Python"]
        assert result["missing"] == ["Docker"]

    def test_grouped_alternatives_match(self):
        # "cloud infrastructure (AWS, Azure, or GCP)" should match if candidate has ANY of the alternatives
        result = score_skills(
            candidate_skills=["AWS", "Terraform"],
            required_skills=["cloud infrastructure (AWS, Azure, or GCP)"],
        )
        assert result["score"] == 100.0
        assert result["missing"] == []

    def test_no_required_skills_returns_full_score(self):
        result = score_skills(candidate_skills=["Python"], required_skills=[])
        assert result["score"] == 100.0
        assert result["matched"] == []
        assert result["missing"] == []

    def test_candidate_with_no_skills(self):
        result = score_skills(candidate_skills=[], required_skills=["Python", "Docker"])
        assert result["score"] == 0.0
        assert result["missing"] == ["Python", "Docker"]

    def test_none_and_empty_entries_filtered(self):
        result = score_skills(
            candidate_skills=["Python", None, ""],
            required_skills=["Python", None, ""],
        )
        assert result["score"] == 100.0


class TestScoreExperience:
    def test_exact_within_range(self):
        assert score_experience(candidate_years=5, min_years=3, max_years=7) == 100.0

    def test_no_minimum_specified(self):
        assert score_experience(candidate_years=1, min_years=None, max_years=None) == 100.0

    def test_missing_candidate_data(self):
        assert score_experience(candidate_years=None, min_years=3, max_years=None) == 50.0

    def test_underqualified_penalty(self):
        # shortfall of 2 years -> 100 - (2 * 30) = 40
        result = score_experience(candidate_years=1, min_years=3, max_years=None)
        assert result == 40.0

    def test_underqualified_floor_at_zero(self):
        # large shortfall should never go negative
        result = score_experience(candidate_years=0, min_years=20, max_years=None)
        assert result == 0.0

    def test_overqualified_penalty(self):
        # excess of 3 years -> 100 - (3 * 10) = 70
        result = score_experience(candidate_years=13, min_years=3, max_years=10)
        assert result == 70.0

    def test_no_maximum_treated_as_unbounded(self):
        assert score_experience(candidate_years=50, min_years=3, max_years=None) == 100.0


class TestScoreEducation:
    def test_matching_degree(self):
        result = score_education(
            candidate_education=[{"degree": "Bachelor of Computer Science"}],
            required_education=["Computer Science"],
        )
        assert result == 100.0

    def test_no_requirement_specified(self):
        result = score_education(candidate_education=[], required_education=[])
        assert result == 100.0

    def test_candidate_has_no_education_data(self):
        result = score_education(
            candidate_education=[],
            required_education=["Computer Science"],
        )
        assert result == 40.0

    def test_no_matching_degree(self):
        result = score_education(
            candidate_education=[{"degree": "Bachelor of Arts"}],
            required_education=["Computer Science"],
        )
        assert result == 40.0

    def test_handles_string_entries_not_just_dicts(self):
        result = score_education(
            candidate_education=["Bachelor of Computer Science"],
            required_education=["Computer Science"],
        )
        assert result == 100.0


class TestScoreLocation:
    def test_remote_job_ignores_location(self):
        result = score_location(
            candidate_city="Mumbai", candidate_state=None, candidate_country="India",
            job_city="New York", job_state=None, job_country="USA",
            job_location_text="Remote", work_type=None,
        )
        assert result == 100.0

    def test_exact_city_match(self):
        result = score_location(
            candidate_city="Chennai", candidate_state="Tamil Nadu", candidate_country="India",
            job_city="Chennai", job_state="Tamil Nadu", job_country="India",
            job_location_text=None, work_type=None,
        )
        assert result == 100.0

    def test_state_match_different_city(self):
        result = score_location(
            candidate_city="Coimbatore", candidate_state="Tamil Nadu", candidate_country="India",
            job_city="Chennai", job_state="Tamil Nadu", job_country="India",
            job_location_text=None, work_type=None,
        )
        assert result == 70.0

    def test_country_match_different_state(self):
        result = score_location(
            candidate_city="Indore", candidate_state="Madhya Pradesh", candidate_country="India",
            job_city="Chennai", job_state="Tamil Nadu", job_country="India",
            job_location_text=None, work_type=None,
        )
        assert result == 50.0

    def test_no_location_data_either_side(self):
        result = score_location(
            candidate_city=None, candidate_state=None, candidate_country=None,
            job_city=None, job_state=None, job_country=None,
            job_location_text=None, work_type=None,
        )
        assert result == 50.0

    def test_no_match_at_all(self):
        result = score_location(
            candidate_city="Tokyo", candidate_state="Tokyo", candidate_country="Japan",
            job_city="Chennai", job_state="Tamil Nadu", job_country="India",
            job_location_text=None, work_type=None,
        )
        assert result == 30.0
        

class TestSkillMatchingPrecision:
    def test_java_does_not_match_javascript(self):
        result = score_skills(
            candidate_skills=["JavaScript"],
            required_skills=["Java"],
        )
        assert result["score"] == 0.0
        assert result["missing"] == ["Java"]

    def test_javascript_does_not_match_java(self):
        result = score_skills(
            candidate_skills=["Java"],
            required_skills=["JavaScript"],
        )
        assert result["score"] == 0.0

    def test_react_matches_react_native(self):
        result = score_skills(
            candidate_skills=["React Native"],
            required_skills=["React"],
        )
        assert result["score"] == 100.0

    def test_exact_match_still_works(self):
        result = score_skills(
            candidate_skills=["Python"],
            required_skills=["Python"],
        )
        assert result["score"] == 100.0
        
        
class TestExtractionConfidence:
    def test_empty_requirements_default_full_score(self):
        result = score_skills(candidate_skills=["Python"], required_skills=[])
        assert result["score"] == 100.0
        assert result["confidence"] == "no_requirement_stated"

    def test_empty_requirements_with_uncertain_extraction(self):
        result = score_skills(
            candidate_skills=["Python"], required_skills=[], extraction_uncertain=True
        )
        assert result["score"] == 50.0
        assert result["confidence"] == "low_extraction"

    def test_normal_matching_reports_matched_confidence(self):
        result = score_skills(candidate_skills=["Python"], required_skills=["Python"])
        assert result["confidence"] == "matched"


class TestPreferredSkillsBonus:
    def test_preferred_coverage_uses_configured_weight(self):
        result = score_skills(
            candidate_skills=["SQL", "Power BI", "Tableau", "Python", "Azure"],
            required_skills=["SQL", "Power BI", "Tableau", "Excel"],  # 3/4 matched = 75
            preferred_skills=["Python", "R", "Google Analytics"],  # 1/3 matched
        )
        preferred_weight = min(
            settings.PREFERRED_SKILLS_WEIGHT,
            settings.PREFERRED_SKILLS_WEIGHT_MAX,
        )
        expected = round(75 * (1 - preferred_weight) + (100 / 3) * preferred_weight, 2)
        assert result["score"] == expected
        assert result["matched_preferred"] == ["Python"]

    def test_preferred_bonus_capped_at_100(self):
        result = score_skills(
            candidate_skills=["SQL", "Power BI", "Tableau", "Excel", "Python", "R"],
            required_skills=["SQL", "Power BI", "Tableau", "Excel"],  # 4/4 = 100
            preferred_skills=["Python", "R"],  # 2/2 matched, bonus would push to 115
        )
        assert result["score"] == 100.0

    def test_no_preferred_skills_behaves_as_before(self):
        result = score_skills(
            candidate_skills=["SQL"],
            required_skills=["SQL", "Excel"],
            preferred_skills=[],
        )
        assert result["score"] == 50.0
        assert result["matched_preferred"] == []

    def test_confirms_300_vs_48_differentiation(self):
        # Regression test for the exact real-world case that motivated this fix:
        # candidates with identical required-skill coverage but different
        # depth in preferred/bonus skills should no longer score identically.
        candidate_48_skills = ["Excel", "SQL", "Power BI"]
        candidate_300_skills = ["SQL", "Power BI", "Tableau", "Python", "Azure", "GCP"]
        required = ["Excel", "SQL", "Power BI", "Tableau"]
        preferred = ["Python", "R", "Google Analytics"]

        result_48 = score_skills(candidate_48_skills, required, preferred)
        result_300 = score_skills(candidate_300_skills, required, preferred)

        assert result_300["score"] > result_48["score"]
        

class TestSkillScoringIntegration:
    def test_preferred_skills_and_extraction_confidence_together(self):
        result = score_skills(
            candidate_skills=["Python", "SQL"],
            required_skills=["SQL", "Excel"],
            preferred_skills=["Python"],
            extraction_uncertain=False,
        )
        assert result["confidence"] == "matched"
        assert result["matched_preferred"] == ["Python"]