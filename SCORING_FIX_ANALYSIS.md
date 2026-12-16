# Scoring Improvements and Candidate 3 Validation

## Summary

The original scoring snapshot gave candidate 3 an overall score of **94.6**. Its arithmetic was correct for the stored 70/30 rule/semantic blend:

```text
100 * 0.70 + 82 * 0.30 = 94.6
```

The problem was the evidence supporting some component scores and the review text, not the final-score calculation. The resume/JD files did not support all of the 100-point component results, and the LLM review incorrectly called out skills that are present in the resume. The implementation now uses full-resume skill evidence, date-based experience, configurable generic location/scoring controls, and structured evidence checks for review claims.

**The candidate 3 score has not been recalculated after these changes.** The 94.6 figure below is the original saved result, not a post-change result.

## Candidate 3: what the supplied data supports

| Component | Original score | Data check |
|---|---:|---|
| Skills | 100 | The resume contains the JD's required HTML, CSS, JavaScript, and React skills. JavaScript ES6+ is not explicit, so treating it as JavaScript was permissive. The original JD list also included duplicate JavaScript variants, which could double-count the same requirement. |
| Experience | 100 | The resume says “around 2+ years,” but both saved work-history entries lack usable dates/durations. The original score treated the self-reported lower bound as a fully verified match at the JD ceiling. |
| Education | 100 | The JD has no education requirement, so this score is not evidence of candidate qualification and should not affect the rule score. |
| Location | 100 | The resume contains no location. The saved score data identifies Noida in the candidate profile, so this was profile evidence rather than resume evidence; its source/currentness should be checked independently. |
| Semantic | 82 | Plausible for the role, but the supplied resume/JD data alone cannot verify the LLM's holistic score. |

The saved LLM review also had two contradicted claims:

- It said Git/version-control experience was not listed. The Swabi project lists Git, and GitHub appears among the tools.
- It said Redux was not mentioned. The project responsibilities name Redux Toolkit.

RESTful API experience is implied by Express backends and Postman testing but is not stated literally. Material-UI is absent. Tailwind is present. The original structured skill list omitted skills mentioned in project text, including Git, Redux Toolkit, TypeScript, and JWT. These omissions did not lower the original core-skills score, but they made the evidence and recommendation less reliable.

## Changes made

### Skills and evidence

- Keep aliases/known skills as a fast path; use generic normalization and thresholded embedding similarity as the broader matching mechanism.
- Deduplicate normalized JD requirements so equivalent spellings/versions do not count as separate skills.
- Search the full resume text in bounded spans before marking a JD skill missing. Persist matched spans and nearest-span similarity in score evidence.
- Keep required and preferred coverage distinct and use configured weights rather than an additive fixed bonus.
- Send resume text and structured skill-presence facts to the semantic reviewer. Validate skill claims against those facts instead of English-only negation regex rules.

### Experience

- Derive years from dated roles, merge overlapping periods, handle current roles and month/year values, and include internships.
- Treat explicit `N+` experience as a lower bound. Apply configured confidence caps when dates or work-history evidence are insufficient.
- Existing records are hash-skipped when source content is unchanged. Prompt changes do not refresh their extracted JSON automatically; intentional hash/processed-flag invalidation is required before reprocessing unchanged content.

### Location and component scoring

- Fold accents and normalize configurable aliases; support remote/hybrid and multiple JD locations without country-specific city tables.
- Read component weights, thresholds, caps, penalties, and scores from settings.
- Exclude JD dimensions that are absent and renormalize the weights of dimensions that do apply.
- Keep score evidence available through the ranked candidate API.

## Validation evidence and limits

### Focused tests

The user reported running the focused scoring suite successfully:

```bash
python -m pytest -q tests/test_domain_agnostic_scoring.py tests/test_scoring_accuracy_fixes.py tests/test_rule_engine.py tests/test_skill_parser.py tests/test_similarity.py
```

**Reported result: 85 passed, 2 skipped** (8.25 seconds). The diverse fixture set contains 13 resume/JD pairs spanning industries and seniority levels, including a no-requirements case and accented Spanish terms. This verifies the tested code paths; it is not a measurement of ranking quality on the candidate dataset.

### Historical score-validation baseline

The existing pre-change `validation-latest.json` report records:

- **Match rate:** 13/27 (48.1%)
- **MAE from expected range midpoint:** 9.46
- **Rank correlation:** 0.949 for job 1288; 0.929 for job 6779

These are historical baseline figures, not results from the changed implementation. The user has not run `scripts/validate_scores.py` after the changes, so post-change match rate, MAE, and rank correlation are **not yet measured**. The baseline dataset is also distinct from the candidate 3 example.

## Reproducible validation

After confirming the scoring database has refreshed resume/JD extraction and newly generated scores, run from Git Bash at the repository root:

```bash
python scripts/validate_scores.py --format json --output validation-after.json
```

This reads the persisted scores for the pairs in `scripts/validation_candidates.csv`; it does not calculate or update scores. The JSON report includes match rate, MAE from expected range midpoints, and per-job Spearman rank correlation against those midpoints. Preserve the generated report before comparing it with the historical baseline. The focused regression suite can be rerun with the pytest command above.

## Operational cautions

- A passing fixture suite does not establish that embeddings or LLM extractions are correct for every domain, language, or resume format. Review the persisted evidence for low-confidence matches and calibrate thresholds against representative labeled data.
- Existing extraction output can be stale after prompt changes because processing uses content hashes. Reprocess the records deliberately before interpreting newly generated scores.
- Candidate 3's location comes from the profile field in the supplied scoring data, not from the resume. Confirm profile provenance and currentness before treating it as reliable evidence.
