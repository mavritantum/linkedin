# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27", "mcp>=1.10"]
# ///
"""Collects vacancies deterministically for step 2 (market research): as many as the sources give.

Three modes (MODES): open sources only, open sources + LinkedIn, LinkedIn only.

Open sources need no account and no key, and each is asked a handful of times per run:
- Himalayas search API (remote jobs, ~20 per page)
- Hacker News "Who is hiring?" (latest monthly thread, via the Algolia API)
- Remotive, Jobicy, RemoteOK (remote boards; they ask to credit them with a link — every job keeps its URL)
- Arbeitnow (mostly Germany and the EU)
- Greenhouse / Lever / Ashby boards of specific companies listed in data/vacancies/companies.json (optional)

LinkedIn goes through the user's own session in a LinkedIn MCP server reachable over HTTP
(tools/linkedin-mcp.sh). Its public pages sit behind a bot check, so there is no account-free way in.
It must stay low-volume, so a run makes at most LI_SEARCHES searches, each reading up to 10 result pages
in one call (~25 jobs a page), plus LI_DETAILS full postings, with pauses.

Filters come from data/context.md: target roles (title match), markets (location match), freshness.
Output: data/vacancies/collected-<date>.jsonl and data/vacancies/requirements.md (term counts).

CLI (from the repo root): uv run tools/jobs/jobs.py [workspace] [open|both|linkedin] [mcp-url]
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import random
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("jobs")

MAX_AGE_DAYS = 30
MODES = {"open": "Открытые источники", "both": "Открытые + LinkedIn", "linkedin": "Только LinkedIn"}
LI_SEARCHES = 3  # search_jobs calls per run, each up to LI_PAGES pages
LI_PAGES = 10
LI_DETAILS = 20  # get_job_details calls per run: full texts for the requirement counts
LI_PAUSE = (4.0, 9.0)  # seconds between LinkedIn calls, random within the range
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

MARKET_EN = {
    "Европа (ЕС)": "Europe", "Великобритания": "United Kingdom", "США и Канада": "United States", "Азия": "Asia",
    "ОАЭ и Ближний Восток": "United Arab Emirates", "Латинская Америка": "Latin America", ANYWHERE: "Remote",
}


class LinkedInUnavailable(RuntimeError):
    """The MCP answered with an error: no session, a login window waiting, a captcha."""


def linkedin_searches(profile: Profile) -> list[str]:
    """Keyword strings for search_jobs: role + market, since LinkedIn's new search ignores the location filter."""
    places = [MARKET_EN.get(m) or RU_COUNTRIES.get(m.lower().strip(), m) for m in profile.markets] or ["Remote"]
    out = [f"{role} {place}" for place in places for role in profile.roles]
    return list(dict.fromkeys(out))[:LI_SEARCHES]


def _tool_payload(result: Any) -> dict:
    if getattr(result, "is_error", False):
        texts = [getattr(c, "text", "") for c in getattr(result, "content", None) or []]
        raise LinkedInUnavailable(" ".join(texts)[:300] or "LinkedIn MCP error")
    data = getattr(result, "structured_content", None)
    if isinstance(data, dict):
        return data.get("result", data) if set(data) == {"result"} else data
    for c in getattr(result, "content", None) or []:
        try:
            return json.loads(getattr(c, "text", ""))
        except ValueError:
            continue
    return {}


def parse_search(payload: dict) -> list[Job]:
    """search_jobs → jobs with title (from the result links) and, best effort, company and location."""
    raw = "\n".join((payload.get("sections") or {}).values())
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    titles: dict[str, str] = {}
    for ref in (payload.get("references") or {}).get("search_results") or []:
        m = re.search(r"/jobs/view/(\d+)", str(ref.get("url", "")))
        if ref.get("kind") == "job" and m and ref.get("text"):
            titles.setdefault(m.group(1), ref["text"].strip())
    out = []
    for job_id in payload.get("job_ids") or []:
        title = titles.get(job_id, "")
        company = location = ""
        if title in lines:  # a result card reads: title, company, location
            i = lines.index(title)
            company = lines[i + 1] if i + 1 < len(lines) else ""
            location = lines[i + 2] if i + 2 < len(lines) else ""
        out.append(Job("linkedin", f"https://www.linkedin.com/jobs/view/{job_id}/", title, company, location))
    return out


async def linkedin_jobs(url: str, profile: Profile, roles: list[set[str]], pause=asyncio.sleep) -> list[Job]:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def wait() -> None:
        await pause(random.uniform(*LI_PAUSE))

    found: list[Job] = []
    async with streamable_http_client(url) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            for i, keywords in enumerate(linkedin_searches(profile)):
                if i:
                    await wait()
                args = {"keywords": keywords, "max_pages": LI_PAGES, "date_posted": "past_month"}
                found += parse_search(_tool_payload(await session.call_tool("search_jobs", args,
                                                                            read_timeout_seconds=330)))
            seen: set[str] = set()
            jobs = [j for j in found if title_matches(j.title, roles) and not (j.url in seen or seen.add(j.url))]
            for job in jobs[:LI_DETAILS]:
                await wait()
                job_id = job.url.rstrip("/").rsplit("/", 1)[-1]
                try:
                    payload = _tool_payload(await session.call_tool("get_job_details", {"job_id": job_id},
                                                                    read_timeout_seconds=120))
                except LinkedInUnavailable:
                    break  # keep what we have; the search part already succeeded
                job.text = _text((payload.get("sections") or {}).get("job_posting"))
    return jobs


# -------------------------------------------------------------------- collect


@dataclass
class Result:
    jobs: list[Job]
    by_source: dict[str, int]
    errors: dict[str, str]
    path: Path | None = None


async def collect(profile: Profile, companies: dict[str, list[str]] | None = None,
                  client: httpx.AsyncClient | None = None, today: date | None = None,
                  mode: str = "open", linkedin_url: str | None = None) -> Result:
    today = today or date.today()
    roles = [role_terms(r) for r in profile.roles]
    queries = sorted({" ".join(sorted(t - {"<eng>"})) + " engineer" if "<eng>" in t else " ".join(sorted(t))
                      for t in roles if t})
    tags = sorted({sorted(t - {"<eng>"})[0] for t in roles if t - {"<eng>"}})
    own = client is None
    client = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": UA}, follow_redirects=True)
    tasks: dict[str, Any] = {}
    if mode in ("open", "both"):
        tasks.update({"remoteok": remoteok(client), "arbeitnow": arbeitnow(client),
                      "hn": hn_who_is_hiring(client), "remotive": remotive(client)})
        for q in queries:
            tasks[f"himalayas:{q}"] = himalayas(client, q)
        for t in tags:
            tasks[f"jobicy:{t}"] = jobicy(client, t)
        if companies:
            tasks["ats"] = ats_boards(client, companies)
    if mode in ("both", "linkedin"):
        tasks["linkedin"] = (linkedin_jobs(linkedin_url, profile, roles) if linkedin_url
                             else _fail(LinkedInUnavailable("LinkedIn не подключён")))
    try:
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    finally:
        if own:
            await client.aclose()
    terms = market_terms(profile.markets)
    oldest = (today - timedelta(days=MAX_AGE_DAYS)).isoformat()
    seen: set[tuple[str, str]] = set()
    jobs: list[Job] = []
    by_source: dict[str, int] = {}
    errors: dict[str, str] = {}
    for name, res in zip(tasks, results):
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


async def _fail(exc: Exception) -> list[Job]:
    raise exc


def requirements_md(res: Result, profile: Profile, today: date, mode: str = "open") -> str:
    with_text = [j for j in res.jobs if j.text]
    n = len(with_text)  # counts only over jobs whose text was read (LinkedIn gives text for LI_DETAILS of them)
    lines = [
        f"# Требования из выборки вакансий ({today.isoformat()})",
        "",
        f"Собрано ботом ({MODES[mode]}): {len(res.jobs)} вакансий за последние {MAX_AGE_DAYS} дней, "
        f"с текстом — {n}; частоты ниже — по ним. Это выборка, а не статистика рынка.",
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


def save(ws: Path, res: Result, profile: Profile, today: date | None = None, mode: str = "open") -> Result:
    today = today or date.today()
    out = ws / "data" / "vacancies"
    out.mkdir(parents=True, exist_ok=True)
    res.path = out / f"collected-{today.isoformat()}.jsonl"
    res.path.write_text("".join(json.dumps(asdict(j), ensure_ascii=False) + "\n" for j in res.jobs))
    (out / "requirements.md").write_text(requirements_md(res, profile, today, mode))
    return res


def load_companies(ws: Path) -> dict[str, list[str]] | None:
    path = ws / "data" / "vacancies" / "companies.json"
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except ValueError:
        return None


async def run(ws: Path, mode: str = "open", linkedin_url: str | None = None) -> Result | None:
    profile = load_profile(ws)
    if profile is None:
        return None
    res = await collect(profile, load_companies(ws), mode=mode, linkedin_url=linkedin_url)
    return save(ws, res, profile, mode=mode)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if len(sys.argv) > 2 and sys.argv[2] not in MODES:
        raise SystemExit(f"Unknown mode {sys.argv[2]!r}; use one of: {', '.join(MODES)}")
    ws = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    mode = sys.argv[2] if len(sys.argv) > 2 else "open"
    res = asyncio.run(run(ws, mode, sys.argv[3] if len(sys.argv) > 3 else None))
    if res is None:
        raise SystemExit("No target roles in data/context.json or data/context.md")
    print(f"{len(res.jobs)} jobs -> {res.path}; by source: {res.by_source}; errors: {list(res.errors)}")


if __name__ == "__main__":
    main()
