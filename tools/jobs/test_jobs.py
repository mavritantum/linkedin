"""Tests for tools/jobs/jobs.py. Run from the repo root: uv run --with httpx --with mcp python -m unittest discover -s tools/jobs -v"""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).parent))
import jobs  # noqa: E402


class JobsTest(unittest.TestCase):
    def test_title_matching_ignores_seniority_and_synonyms(self):
        roles = [jobs.role_terms("Senior Backend Engineer")]
        self.assertTrue(jobs.title_matches("Back-end Developer (Go)", roles))
        self.assertTrue(jobs.title_matches("Staff Backend Software Engineer", roles))
        self.assertFalse(jobs.title_matches("Frontend Engineer", roles))
        self.assertFalse(jobs.title_matches("Backend Team Manager", roles))

    def test_markets(self):
        asia = jobs.market_terms(["Азия"])
        self.assertTrue(jobs.location_matches("Singapore", asia))
        self.assertTrue(jobs.location_matches("Worldwide", asia))
        self.assertTrue(jobs.location_matches("", asia))  # unknown location is kept
        self.assertFalse(jobs.location_matches("United States", asia))
        typed = jobs.market_terms(["Сингапур"])
        self.assertTrue(jobs.location_matches("Singapore, SG", typed))
        self.assertIsNone(jobs.market_terms(["Любая страна, удалённо"]))

    def test_short_terms_are_case_sensitive(self):
        js = [jobs.Job("x", "u1", "t", "c", text="We use Go and REST"), jobs.Job("x", "u2", "t", "c", text="ready to go, rest")]
        self.assertEqual(dict(jobs.count_terms(js, ["Go", "REST"])), {"Go": 1, "REST": 1})

    def test_collect_filters_dedupes_and_survives_a_dead_source(self):
        today = jobs.date(2026, 11, 27)

        def handler(request):
            host = request.url.host
            if host == "himalayas.app":
                if request.url.params.get("page") != "1":
                    return httpx.Response(200, json={"jobs": []})
                return httpx.Response(200, json={"jobs": [
                    {"title": "Senior Backend Engineer", "companyName": "A", "locationRestrictions": ["Singapore"],
                     "pubDate": "2026-11-20T00:00:00Z", "applicationLink": "https://h/1"},
                    {"title": "Senior Backend Engineer", "companyName": "A", "locationRestrictions": ["Singapore"],
                     "pubDate": "2026-11-20T00:00:00Z", "applicationLink": "https://h/1-dup"},
                    {"title": "Backend Engineer", "companyName": "B", "locationRestrictions": ["United States"],
                     "pubDate": "2026-11-20T00:00:00Z", "applicationLink": "https://h/2"},
                    {"title": "Backend Engineer", "companyName": "C", "locationRestrictions": [],
                     "pubDate": "2026-09-01T00:00:00Z", "applicationLink": "https://h/3"},
                ]})
            if host == "remoteok.com":
                return httpx.Response(500)
            return httpx.Response(200, json={"jobs": [], "data": [], "hits": []})

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await jobs.collect(jobs.Profile(["Senior Backend Engineer"], ["Азия"]), client=client, today=today)

        async def no_pause(_):
            pass

        with mock.patch.object(jobs.asyncio, "sleep", no_pause), self.assertLogs("jobs", "WARNING"):
            res = asyncio.run(go())
        self.assertEqual([j.url for j in res.jobs], ["https://h/1"])  # dup, wrong market and stale are dropped
        self.assertIn("remoteok", res.errors)

    def test_profile_from_context_md(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "data").mkdir()
            (ws / "data" / "context.md").write_text(
                "# Контекст\n\n## Цель\n"
                "- Целевые роли: Senior Backend Engineer, Platform Engineer\n"
                "- Целевые рынки: Азия, Сингапур\n\n"
                "## Стек\n- Защищаемый стек: Go, Kafka\n- Знаю поверхностно: Rust\n")
            p = jobs.load_profile(ws)
            self.assertEqual(p.roles, ["Senior Backend Engineer", "Platform Engineer"])
            self.assertEqual(p.markets, ["Азия", "Сингапур"])
            self.assertEqual(p.skills, ["Go", "Kafka"])


    def test_anywhere_market_survives_comma_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "data").mkdir()
            (ws / "data" / "context.md").write_text(
                "- Целевые роли: Go Backend Engineer\n- Целевые рынки: Любая страна, удалённо\n")
            p = jobs.load_profile(ws)
            self.assertEqual(p.markets, ["Любая страна, удалённо"])
            self.assertIsNone(jobs.market_terms(p.markets))

class LinkedInJobsTest(unittest.TestCase):
    PAYLOAD = {
        "job_ids": ["111", "222", "333"],
        "references": {"search_results": [
            {"kind": "job", "url": "/jobs/view/111/", "text": "Senior Backend Engineer"},
            {"kind": "job", "url": "/jobs/view/222/", "text": "Product Designer"},
            {"kind": "company", "url": "/company/acme/", "text": "Acme"},
        ]},
        "sections": {"search_results": "Senior Backend Engineer\nAcme\nSingapore (Hybrid)\nProduct Designer\nB\nTokyo"},
    }

    def test_parse_search(self):
        found = jobs.parse_search(self.PAYLOAD)
        self.assertEqual([j.url for j in found], ["https://www.linkedin.com/jobs/view/111/",
                                                 "https://www.linkedin.com/jobs/view/222/",
                                                 "https://www.linkedin.com/jobs/view/333/"])
        self.assertEqual((found[0].company, found[0].location), ("Acme", "Singapore (Hybrid)"))
        self.assertEqual(found[2].title, "")  # an id without a labelled link: dropped later by the title filter

    def test_payload_errors_raise(self):
        err = type("R", (), {"is_error": True, "content": [type("C", (), {"text": "A LinkedIn login window is open"})()]})()
        with self.assertRaises(jobs.LinkedInUnavailable):
            jobs._tool_payload(err)
        ok = type("R", (), {"is_error": False, "structured_content": self.PAYLOAD, "content": []})()
        self.assertEqual(jobs._tool_payload(ok)["job_ids"], ["111", "222", "333"])

    def test_searches_put_market_into_keywords_and_are_capped(self):
        p = jobs.Profile(["Senior Backend Engineer", "Platform Engineer"], ["Азия", "Сингапур"])
        self.assertEqual(jobs.linkedin_searches(p), ["Senior Backend Engineer Asia", "Platform Engineer Asia",
                                                     "Senior Backend Engineer singapore"])

    def test_linkedin_mode_without_url_reports_error(self):
        with self.assertLogs("jobs", "WARNING"):
            res = asyncio.run(jobs.collect(jobs.Profile(["Backend Engineer"]), mode="linkedin", linkedin_url=None))
        self.assertEqual(res.jobs, [])
        self.assertIn("linkedin", res.errors)

    def test_counts_only_over_jobs_with_text(self):
        res = jobs.Result([jobs.Job("linkedin", "u1", "Backend Engineer", "A"),
                           jobs.Job("hn", "u2", "Backend Engineer", "B", text="Kafka and Go")], {"hn": 1, "linkedin": 1}, {})
        md = jobs.requirements_md(res, jobs.Profile(["Backend Engineer"]), jobs.date(2026, 11, 27), "both")
        self.assertIn("2 вакансий", md)
        self.assertIn("Kafka: 1 из 1", md)


if __name__ == "__main__":
    unittest.main()
