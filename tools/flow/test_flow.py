"""Tests for tools/flow. Run from the repo root: python3 -m unittest discover -s tools/flow -v"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import apply  # noqa: E402
import flow  # noqa: E402

SKILLS = ("onboarding", "grilling", "grill-me", "market-research", "job-apply", "job-monitor", "job-fit", "jd-match",
          "recruiter-messages", "linkedin-audit", "resume-review", "plain-language")


def full_context(pool: dict, **override: str) -> str:
    lines = ["# Контекст и цели (со слов пользователя, 2026-12-07)", ""]
    for q in pool["questions"]:
        lines.append(f"- {q['label']}: {override.get(q['id'], 'ответ')}")
    return "\n".join(lines) + "\n"


class Workspace(unittest.TestCase):
    """A throwaway repo: the real pool and plain-language skill, stub SKILL.md files for the rest."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))
        for name in SKILLS:
            folder = self.root / flow.SKILLS_DIR / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(f"---\nname: {name}\n---\nbody of {name}\n", encoding="utf-8")
        refs = self.root / flow.SKILLS_DIR / "onboarding" / "references"
        refs.mkdir()
        shutil.copy(REPO / flow.POOL, refs / "questions.json")
        (self.root / "data").mkdir()
        self.pool = flow.load_pool(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel: str, text: str = "x") -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def ready_context(self, **override: str) -> None:
        self.write(flow.CONTEXT, full_context(self.pool, **override))

    def hook(self, event: str, **fields) -> dict | None:
        return flow.run_hook(self.root, {"hook_event_name": event, "session_id": "s1", "cwd": str(self.root), **fields})

    def deny_reason(self, tool: str, **tool_input) -> str | None:
        out = self.hook("PreToolUse", tool_name=tool, tool_input=tool_input)
        return out["hookSpecificOutput"]["permissionDecisionReason"] if out else None

    def load(self, *names: str) -> None:
        for name in names:
            self.hook("PreToolUse", tool_name="Skill", tool_input={"skill": name})


class PoolTest(Workspace):
    def test_template_has_a_line_for_every_pool_question(self):
        template = (REPO / flow.SKILLS_DIR / "onboarding/references/context-template.md").read_text(encoding="utf-8")
        for q in self.pool["questions"]:
            self.assertIsNotNone(flow.find_answer(template, q["label"]), q["label"])
        labels = [q["label"] for q in self.pool["questions"]]
        self.assertEqual(len(labels), len(set(labels)))
        self.assertEqual({q["round"] for q in self.pool["questions"]}, {r["id"] for r in self.pool["rounds"]})

    def test_template_itself_is_not_an_answered_context(self):
        template = (REPO / flow.SKILLS_DIR / "onboarding/references/context-template.md").read_text(encoding="utf-8")
        answered = [q["label"] for q in self.pool["questions"] if flow.is_answered(flow.find_answer(template, q["label"]))]
        self.assertEqual(answered, [])  # "… (hint)" is a placeholder, not an answer

    def test_answers_refusals_and_blanks(self):
        text = "- Должность: Senior Backend Engineer\n- Компания: отказ\n- Грейд: TBD\n- Опыт:\n* Локация: пропущено.\n"
        self.assertEqual(flow.find_answer(text, "Должность"), "Senior Backend Engineer")
        self.assertTrue(flow.is_answered(flow.find_answer(text, "Компания")))  # a refusal is an answer
        self.assertTrue(flow.is_answered(flow.find_answer(text, "Локация")))
        self.assertFalse(flow.is_answered(flow.find_answer(text, "Грейд")))
        self.assertFalse(flow.is_answered(flow.find_answer(text, "Опыт")))
        self.assertFalse(flow.is_answered(flow.find_answer(text, "Формат")))  # no such line
        self.assertFalse(flow.is_answered("не нашёл информацию"))

    def test_context_problem_names_missing_questions(self):
        self.assertIn("нет файла", flow.context_problem(self.root))
        self.ready_context(markets="TBD", salary="")
        problem = flow.context_problem(self.root)
        self.assertIn("Целевые рынки", problem)
        self.assertIn("Минимальная зарплата", problem)
        self.assertNotIn("Целевые роли", problem)
        self.ready_context()
        self.assertIsNone(flow.context_problem(self.root))

    def test_pool_text_shows_questions_verbatim_with_known_answers(self):
        self.write(flow.DRAFT, "- Должность: Go-разработчик\n")
        text = flow.pool_text(self.root)
        self.assertIn("«В каких странах или юрисдикциях готовы работать?»", text)
        self.assertIn("[ответ: Go-разработчик] Должность", text)
        self.assertIn("[нет ответа] Целевые роли", text)
        self.assertIn("Азия", text)


class WiringTest(unittest.TestCase):
    """Every skill in the repo must be used: named in AGENTS.md and owned by a hook rule."""

    NO_RULE = {"grill-me": "the user's alias: it only calls grilling",
               "plain-language": "always on: its rules are injected at session start"}

    def test_every_skill_is_wired(self):
        skills = sorted(p.parent.name for p in (REPO / flow.SKILLS_DIR).glob("*/SKILL.md"))
        agents_md = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        ruled = {s for r in flow.FILE_RULES for g in r.skills for s in g}
        ruled |= {s for _, groups in flow.TOOL_RULES for g in groups for s in g}
        ruled |= {s for groups in flow.AGENT_RULES.values() for g in groups for s in g}
        self.assertEqual(ruled - set(skills), set(), "a rule names a skill that does not exist")
        for skill in skills:
            self.assertIn(f"`{skill}`", agents_md, f"{skill} is not in the AGENTS.md table")
            self.assertTrue(skill in ruled or skill in self.NO_RULE, f"no hook rule uses {skill}")

    def test_subagents_in_rules_exist(self):
        for name in flow.AGENT_RULES:
            self.assertTrue((REPO / ".agents/agents" / f"{name}.md").is_file(), name)


class SkillTrackingTest(Workspace):
    def test_skill_tool_read_and_slash_command_are_recorded(self):
        self.load("onboarding")
        self.hook("PreToolUse", tool_name="Read",
                  tool_input={"file_path": str(self.root / ".agents/skills/grilling/SKILL.md")})
        self.hook("UserPromptExpansion", command_name="job-fit")
        self.hook("UserPromptSubmit", prompt="/job-apply https://example.com/job")
        self.load("no-such-skill", "anthropic-skills:pdf")
        self.assertEqual(flow.recorded_skills(self.root, "s1"), {"onboarding", "grilling", "job-fit", "job-apply"})
        self.assertEqual(flow.recorded_skills(self.root, "other-session"), set())

    def test_subagent_loads_are_not_recorded(self):
        self.hook("PreToolUse", tool_name="Skill", tool_input={"skill": "onboarding"}, agent_id="a1")
        self.assertEqual(flow.recorded_skills(self.root, "s1"), set())

    def test_transcript_is_a_fallback(self):
        entries = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Skill", "input": {"skill": "market-research"}},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/x/.claude/skills/job-fit/SKILL.md"}}]}},
            {"type": "user", "message": {"content": "<command-name>/grill-me</command-name>"}},
            {"type": "assistant", "isSidechain": True, "message": {"content": [
                {"type": "tool_use", "name": "Skill", "input": {"skill": "job-apply"}}]}},
            {"type": "user", "message": {"content": "просто текст про Skill onboarding"}},
        ]
        path = self.write("t.jsonl", "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\nnot json\n")
        self.assertEqual(flow.transcript_skills(self.root, str(path)), {"market-research", "job-fit", "grill-me"})
        self.assertEqual(flow.transcript_skills(self.root, "/no/such/file"), set())


class GuardTest(Workspace):
    def test_context_needs_onboarding_and_grilling(self):
        target = str(self.root / flow.CONTEXT)
        reason = self.deny_reason("Write", file_path=target, content="x")
        self.assertIn("onboarding и grilling", reason)
        self.assertIn("flow.py pool", reason)
        self.load("onboarding")
        self.assertIn("grilling", self.deny_reason("Write", file_path=target, content="x"))
        self.load("grilling")
        self.assertIsNone(self.deny_reason("Write", file_path=target, content="x"))
        self.assertIsNone(self.deny_reason("Edit", file_path="data/onboarding-draft.md", old_string="a", new_string="b"))

    def test_later_steps_wait_for_a_complete_context(self):
        self.load("market-research")
        report = "data/reports/market-2026-12-07.md"
        self.assertIn("Сначала контекст", self.deny_reason("Write", file_path=report, content="x"))
        self.ready_context(markets="TBD")
        self.assertIn("Целевые рынки", self.deny_reason("Write", file_path=report, content="x"))
        self.ready_context()
        self.assertIsNone(self.deny_reason("Write", file_path=report, content="x"))

    def test_artifact_needs_its_skill(self):
        self.ready_context()
        reason = self.deny_reason("Write", file_path="data/reports/market-2026-12-07.md", content="x")
        self.assertIn("market-research", reason)
        self.assertIn("Чтобы писать data/job-log.md, нужен скилл job-fit или job-apply",
                      self.deny_reason("Edit", file_path="data/job-log.md", old_string="a", new_string="b"))
        self.load("job-fit")
        self.assertIsNone(self.deny_reason("Edit", file_path="data/job-log.md", old_string="a", new_string="b"))

    def test_open_files_and_files_outside_data_are_free(self):
        for path in ("data/profile.md", "data/cv.md", "data/inbox/cv.pdf", "README.md", "tools/flow/flow.py",
                     "/tmp/elsewhere.md"):
            self.assertIsNone(self.deny_reason("Write", file_path=path, content="x"), path)
        self.assertIn("Сначала контекст", self.deny_reason("Write", file_path="data/metrics.json", content="x"))

    def test_subagent_skips_skill_check_but_not_the_context_gate(self):
        review = {"file_path": "data/reviews/profile-2026-12-07.md", "content": "x"}
        out = self.hook("PreToolUse", tool_name="Write", tool_input=review, agent_id="a1", agent_type="profile-reviewer")
        self.assertIn("Сначала контекст", out["hookSpecificOutput"]["permissionDecisionReason"])
        self.ready_context()
        self.assertIsNone(self.hook("PreToolUse", tool_name="Write", tool_input=review, agent_id="a1"))
        self.assertIn("linkedin-audit", self.deny_reason("Write", **review))

    def test_application_folder_needs_the_gate(self):
        self.ready_context()
        self.load("job-apply")
        cover = "data/applications/2026-12-07-acme-backend/cover.md"
        self.assertIn("apply.py start", self.deny_reason("Write", file_path=cover, content="x"))
        self.write("data/applications/2026-12-07-acme-backend/gate.json", "{}")
        self.assertIsNone(self.deny_reason("Write", file_path=cover, content="x"))
        job = "data/applications/2026-12-07-acme-backend/job.md"  # the evidence map comes from jd-match
        self.assertIn("jd-match", self.deny_reason("Write", file_path=job, content="x"))
        self.load("jd-match")
        self.assertIsNone(self.deny_reason("Write", file_path=job, content="x"))

    def test_guarded_tools_and_subagents(self):
        self.assertIn("job-apply или job-monitor", self.deny_reason("mcp__claude-in-chrome__navigate", url="u"))
        self.assertIn("linkedin-audit", self.deny_reason("Agent", subagent_type="profile-reviewer", prompt="p"))
        self.assertIsNone(self.deny_reason("Agent", subagent_type="experience-researcher", prompt="p"))
        self.load("recruiter-messages", "linkedin-audit")
        self.assertIsNone(self.deny_reason("mcp__claude-in-chrome__navigate", url="u"))
        self.assertIsNone(self.deny_reason("Agent", subagent_type="profile-reviewer", prompt="p"))

    def test_every_skill_that_reads_linkedin_may_use_chrome(self):
        for skill in ("onboarding", "job-fit", "jd-match", "linkedin-audit", "recruiter-messages"):
            self.assertIn(skill, flow.CHROME_SKILLS)
        self.load("onboarding")
        self.assertIsNone(self.deny_reason("mcp__claude-in-chrome__get_page_text", tabId=1))

    def test_linkedin_mcp_is_blocked_always(self):
        self.load(*flow.CHROME_SKILLS)
        for tool in ("mcp__linkedin__search_jobs", "mcp__linkedin__send_message", "mcp__linkedin__submit_easy_apply"):
            self.assertIn("Chrome", self.deny_reason(tool))
        out = self.hook("PreToolUse", tool_name="mcp__linkedin__get_my_profile", tool_input={}, agent_id="a1")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")  # subagents too


class HookTextTest(Workspace):
    def context(self, out: dict | None) -> str:
        return out["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_session_start_gives_state_and_plain_language_rules(self):
        shutil.copy(REPO / flow.PLAIN, self.root / flow.PLAIN)
        text = self.context(self.hook("SessionStart", source="startup"))
        self.assertIn("Следующий шаг: Контекст", text)
        self.assertIn("onboarding и grilling", text)
        self.assertIn("plain-language", text)
        self.assertIn("Режь повторяющиеся утверждения", text)
        self.assertNotIn("name: plain-language", text)  # the frontmatter is stripped

    def test_prompt_reminder_only_while_context_is_not_ready(self):
        text = self.context(self.hook("UserPromptSubmit", prompt="давай начнём"))
        self.assertIn("ОБЯЗАТЕЛЬНО", text)
        self.assertIn("grill-me", text)
        self.ready_context()
        self.assertIsNone(self.hook("UserPromptSubmit", prompt="давай начнём"))

    def test_post_write_lists_missing_questions_verbatim(self):
        self.ready_context(markets="TBD")
        target = {"file_path": str(self.root / flow.CONTEXT), "content": "x"}
        text = self.context(self.hook("PostToolUse", tool_name="Write", tool_input=target))
        self.assertIn("Целевые рынки: «В каких странах или юрисдикциях готовы работать?»", text)
        self.ready_context()
        self.assertIn("Контекст полный", self.context(self.hook("PostToolUse", tool_name="Write", tool_input=target)))

    def test_post_write_lints_user_facing_text_only(self):
        long_sentence = " ".join(["слово"] * 35) + "."
        text = self.context(self.hook("PostToolUse", tool_name="Write",
                                      tool_input={"file_path": "README.md", "content": long_sentence + " Важно отметить, что да."}))
        self.assertIn("длинное предложение (35 слов)", text)
        self.assertIn("штамп: «важно отметить»", text)
        self.assertIsNone(self.hook("PostToolUse", tool_name="Write",
                                    tool_input={"file_path": "tools/x.py", "content": long_sentence}))
        table = "| " + " | ".join(["ячейка"] * 40) + " |\n```\n" + long_sentence + "\n```\nКороткая фраза."
        self.assertEqual(flow.lint(table), [])

    def test_state_marks_stale_artifacts(self):
        self.write("data/reports/market-2026-11-01.md")
        old = datetime.now().timestamp() - 3600
        os.utime(self.root / "data/reports/market-2026-11-01.md", (old, old))
        self.ready_context()
        steps = {s.key: s for s in flow.flow_state(self.root)}
        self.assertTrue(steps["context"].ok)
        self.assertIn("контекст новее", steps["market"].detail)
        self.assertNotIn("cv", steps)

    def test_cli_hook_fails_open_and_emits_json(self):
        env = {**os.environ, "FLOW_ROOT": str(self.root)}
        run = lambda stdin: subprocess.run([sys.executable, str(HERE / "flow.py"), "hook"], input=stdin, text=True,
                                           capture_output=True, env=env)
        bad = run("not json")
        self.assertEqual((bad.returncode, bad.stdout), (0, ""))
        self.assertIn("letting the action through", bad.stderr)
        deny = run(json.dumps({"hook_event_name": "PreToolUse", "session_id": "s", "tool_name": "Write",
                               "tool_input": {"file_path": str(self.root / flow.CONTEXT), "content": "x"}}))
        self.assertEqual(json.loads(deny.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        quiet = run(json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}))
        self.assertEqual((quiet.returncode, quiet.stdout), (0, ""))


class ApplyTest(Workspace):
    NOW = datetime(2026, 12, 7, 12, 0, 0)
    PROFILE = ("# Ответы для форм отклика (подтверждено пользователем, 2026-12-07)\n"
               "- Откликов в день, всего: 2\n- Из них Easy Apply в LinkedIn: 1\n")

    def setUp(self):
        super().setUp()
        self.ready_context(apply_mode="Авто: агент откликается сам")
        self.write(apply.PROFILE, self.PROFILE)

    def start(self, company="Acme Inc", role="Senior Backend Engineer", url="https://acme.example/jobs/1",
              verdict="GO", channel="site", minutes=0):
        return apply.start(self.root, company, role, url, verdict, channel, now=self.NOW + timedelta(minutes=minutes))

    def test_start_creates_the_gate_and_finish_logs_it(self):
        gate = self.start()
        self.assertEqual((gate["mode"], gate["folder"]), ("auto", "data/applications/2026-12-07-acme-inc-senior-backend-engineer"))
        self.assertTrue((self.root / gate["folder"] / "gate.json").exists())
        apply.finish(self.root, gate["folder"], "sent", "application submitted", now=self.NOW + timedelta(minutes=5))
        log = (self.root / apply.JOB_LOG).read_text(encoding="utf-8").splitlines()
        self.assertEqual(log[0], "# Журнал вакансий и откликов")
        self.assertIn("2026-12-07 · отклик · Acme Inc · Senior Backend Engineer", log[2])
        self.assertIn("отправлено", log[2])

    def test_context_exclusions(self):
        context = self.root / flow.CONTEXT
        context.write_text(context.read_text(encoding="utf-8") +
                           "\n- Стоп-лист компаний: Initech, Globex\n"
                           "- Не откликаться на грейды: Senior, Sr, Lead, Старший\n", encoding="utf-8")
        with self.assertRaisesRegex(apply.Refused, "стоп-листе"):
            self.start(company="Initech Ltd", role="Backend Engineer (Go)")
        with self.assertRaisesRegex(apply.Refused, "грейд «senior»"):
            self.start(role="Senior Backend Engineer")
        with self.assertRaisesRegex(apply.Refused, "грейд «sr»"):
            self.start(role="Sr. Go Developer")
        with self.assertRaisesRegex(apply.Refused, "грейд «старший»"):
            self.start(role="Старший Go-разработчик")
        gate = self.start(company="Acme Inc", role="Golang Developer")
        self.assertEqual(gate["status"], "started")

    def test_prerequisites(self):
        self.write(apply.PROFILE, "# Ответы для форм отклика (подтверждено пользователем, YYYY-MM-DD)\n")
        with self.assertRaisesRegex(apply.Refused, "не подтверждён"):
            self.start()
        (self.root / apply.PROFILE).unlink()
        with self.assertRaisesRegex(apply.Refused, "нет data/apply-profile.md"):
            self.start()
        self.write(apply.PROFILE, self.PROFILE)
        with self.assertRaisesRegex(apply.Refused, "SKIP"):
            self.start(verdict="SKIP")
        self.ready_context(apply_mode="Отклики не нужны")
        with self.assertRaisesRegex(apply.Refused, "не нужны"):
            self.start()
        self.ready_context(markets="TBD")
        with self.assertRaisesRegex(apply.Refused, "контекст не готов"):
            self.start()

    def test_mode_follows_context_and_verdict(self):
        self.assertEqual(self.start(verdict="CAVEATS")["mode"], "ask")  # caveats always need the user's yes
        self.ready_context(apply_mode="Спрашивать каждый раз")
        self.assertEqual(self.start(company="Other")["mode"], "ask")

    def test_repeats_are_refused_and_resume_is_allowed(self):
        first = self.start()
        self.assertEqual(self.start()["folder"], first["folder"])  # still open: the same application
        apply.finish(self.root, first["folder"], "sent", now=self.NOW)
        with self.assertRaisesRegex(apply.Refused, "повтор"):
            self.start(company="ACME, Inc.", role="Backend Engineer", url="https://other", minutes=10)
        apply.start(self.root, "Acme Inc", "Product Designer", "https://acme.example/jobs/2", "GO",
                    now=self.NOW + timedelta(minutes=10))  # another role in the same company is fine
        later = self.NOW + timedelta(days=apply.REPEAT_DAYS + 1)
        self.assertEqual(apply.start(self.root, "Acme Inc", "Senior Backend Engineer", "https://acme.example/jobs/1",
                                     "GO", now=later)["status"], "started")

    def test_daily_limits_pause_and_skipped(self):
        a = self.start(company="A", channel="easy-apply")
        apply.finish(self.root, a["folder"], "sent", now=self.NOW)
        with self.assertRaisesRegex(apply.Refused, "пауза"):
            apply.start(self.root, "B", "Backend Engineer", "https://b", "GO", now=self.NOW + timedelta(seconds=10))
        with self.assertRaisesRegex(apply.Refused, "Easy Apply исчерпан"):
            self.start(company="B", channel="easy-apply", minutes=5)
        b = self.start(company="B", minutes=5)
        apply.finish(self.root, b["folder"], "skipped", now=self.NOW + timedelta(minutes=6))  # frees the slot
        self.start(company="C", minutes=7)
        with self.assertRaisesRegex(apply.Refused, "дневной лимит исчерпан: 2 из 2"):
            self.start(company="D", minutes=8)
        self.assertEqual(self.start(company="D", minutes=24 * 60)["status"], "started")  # a new day
        self.assertIn("Отклики сегодня: 2 из 2", apply.status_text(self.root, now=self.NOW))

    def test_finish_needs_a_gate(self):
        with self.assertRaisesRegex(apply.Refused, "gate.json"):
            apply.finish(self.root, "data/applications/nope", "sent")


if __name__ == "__main__":
    unittest.main()
