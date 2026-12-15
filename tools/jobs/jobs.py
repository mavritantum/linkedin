# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""Collects vacancies deterministically for step 2 (market research): as many as the sources give.

Open sources need no account and no key, and each is asked a handful of times per run:
- Himalayas search API (remote jobs, ~20 per page)
- Hacker News "Who is hiring?" (latest monthly thread, via the Algolia API)
- Remotive, Jobicy, RemoteOK (remote boards; they ask to credit them with a link — every job keeps its URL)
- Arbeitnow (mostly Germany and the EU)
- Greenhouse / Lever / Ashby boards of specific companies listed in data/vacancies/companies.json (optional)

LinkedIn pages need the user's session, so this script never fetches them. The agent reads LinkedIn in the
user's own Chrome (Claude in Chrome). The script decides which searches to open (--linkedin-urls, at most
LI_SEARCHES) and merges the jobs the agent read (--linkedin FILE, one JSON object a line) with the rest.

Filters come from data/context.md: target roles (title match), markets (location match), freshness.
Output: data/vacancies/collected-<date>.jsonl and data/vacancies/requirements.md (term counts).

CLI (from the repo root):
  uv run tools/jobs/jobs.py [workspace] [--linkedin FILE]     collect and write the files
  uv run tools/jobs/jobs.py [workspace] --linkedin-urls [--days N]   print LinkedIn search URLs, no network
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

log = logging.getLogger("jobs")

MAX_AGE_DAYS = 30
LI_SEARCHES = 3  # LinkedIn search pages the agent opens per run; each pair of role and market is one search
TEXT_LIMIT = 6000  # characters of description kept per job
UA = "Mozilla/5.0 (compatible; linkedin-workspace-jobs/0.1)"

# ----------------------------------------------------------------- the profile


@dataclass
class Profile:
    roles: list[str]
    markets: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)


def _split(value: Any) -> list[str]:
    if isinstance(value, list):
        items = value
    else:
        items = re.split(r"[,;/]| и ", str(value or ""))
    return [i.strip(" .") for i in items if i and i.strip(" .") and i.strip(" .") not in ("TBD", "пропущено", "отказ")]


def _split_markets(value: Any) -> list[str]:
    """Like _split, but keeps the pool option "Любая страна, удалённо" whole despite its comma."""
    if isinstance(value, list) or ANYWHERE not in str(value or ""):
        return _split(value)
    return [ANYWHERE] + _split(str(value).replace(ANYWHERE, ""))


def load_profile(ws: Path) -> Profile | None:
    """From data/context.json if present, else from data/context.md (the onboarding template's lines)."""
    data = ws / "data"
    cj = data / "context.json"
    if cj.exists():
        a = json.loads(cj.read_text())
        roles = _split(a.get("target_roles"))
        return Profile(roles, _split_markets(a.get("markets")), _split(a.get("skills"))) if roles else None
    md = data / "context.md"
    if not md.exists():
        return None
    text = md.read_text()

    def line(label: str) -> str:
        m = re.search(rf"{label}[^:\n]*:\s*(.+)", text)
        return m.group(1).strip() if m else ""

    roles = _split(line("Целевые роли"))
    if not roles:
        return None
    return Profile(roles, _split_markets(line("Целевые рынки")), _split(line("Защищаемый стек")))


# ------------------------------------------------------------------- matching

SENIORITY = {"senior", "sr", "junior", "jr", "middle", "mid", "lead", "principal", "staff", "head", "i", "ii", "iii"}
ENG = {"engineer", "developer", "programmer", "dev", "swe"}


def _norm(text: str) -> str:
    t = text.lower()
    for a, b in (("back-end", "backend"), ("back end", "backend"), ("front-end", "frontend"),
                 ("front end", "frontend"), ("full-stack", "fullstack"), ("full stack", "fullstack")):
        t = t.replace(a, b)
    return re.sub(r"[^a-z0-9+#]+", " ", t).strip()


def _tokens(text: str) -> set[str]:
    return {"<eng>" if w in ENG else w for w in _norm(text).split()}


def role_terms(role: str) -> set[str]:
    return _tokens(role) - SENIORITY


def title_matches(title: str, roles: list[set[str]]) -> bool:
    words = _tokens(title)
    return any(terms and terms <= words for terms in roles)


WORLDWIDE = ("worldwide", "anywhere", "global", "remote", "international")
MARKETS = {
    "Европа (ЕС)": ("europe", "eu", "emea", "cet", "germany", "netherlands", "france", "spain", "portugal", "poland",
                    "ireland", "italy", "austria", "belgium", "sweden", "denmark", "finland", "czech", "romania",
                    "berlin", "amsterdam", "munich", "lisbon", "warsaw", "dublin", "paris", "barcelona", "madrid"),
    "Великобритания": ("uk", "united kingdom", "england", "london", "scotland", "emea"),
    "США и Канада": ("usa", "us", "united states", "america", "americas", "north america", "canada", "new york",
                     "san francisco", "toronto", "vancouver", "seattle", "austin", "boston"),
    "Азия": ("asia", "apac", "singapore", "japan", "tokyo", "india", "bangalore", "hong kong", "korea", "seoul",
             "vietnam", "thailand", "bangkok", "malaysia", "indonesia", "philippines", "taiwan", "china"),
    "ОАЭ и Ближний Восток": ("uae", "dubai", "abu dhabi", "middle east", "saudi", "qatar", "israel", "emea", "mena"),
    "Латинская Америка": ("latam", "latin america", "brazil", "mexico", "argentina", "colombia", "chile", "peru",
                          "americas", "south america"),
}
ANYWHERE = "Любая страна, удалённо"
RU_COUNTRIES = {
    "сингапур": "singapore", "гонконг": "hong kong", "япония": "japan", "корея": "korea", "индия": "india",
    "таиланд": "thailand", "вьетнам": "vietnam", "малайзия": "malaysia", "индонезия": "indonesia",
    "германия": "germany", "нидерланды": "netherlands", "франция": "france", "испания": "spain",
    "португалия": "portugal", "польша": "poland", "ирландия": "ireland", "италия": "italy", "кипр": "cyprus",
    "сербия": "serbia", "грузия": "georgia", "армения": "armenia", "казахстан": "kazakhstan", "турция": "turkey",
    "израиль": "israel", "оаэ": "uae", "дубай": "dubai", "катар": "qatar", "сша": "united states",
    "канада": "canada", "великобритания": "united kingdom", "англия": "england", "швейцария": "switzerland",
    "австрия": "austria", "швеция": "sweden", "норвегия": "norway", "финляндия": "finland", "дания": "denmark",
    "чехия": "czech", "бразилия": "brazil", "мексика": "mexico", "аргентина": "argentina", "австралия": "australia",
}


def market_terms(markets: list[str]) -> tuple[str, ...] | None:
    """Location keywords for the chosen markets; None means any location passes."""
    if not markets or ANYWHERE in markets:
        return None
    terms: list[str] = []
    for m in markets:
        if m in MARKETS:
            terms += MARKETS[m]
        else:  # typed by the user: "Сингапур", "Japan", "EU"
            low = m.lower().strip()
            terms.append(RU_COUNTRIES.get(low, low))
    return tuple(terms)


def location_matches(location: str, terms: tuple[str, ...] | None) -> bool:
    loc = _norm(location)
    if terms is None or not loc or any(w in loc for w in WORLDWIDE):
        return True
    padded = f" {loc} "
    return any(f" {_norm(t)} " in padded for t in terms)


# ---------------------------------------------------------------------- jobs


@dataclass
class Job:
    source: str
    url: str
    title: str
    company: str
    location: str = ""
    date: str = ""  # ISO date, "" when unknown
    salary: str = ""
    text: str = ""

    def key(self) -> tuple[str, str]:
        return _norm(self.company), _norm(self.title)


def _text(raw: str | None) -> str:
    plain = re.sub(r"<[^>]+>", " ", html.unescape(raw or ""))
    return re.sub(r"\s+", " ", plain).strip()[:TEXT_LIMIT]


def _date(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            ts = float(value) / (1000 if float(value) > 1e11 else 1)
            return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date().isoformat()
    except (ValueError, OSError):
        return ""


async def _get(client: httpx.AsyncClient, url: str, **params: Any) -> Any:
    resp = await client.get(url, params=params or None)
    resp.raise_for_status()
    return resp.json()


def _rate_limited(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429


async def himalayas(client: httpx.AsyncClient, query: str, pages: int = 15) -> list[Job]:
    """Paged search, slowly: Himalayas answers 429 to quick bursts. On a 429 it keeps what it has."""
    out: list[Job] = []
    for page in range(1, pages + 1):
        try:
            data = await _get(client, "https://himalayas.app/jobs/api/search", q=query, page=page)
        except httpx.HTTPStatusError as exc:
            if _rate_limited(exc) and out:
                log.info("himalayas: rate limited after %d pages, keeping %d jobs", page - 1, len(out))
                break
            raise
        batch = data.get("jobs") or []
        for j in batch:
            sal = ""
            if j.get("minSalary"):
                sal = f"{j['minSalary']}–{j.get('maxSalary') or ''} {j.get('currency') or ''} {j.get('salaryPeriod') or ''}"
            out.append(Job("himalayas", j.get("applicationLink") or j.get("guid") or "", j.get("title") or "",
                           j.get("companyName") or "", ", ".join(j.get("locationRestrictions") or []) or "Worldwide",
                           _date(j.get("pubDate")), sal.strip(), _text(j.get("description") or j.get("excerpt"))))
        if len(batch) < 20:
            break
        await asyncio.sleep(1.5)
    return out


async def remotive(client: httpx.AsyncClient) -> list[Job]:
    data = await _get(client, "https://remotive.com/api/remote-jobs", category="software-dev")
    return [Job("remotive", j["url"], j["title"], (j.get("company_name") or "").strip(),
                j.get("candidate_required_location") or "", _date(j.get("publication_date")), j.get("salary") or "",
                _text(j.get("description"))) for j in data.get("jobs") or []]


async def jobicy(client: httpx.AsyncClient, tag: str) -> list[Job]:
    data = await _get(client, "https://jobicy.com/api/v2/remote-jobs", count=100, tag=tag)
    return [Job("jobicy", j["url"], j.get("jobTitle") or "", j.get("companyName") or "", j.get("jobGeo") or "",
                _date(j.get("pubDate")), "", _text(j.get("jobDescription") or j.get("jobExcerpt")))
            for j in data.get("jobs") or []]


async def remoteok(client: httpx.AsyncClient) -> list[Job]:
    data = await _get(client, "https://remoteok.com/api")
    return [Job("remoteok", j.get("url") or "", j.get("position") or "", j.get("company") or "",
                j.get("location") or "", _date(j.get("date")),
                f"{j['salary_min']}–{j.get('salary_max')} USD" if j.get("salary_min") else "", _text(j.get("description")))
            for j in data if isinstance(j, dict) and j.get("position")]


async def arbeitnow(client: httpx.AsyncClient, pages: int = 5) -> list[Job]:
    out: list[Job] = []
    for page in range(1, pages + 1):
        try:
            data = await _get(client, "https://www.arbeitnow.com/api/job-board-api", page=page)
        except httpx.HTTPStatusError as exc:
            if _rate_limited(exc) and out:
                break
            raise
        for j in data.get("data") or []:
            loc = (j.get("location") or "") + (", Remote" if j.get("remote") else "") + ", Germany"
            out.append(Job("arbeitnow", j.get("url") or "", j.get("title") or "", j.get("company_name") or "", loc,
                           _date(j.get("created_at")), "", _text(j.get("description"))))
        await asyncio.sleep(0.5)
    return out


async def hn_who_is_hiring(client: httpx.AsyncClient) -> list[Job]:
    found = await _get(client, "https://hn.algolia.com/api/v1/search_by_date",
                       tags="story,author_whoishiring", query="who is hiring", hitsPerPage=1)
    hits = found.get("hits") or []
    if not hits:
        return []
    story = await _get(client, f"https://hn.algolia.com/api/v1/items/{hits[0]['objectID']}")
    out: list[Job] = []
    for c in story.get("children") or []:
        body = c.get("text") or ""
        first = _text(re.split(r"<p>", body, maxsplit=1)[0])
        parts = [p.strip() for p in first.split("|")]
        if len(parts) < 2:
            continue  # not a "Company | Role | Location" post
        line = first[:200]
        out.append(Job("hn", f"https://news.ycombinator.com/item?id={c['id']}", line, parts[0], line,
                       _date(c.get("created_at")), "", _text(body)))
    return out


async def ats_boards(client: httpx.AsyncClient, companies: dict[str, list[str]]) -> list[Job]:
    """Company career boards: {"greenhouse": [...], "lever": [...], "ashby": [...]} (board slugs)."""
    out: list[Job] = []
    for slug in companies.get("greenhouse", []):
        data = await _get(client, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", content="true")
        out += [Job("greenhouse", j["absolute_url"], j["title"], j.get("company_name") or slug,
                    (j.get("location") or {}).get("name", ""), _date(j.get("first_published") or j.get("updated_at")),
                    "", _text(j.get("content"))) for j in data.get("jobs") or []]
    for slug in companies.get("lever", []):
        data = await _get(client, f"https://api.lever.co/v0/postings/{slug}", mode="json")
        out += [Job("lever", j["hostedUrl"], j.get("text") or "", slug, (j.get("categories") or {}).get("location", ""),
                    _date(j.get("createdAt")), "", _text(j.get("descriptionPlain"))) for j in data]
    for slug in companies.get("ashby", []):
        data = await _get(client, f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        out += [Job("ashby", j["jobUrl"], (j.get("title") or "").strip(), slug,
                    j.get("location") or ("Remote" if j.get("isRemote") else ""), _date(j.get("publishedAt")), "",
                    _text(j.get("descriptionPlain"))) for j in data.get("jobs") or []]
    return out


# -------------------------------------------------------------------- LinkedIn
# The agent reads LinkedIn in the user's Chrome. This code only plans the searches and loads what was read.

MARKET_EN = {
    "Европа (ЕС)": "European Union", "Великобритания": "United Kingdom", "США и Канада": "United States",
    "Азия": "Asia", "ОАЭ и Ближний Восток": "United Arab Emirates", "Латинская Америка": "Latin America",
}
LINKEDIN_SEARCH = "https://www.linkedin.com/jobs/search/"


def linkedin_search_urls(profile: Profile, days: int = MAX_AGE_DAYS) -> list[str]:
    """Search pages for the agent to open in Chrome: one per role and market, newest first, at most LI_SEARCHES."""
    out = []
    for market in profile.markets or [ANYWHERE]:
        for role in profile.roles:
            params = {"keywords": role, "f_TPR": f"r{days * 86400}", "sortBy": "DD"}
            if market == ANYWHERE:
                params.update(location="Worldwide", f_WT="2")  # f_WT=2: remote only
            else:
                params["location"] = MARKET_EN.get(market) or RU_COUNTRIES.get(market.lower().strip(), market)
            out.append(f"{LINKEDIN_SEARCH}?{urlencode(params)}")
    return list(dict.fromkeys(out))[:LI_SEARCHES]


def load_linkedin(path: Path) -> list[Job]:
    """Jobs the agent read in Chrome: JSON lines with url, title, company, location, date, salary, text."""
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            log.warning("%s:%d: not JSON, skipped", path, n)
            continue
        if not isinstance(raw, dict) or not raw.get("url") or not raw.get("title"):
            log.warning("%s:%d: no url or title, skipped", path, n)
            continue
        out.append(Job("linkedin", str(raw["url"]), str(raw["title"]).strip(), str(raw.get("company") or "").strip(),
                       str(raw.get("location") or "").strip(), str(raw.get("date") or "")[:10],
                       str(raw.get("salary") or "").strip(), _text(raw.get("text"))))
    return out


# -------------------------------------------------------------------- collect


@dataclass
class Result:
    jobs: list[Job]
    by_source: dict[str, int]
    errors: dict[str, str]
    path: Path | None = None


async def collect(profile: Profile, companies: dict[str, list[str]] | None = None,
                  client: httpx.AsyncClient | None = None, today: date | None = None,
                  linkedin: list[Job] | None = None) -> Result:
    today = today or date.today()
    roles = [role_terms(r) for r in profile.roles]
    queries = sorted({" ".join(sorted(t - {"<eng>"})) + " engineer" if "<eng>" in t else " ".join(sorted(t))
                      for t in roles if t})
    tags = sorted({sorted(t - {"<eng>"})[0] for t in roles if t - {"<eng>"}})
    own = client is None
    client = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": UA}, follow_redirects=True)
    tasks: dict[str, Any] = {"remoteok": remoteok(client), "arbeitnow": arbeitnow(client),
                             "hn": hn_who_is_hiring(client), "remotive": remotive(client)}
    for q in queries:
        tasks[f"himalayas:{q}"] = himalayas(client, q)
    for t in tags:
        tasks[f"jobicy:{t}"] = jobicy(client, t)
    if companies:
        tasks["ats"] = ats_boards(client, companies)
    try:
        results: list[Any] = list(await asyncio.gather(*tasks.values(), return_exceptions=True))
    finally:
        if own:
            await client.aclose()
    names = list(tasks)
    if linkedin:  # read in Chrome by the agent; filtered below like any other source
        names.append("linkedin")
        results.append(linkedin)
    terms = market_terms(profile.markets)
    oldest = (today - timedelta(days=MAX_AGE_DAYS)).isoformat()
    seen: set[tuple[str, str]] = set()
    jobs: list[Job] = []
    by_source: dict[str, int] = {}
    errors: dict[str, str] = {}
    for name, res in zip(names, results):
        if isinstance(res, BaseException):
            errors[name] = f"{type(res).__name__}: {res}"[:200]
            log.warning("jobs source %s failed: %s", name, errors[name])
            continue
        for job in res:
            if not job.url or not title_matches(job.title, roles):
                continue
            # LinkedIn's search is already scoped by market, and its card locations are parsed best effort
            if job.source != "linkedin" and not location_matches(job.location, terms):
                continue
            if job.date and job.date < oldest:
                continue
            if job.key() in seen:
                continue
            seen.add(job.key())
            jobs.append(job)
            src = name.split(":")[0]
            by_source[src] = by_source.get(src, 0) + 1
    jobs.sort(key=lambda j: j.date, reverse=True)
    return Result(jobs, by_source, errors)


# --------------------------------------------------------------- requirements

TECH = (
    "Python", "Go", "Golang", "Java", "Kotlin", "Scala", "Rust", "C++", "C#", ".NET", "Node.js", "TypeScript",
    "JavaScript", "Ruby", "Rails", "PHP", "Elixir", "Swift", "React", "Vue", "Angular", "Next.js", "Django",
    "FastAPI", "Flask", "Spring", "gRPC", "GraphQL", "REST", "PostgreSQL", "MySQL", "MongoDB", "Redis",
    "Cassandra", "DynamoDB", "Elasticsearch", "ClickHouse", "Snowflake", "BigQuery", "Kafka", "RabbitMQ",
    "SQS", "Airflow", "Spark", "dbt", "AWS", "GCP", "Azure", "Kubernetes", "Docker", "Terraform", "Helm",
    "CI/CD", "GitHub Actions", "Linux", "Prometheus", "Grafana", "Datadog", "OpenTelemetry", "microservices",
    "distributed systems", "event-driven", "SQL", "NoSQL", "LLM", "machine learning", "PyTorch", "TensorFlow",
    "security", "observability", "system design", "TDD", "Agile",
)


CASE_SENSITIVE = {"Go", "REST", "Spring", "Swift", "Rust", "Ruby", "Rails", "Spark", "Helm", "Agile", "SQL", "LLM",
                  "TDD", "AWS", "GCP", "dbt"}


def _term_re(term: str) -> re.Pattern:
    flags = 0 if term in CASE_SENSITIVE else re.I
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", flags)


def count_terms(jobs: list[Job], terms: list[str]) -> list[tuple[str, int]]:
    pats = {t: _term_re(t) for t in terms}
    counts = {t: sum(1 for j in jobs if p.search(f"{j.title} {j.text}")) for t, p in pats.items()}
    return sorted(((t, n) for t, n in counts.items() if n), key=lambda x: -x[1])


def requirements_md(res: Result, profile: Profile, today: date) -> str:
    with_text = [j for j in res.jobs if j.text]
    n = len(with_text)  # counts only over jobs whose text was read (not every LinkedIn job has one)
    lines = [
        f"# Требования из выборки вакансий ({today.isoformat()})",
        "",
        f"Собрано: {len(res.jobs)} вакансий за последние {MAX_AGE_DAYS} дней, с текстом — {n}; "
        "частоты ниже — по ним. Это выборка, а не статистика рынка.",
        f"Фильтры: роли — {', '.join(profile.roles)}; рынки — {', '.join(profile.markets) or 'любые'}.",
        "Источники: " + ", ".join(f"{s} — {c}" for s, c in sorted(res.by_source.items(), key=lambda x: -x[1])) + ".",
    ]
    if res.errors:
        lines.append("Не ответили: " + ", ".join(res.errors) + ".")
    lines += ["", "## Чаще всего упоминаются", ""]
    lines += [f"- {t}: {c} из {n}" for t, c in count_terms(with_text, list(TECH))[:40]]
    if profile.skills:
        lines += ["", "## Ваши навыки в этих вакансиях", ""]
        mine = dict(count_terms(with_text, profile.skills))
        lines += [f"- {s}: {mine.get(s, 0)} из {n}" for s in profile.skills]
    lines += ["", f"Вакансии с текстами: `data/vacancies/collected-{today.isoformat()}.jsonl`."]
    return "\n".join(lines) + "\n"


def save(ws: Path, res: Result, profile: Profile, today: date | None = None) -> Result:
    today = today or date.today()
    out = ws / "data" / "vacancies"
    out.mkdir(parents=True, exist_ok=True)
    res.path = out / f"collected-{today.isoformat()}.jsonl"
    res.path.write_text("".join(json.dumps(asdict(j), ensure_ascii=False) + "\n" for j in res.jobs))
    (out / "requirements.md").write_text(requirements_md(res, profile, today))
    return res


def load_companies(ws: Path) -> dict[str, list[str]] | None:
    path = ws / "data" / "vacancies" / "companies.json"
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except ValueError:
        return None


async def run(ws: Path, linkedin_file: Path | None = None) -> Result | None:
    profile = load_profile(ws)
    if profile is None:
        return None
    linkedin = load_linkedin(linkedin_file) if linkedin_file else None
    res = await collect(profile, load_companies(ws), linkedin=linkedin)
    return save(ws, res, profile)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Collect vacancies for market research (step 2).")
    parser.add_argument("workspace", nargs="?", default=".", help="repo root with data/context.md")
    parser.add_argument("--linkedin", type=Path, metavar="FILE",
                        help="JSON lines with LinkedIn jobs the agent read in Chrome, merged with the open sources")
    parser.add_argument("--linkedin-urls", action="store_true",
                        help="print the LinkedIn search URLs to open in Chrome and exit (no network)")
    parser.add_argument("--days", type=int, default=MAX_AGE_DAYS, help="freshness of the LinkedIn searches, in days")
    args = parser.parse_args()
    ws = Path(args.workspace).resolve()
    if args.linkedin_urls:
        profile = load_profile(ws)
        if profile is None:
            raise SystemExit("No target roles in data/context.json or data/context.md")
        print("\n".join(linkedin_search_urls(profile, args.days)))
        return
    if args.linkedin and not args.linkedin.is_file():
        raise SystemExit(f"No such file: {args.linkedin}")
    res = asyncio.run(run(ws, args.linkedin))
    if res is None:
        raise SystemExit("No target roles in data/context.json or data/context.md")
    print(f"{len(res.jobs)} jobs -> {res.path}; by source: {res.by_source}; errors: {list(res.errors)}")


if __name__ == "__main__":
    main()
