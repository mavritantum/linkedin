import os
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from linkedin_bot import render, schedule, workspace
from linkedin_bot.store import Store


class RenderTest(unittest.TestCase):
    def test_basic_markdown(self):
        out = render.md_to_html("## Итог\n**жирно** и `a<b` [ссылка](https://x.io/a?b=1&c=2)\n- пункт")
        self.assertIn("<b>Итог</b>", out)
        self.assertIn("<b>жирно</b>", out)
        self.assertIn("<code>a&lt;b</code>", out)
        self.assertIn('<a href="https://x.io/a?b=1&amp;c=2">ссылка</a>', out)
        self.assertIn("• пункт", out)

    def test_escapes_raw_html(self):
        self.assertEqual(render.md_to_html("<script>&"), "&lt;script&gt;&amp;")

    def test_code_block_untouched(self):
        out = render.md_to_html("```\n**not bold** <x>\n```")
        self.assertEqual(out, "<pre>**not bold** &lt;x&gt;</pre>")

    def test_split_balances_tags(self):
        text = "<b>" + "слово " * 1500 + "</b>"
        parts = render.split(text, limit=1000)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertLessEqual(len(p), 1010)
            self.assertEqual(p.count("<b>"), p.count("</b>"))


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        for d in (".agents/skills", "tools", "harness/linkedin_harness", "harness/examples", "data",
                  "research_notes/vendored"):
            (self.repo / d).mkdir(parents=True)
        for f in ("AGENTS.md", "CLAUDE.md", ".env", ".env.example", "data/context.md", "research_notes/vendored/x.md"):
            (self.repo / f).write_text("x")
        self.ws = workspace.ensure(self.repo, base / "state" / "workspace")

    def tearDown(self):
        self.tmp.cleanup()

    def test_layout(self):
        self.assertTrue((self.ws / ".claude").is_symlink())
        self.assertTrue((self.ws / "data" / "inbox").is_dir())
        harness = self.ws / "harness"
        self.assertFalse(harness.is_symlink())
        self.assertTrue((harness / "linkedin_harness").is_symlink())
        # `cd harness && ../data` must land in the workspace, not the repo
        self.assertEqual(Path(os.path.realpath(harness / "..")) / "data", Path(os.path.realpath(self.ws / "data")))
        workspace.ensure(self.repo, self.ws)  # idempotent

    def test_repo_as_workspace_adds_no_links(self):
        ws = workspace.ensure(self.repo, self.repo)
        self.assertFalse((ws / ".claude").exists())
        self.assertTrue((ws / "data" / "inbox").is_dir())

    def check(self, tool, path, ws=None):
        return workspace.check_path(tool, {"file_path": path}, ws or self.ws, self.repo)

    def test_guard_allows_own_files(self):
        self.assertIsNone(self.check("Write", "data/context.md"))
        self.assertIsNone(self.check("Write", "research_notes/topic/n.md"))
        self.assertIsNone(self.check("Read", str(self.ws / "data" / "x.md")))
        self.assertIsNone(self.check("Read", ".agents/skills"))  # shared skills, read-only
        self.assertIsNone(self.check("Read", ".env.example", ws=self.repo))

    def test_guard_blocks_secrets_and_shared_writes(self):
        self.assertIsNotNone(self.check("Read", str(self.repo / ".env")))
        self.assertIsNotNone(self.check("Read", ".env", ws=self.repo))
        self.assertIsNotNone(self.check("Read", ".git/config", ws=self.repo))
        self.assertIsNotNone(self.check("Read", "/etc/passwd"))
        self.assertIsNotNone(self.check("Write", ".agents/skills/x/SKILL.md"))
        self.assertIsNotNone(self.check("Edit", "harness/linkedin_harness/core.py"))
        self.assertIsNotNone(self.check("Write", "AGENTS.md", ws=self.repo))
        self.assertIsNotNone(self.check("Write", "../outside.md"))

    def test_wipe_keeps_shared(self):
        (self.repo / "data" / "inbox").mkdir(exist_ok=True)
        (self.repo / "data" / "inbox" / "cv.pdf").write_text("x")
        workspace.wipe(self.repo)
        self.assertFalse((self.repo / "data" / "context.md").exists())
        self.assertTrue((self.repo / "data" / "inbox").is_dir())
        self.assertFalse((self.repo / "data" / "inbox" / "cv.pdf").exists())
        self.assertTrue((self.repo / "research_notes" / "vendored" / "x.md").exists())
        self.assertTrue((self.repo / "AGENTS.md").exists())

    def test_safe_filename(self):
        self.assertEqual(workspace.safe_filename("../../etc/passwd"), "passwd")
        self.assertEqual(workspace.safe_filename("Profile (1).pdf"), "Profile_1_.pdf")


class ScheduleTest(unittest.TestCase):
    m = {"enabled": True, "start_hour": 10, "end_hour": 20, "timezone": "Europe/Berlin", "ticks_per_day": 3}

    def test_ticks_stay_in_hours_and_apart(self):
        rng = random.Random(1)
        now = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)
        last = None
        for _ in range(30):
            t = schedule.next_tick(self.m, now=now, last=last, rng=rng)
            local = t.astimezone(schedule.ZoneInfo("Europe/Berlin"))
            self.assertTrue(10 <= local.hour < 20 or (local.hour == 20 and local.minute == 0), local)
            if last:
                self.assertGreaterEqual(t - last, schedule.MIN_GAP)
            last = now = t

    def test_after_hours_rolls_to_next_day(self):
        now = datetime(2026, 11, 27, 21, 0, tzinfo=timezone.utc)
        t = schedule.next_tick(self.m, now=now, rng=random.Random(0))
        self.assertEqual(t.astimezone(schedule.ZoneInfo("Europe/Berlin")).day, 28)


class StoreTest(unittest.TestCase):
    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            s = Store(Path(d) / "db.sqlite3")
            self.assertIsNone(s.owner_id)
            s.owner_id = 42
            s.session_id = "abc"
            s.monitor = {"enabled": True}
            s.add_spend(0.5)
            s.add_spend(0.25)
            s2 = Store(Path(d) / "db.sqlite3")
            self.assertEqual((s2.owner_id, s2.session_id, s2.monitor), (42, "abc", {"enabled": True}))
            self.assertAlmostEqual(s2.spent_today(), 0.75)
            s2.session_id = None
            self.assertIsNone(s2.session_id)


if __name__ == "__main__":
    unittest.main()
