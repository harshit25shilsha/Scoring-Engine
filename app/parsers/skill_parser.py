import re
import unicodedata
from collections import OrderedDict
from collections.abc import Iterable
from difflib import SequenceMatcher
from hashlib import sha256
from threading import Lock

# Canonical names are returned so resume/JD variants compare consistently.
SKILL_ALIASES = {
    "amazon web services": "AWS",
    "aws": "AWS",
    "google cloud platform": "GCP",
    "google cloud": "GCP",
    "gcp": "GCP",
    "microsoft azure": "Azure",
    "azure": "Azure",
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "mongo": "MongoDB",
    "mongodb": "MongoDB",
    "js": "JavaScript",
    "javascript": "JavaScript",
    "ts": "TypeScript",
    "typescript": "TypeScript",
    "reactjs": "React",
    "react.js": "React",
    "react js": "React",
    "react": "React",
    "node": "Node.js",
    "nodejs": "Node.js",
    "node.js": "Node.js",
    "node js": "Node.js",
    "express.js": "Express.js",
    "expressjs": "Express.js",
    "express js": "Express.js",
    "next.js": "Next.js",
    "nextjs": "Next.js",
    "next js": "Next.js",
    "html5": "HTML",
    "css3": "CSS",
    "tailwind css": "Tailwind",
    "tailwindcss": "Tailwind",
    "tailwind": "Tailwind",
    "redux toolkit": "Redux",
    "redux": "Redux",
    "material ui": "Material-UI",
    "material-ui": "Material-UI",
    "mui": "Material-UI",
    "springboot": "Spring Boot",
    "spring boot": "Spring Boot",
    "vs code": "VS Code",
    "visual studio code": "VS Code",
    "jwt": "JWT",
    "json web token": "JWT",
    "py": "Python",
    "python": "Python",
    "c sharp": "C#",
    "c#": "C#",
    "c plus plus": "C++",
    "c++": "C++",
    "dotnet": ".NET",
    ".net": ".NET",
    "ci/cd": "CI/CD",
    "ci cd": "CI/CD",
    "continuous integration": "CI/CD",
    "continuous delivery": "CI/CD",
    "machine learning": "Machine Learning",
    "artificial intelligence": "Artificial Intelligence",
    "natural language processing": "NLP",
    "rest api": "REST API",
    "restful api": "REST API",
    "restful apis": "REST API",
    "rest apis": "REST API",
    "rest": "REST API",
    "graphql": "GraphQL",
    "sql": "SQL",
    "nosql": "NoSQL",
    "power bi": "Power BI",
    "powerbi": "Power BI",
    "scikit learn": "scikit-learn",
    "scikit-learn": "scikit-learn",
    "k8s": "Kubernetes",
    "kubernetes": "Kubernetes",
    "docker": "Docker",
    "terraform": "Terraform",
    "jenkins": "Jenkins",
    "github actions": "GitHub Actions",
    "gitlab ci": "GitLab CI",
    "gitlab": "GitLab",
    "apache spark": "Apache Spark",
    "spark": "Apache Spark",
    "apache kafka": "Apache Kafka",
    "kafka": "Apache Kafka",
}

KNOWN_SKILLS = {
    **SKILL_ALIASES,
    **{name.lower(): name for name in [
        "Airflow", "Ansible", "Angular", "Bash", "Cassandra", "Celery", "CircleCI",
        "Cypress", "Django", "Elasticsearch", "Excel", "FastAPI", "Flask", "Git",
        "Grafana", "Helm", "Java", "Jira", "JUnit", "Linux", "MySQL", "NumPy",
        "Pandas", "PHP", "Playwright", "Prometheus", "PyTest", "Redis", "Ruby",
        "Rust", "Selenium", "Tableau", "TensorFlow", "PyTorch", "Vite", "Vue.js",
        "Webpack", "Windows", "WordPress", "XML", "YAML", "HTML", "CSS", "GitHub",
    ]},
}

# Version/standard qualifiers such as "JavaScript (ES6+)" describe the same skill;
# they are not alternatives like "Selenium (or Playwright)".
_VERSION_QUALIFIER_RE = re.compile(
    r"\s*\(\s*(?:es\s?\d+\+?|ecmascript\s?\d*\+?|v?\d+(?:\.\d+)*\+?)\s*\)",
    re.IGNORECASE,
)
_VERSION_SUFFIX_RE = re.compile(r"\s+(?:v|version)\s*\d+(?:\.\d+)*\+?$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[^\W_]+(?:[+#][^\W_]*)*", re.UNICODE)

# Spellings that collide with ordinary prose when scanning free text ("the rest of...").
_PROSE_COLLISION_ALIASES = frozenset({"rest"})
# Spellings too ambiguous to use as evidence that a skill is mentioned in free text
# (e.g. "js" is also the tail of "React JS").
_AMBIGUOUS_ALIASES = frozenset({"js", "ts", "py", "rest"})

_SKILL_EVIDENCE_CACHE_MAX_ENTRIES = 4096
_skill_evidence_cache: OrderedDict[tuple, str | None] = OrderedDict()
_skill_evidence_cache_lock = Lock()


def normalize_skill(value: object) -> str:
    """Normalize spelling and separators without making Java match JavaScript."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).casefold().strip()
    text = "".join(
        character for character in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(character)
    )
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    text = re.sub(r"\s*/\s*", "/", text)
    text = re.sub(r"\s*\+\s*", "+", text)
    text = re.sub(r"\s*#\s*", "#", text)
    text = re.sub(r"[.,]$", "", text)
    text = re.sub(r"\s+", " ", text)
    return text


def canonical_skill(value: object) -> str:
    if not value:
        return ""
    cleaned = _VERSION_QUALIFIER_RE.sub("", str(value)).strip()
    cleaned = _VERSION_SUFFIX_RE.sub("", cleaned).strip()
    normalized = normalize_skill(cleaned)
    return SKILL_ALIASES.get(normalized, KNOWN_SKILLS.get(normalized, cleaned))


def merge_skills(*skill_lists: Iterable[object]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for skills in skill_lists:
        if not skills:
            continue
        for skill in skills:
            canonical = canonical_skill(skill)
            key = normalize_skill(canonical)
            if key and key not in seen:
                seen.add(key)
                result.append(canonical)
    return result


def as_skill_list(value: object) -> list[object]:
    """Accept the common list, scalar, and null shapes returned by extractors."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return []


def extract_known_skills(text: str) -> list[str]:
    """Find known skills anywhere in text, including bullet and comma-separated sections."""
    if not text:
        return []
    normalized_text = normalize_skill(text)
    found: list[tuple[int, str]] = []
    for alias, canonical in sorted(KNOWN_SKILLS.items(), key=lambda item: len(item[0]), reverse=True):
        if alias in _PROSE_COLLISION_ALIASES:
            continue
        pattern = r"(?<![\w+#])" + re.escape(alias) + r"(?![\w+#])"
        match = re.search(pattern, normalized_text)
        if match:
            found.append((match.start(), canonical))
    return merge_skills(canonical for _, canonical in sorted(found, key=lambda item: item[0]))


# normalized canonical name -> every normalized spelling that denotes it
_ALIASES_BY_KEY: dict[str, set[str]] = {}
for _alias, _name in KNOWN_SKILLS.items():
    _ALIASES_BY_KEY.setdefault(normalize_skill(_name), set()).add(_alias)


def skill_aliases(skill: object) -> set[str]:
    """All normalized spellings that denote the same canonical skill."""
    key = normalize_skill(canonical_skill(skill))
    if not key:
        return set()
    return {key} | _ALIASES_BY_KEY.get(key, set())


def skill_in_text(skill: object, normalized_text: str) -> bool:
    """
    True if any trustworthy spelling of `skill` appears as a bounded token in text.
    `normalized_text` must already have been passed through normalize_skill().
    """
    if not normalized_text:
        return False
    for alias in skill_aliases(skill):
        if len(alias) < 3 or alias in _AMBIGUOUS_ALIASES:
            continue
        if re.search(r"(?<![\w+#])" + re.escape(alias) + r"(?![\w+#])", normalized_text):
            return True
    return False


def split_text_spans(text: str, max_spans: int = 256) -> list[str]:
    """Split resume text into bounded, human-readable evidence spans."""
    spans: list[str] = []
    for line in text.splitlines():
        for sentence in re.split(r"(?<=[.!?。！？])\s+", line):
            span = sentence.strip(" \t-*•")
            if span and span not in spans:
                spans.append(span)
                if len(spans) >= max_spans:
                    return spans
    return spans


def _find_skill_evidence_uncached(
    raw_skill: str,
    text: str,
    fuzzy_threshold: float,
    max_spans: int,
) -> str | None:
    target_forms = [re.sub(r"\(.*?\)", "", raw_skill).strip()]
    alternatives = re.search(r"\((.*?)\)", raw_skill)
    if alternatives:
        contents = re.sub(r"\b(?:or|and)\b", ",", alternatives.group(1), flags=re.IGNORECASE)
        target_forms.extend(part.strip() for part in contents.split(",") if part.strip())
    target_token_forms = [
        _TOKEN_RE.findall(normalize_skill(form)) for form in target_forms if form
    ]
    target_token_forms = [tokens for tokens in target_token_forms if tokens]
    if not target_token_forms:
        return None

    alias_tokens = []
    for form in target_forms:
        alias_tokens.extend(
            " ".join(_TOKEN_RE.findall(alias))
            for alias in skill_aliases(form)
            if alias and alias not in _AMBIGUOUS_ALIASES
        )
    alias_tokens = [alias for alias in alias_tokens if alias]

    spans = split_text_spans(text, max_spans)
    normalized_spans = []
    for span in spans:
        normalized_span = normalize_skill(span)
        span_tokens = _TOKEN_RE.findall(normalized_span)
        if not span_tokens:
            continue
        span_text = " ".join(span_tokens)
        normalized_spans.append((span, span_tokens, span_text))
        if any(
            re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", span_text)
            for alias in alias_tokens
        ):
            return span

    for span, span_tokens, _ in normalized_spans:
        for target_tokens in target_token_forms:
            target = " ".join(target_tokens)
            target_length = len(target_tokens)
            for size in range(max(1, target_length - 1), target_length + 2):
                for start in range(max(1, len(span_tokens) - size + 1)):
                    phrase = " ".join(span_tokens[start:start + size])
                    matcher = SequenceMatcher(None, target, phrase)
                    if (
                        matcher.real_quick_ratio() >= fuzzy_threshold
                        and matcher.quick_ratio() >= fuzzy_threshold
                        and matcher.ratio() >= fuzzy_threshold
                    ):
                        return span
    return None


def find_skill_evidence(
    skill: object,
    text: str,
    fuzzy_threshold: float = 0.88,
    max_spans: int = 256,
) -> str | None:
    """Return a resume line/sentence that lexically supports a skill mention."""
    raw_skill = str(canonical_skill(skill))
    text_digest = sha256(text.encode("utf-8")).digest()
    cache_key = (
        raw_skill,
        text_digest,
        len(text),
        fuzzy_threshold,
        max_spans,
    )

    with _skill_evidence_cache_lock:
        if cache_key in _skill_evidence_cache:
            result = _skill_evidence_cache.pop(cache_key)
            _skill_evidence_cache[cache_key] = result
            return result

    result = _find_skill_evidence_uncached(
        raw_skill,
        text,
        fuzzy_threshold,
        max_spans,
    )

    with _skill_evidence_cache_lock:
        _skill_evidence_cache[cache_key] = result
        _skill_evidence_cache.move_to_end(cache_key)
        while len(_skill_evidence_cache) > _SKILL_EVIDENCE_CACHE_MAX_ENTRIES:
            _skill_evidence_cache.popitem(last=False)

    return result