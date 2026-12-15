#!/usr/bin/env python3
"""Deterministic flow helpers for the LinkedIn workspace. Standard library only.

Two ways to run it:
- Claude Code hooks (.claude/settings.json):  flow.py hook      (the hook JSON arrives on stdin)
- CLI from the repo root:                     flow.py state | pool | check-context

What the hooks do:
- SessionStart: put the flow state, the mandatory skills and the plain-language rules into the context.
- UserPromptSubmit: while data/context.md is missing or incomplete, repeat that onboarding comes first.
- PreToolUse: remember which skills were loaded; refuse to write an artifact under data/ (or to call a
  guarded tool) before its owning skill was loaded; refuse to write anything past step 1 while
  data/context.md does not answer the whole onboarding question pool.
- PostToolUse: after data/context.md is written, list the pool questions it still does not answer; after a
  user-facing text is written, point at long sentences and filler phrases.

Every hook fails open: a bug or a missing file here must never block the user's work.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path

SKILLS_DIR = ".agents/skills"
POOL = ".agents/skills/onboarding/references/questions.json"
PLAIN = ".agents/skills/plain-language/SKILL.md"
CONTEXT = "data/context.md"
DRAFT = "data/onboarding-draft.md"
STATE_DIR = "data/.flow"
FRESH_DAYS = 30  # a market report older than this is stale
SESSION_TTL_DAYS = 30
NOT_ANSWERED = {"", "tbd", "…", "...", "?", "-", "—", "не нашёл информацию", "не нашел информацию"}
POOL_HINT = "Вопросы задавай дословно из пула: `python3 tools/flow/flow.py pool`."


def find_root() -> Path:
    override = os.environ.get("FLOW_ROOT")
    return Path(override).resolve() if override else Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------- the pool


def load_pool(root: Path) -> dict:
    return json.loads((root / POOL).read_text(encoding="utf-8"))


def find_answer(text: str, label: str) -> str | None:
    """The value of the line «- <label>: <value>» in a context file, or None when there is no such line."""
    m = re.search(rf"^[ \t]*[-*][ \t]*{re.escape(label)}[ \t]*:[ \t]*(.*)$", text, re.MULTILINE)
    return m.group(1).strip() if m else None


def is_answered(value: str | None) -> bool:
    """True for a real answer and for an explicit refusal; False for an empty line, TBD and the like."""
    if value is None:
        return False
    v = value.strip().lower()
    if v.startswith(("…", "...", "tbd")):  # a template placeholder, with or without a hint after it
        return False
    return v.strip(" .") not in NOT_ANSWERED


def missing_questions(text: str, pool: dict) -> list[dict]:
    return [q for q in pool["questions"] if not is_answered(find_answer(text, q["label"]))]


def context_problem(root: Path) -> str | None:
    """None when data/context.md answers the whole pool, else a short reason in Russian."""
    path = root / CONTEXT
    if not path.exists():
        return f"нет файла {CONTEXT}"
    missing = missing_questions(path.read_text(encoding="utf-8"), load_pool(root))
    if missing:
        return f"в {CONTEXT} нет ответов на вопросы пула: " + ", ".join(q["label"] for q in missing)
    return None


def pool_text(root: Path) -> str:
    """The pool as the agent should ask it, with the answers already present in the context or the draft."""
    pool = load_pool(root)
    source = next((p for p in (root / CONTEXT, root / DRAFT) if p.exists()), None)
    text = source.read_text(encoding="utf-8") if source else ""
    out = [f"Пул вопросов онбординга ({len(pool['questions'])} вопросов). "
           f"Ответы взяты из: {source.relative_to(root) if source else 'пока ниоткуда'}.", ""]
    for n, rnd in enumerate(pool["rounds"], 1):
        out.append(f"Раунд {n}. {rnd['title']}. {rnd.get('note', '')}".rstrip())
        for q in (q for q in pool["questions"] if q["round"] == rnd["id"]):
            value = find_answer(text, q["label"])
            status = f"ответ: {value}" if is_answered(value) else "нет ответа"
            out.append(f"- [{status}] {q['label']} — «{q['text']}»")
            notes = []
            if q.get("options"):
                kind = "можно несколько" if q.get("multi") else "один вариант"
                notes.append(f"варианты ({kind}): " + " / ".join(q["options"]))
            if q.get("custom"):
                notes.append("можно ответить своими словами")
            if q.get("default"):
                notes.append(f"рекомендуемый ответ: {q['default']}")
            if q.get("fact"):
                notes.append("факт: бери из профиля или CV, если он там есть")
            if q.get("skip"):
                notes.append("можно пропустить — тогда запиши «пропущено»")
            if notes:
                out.append("  " + "; ".join(notes))
        out.append("")
    out.append("В context.md каждому вопросу соответствует строка «- <название>: <ответ>». "
               "Отказ отвечать записывай словом «отказ». TBD и пустые строки хук не примет.")
    return "\n".join(out)


# ------------------------------------------------------------------ flow state


@dataclass
class Step:
    key: str
    title: str
    ok: bool
    detail: str
    todo: str = ""  # what to do when not ok


def _latest(root: Path, pattern: str) -> Path | None:
    files = sorted(root.glob(pattern), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def flow_state(root: Path, now: float | None = None) -> list[Step]:
    now = now or time.time()
    problem = context_problem(root)
    steps = [Step("context", "Контекст", problem is None, problem or "готов",
                  "скиллы onboarding и grilling. " + POOL_HINT)]
    ctx_mtime = (root / CONTEXT).stat().st_mtime if (root / CONTEXT).exists() else 0.0

    def artifact(key: str, title: str, pattern: str, todo: str, max_age_days: int | None = None) -> None:
        path = _latest(root, pattern)
        if path is None:
            steps.append(Step(key, title, False, "нет артефакта", todo))
            return
        rel, mtime = path.relative_to(root), path.stat().st_mtime
        if mtime < ctx_mtime:
            steps.append(Step(key, title, False, f"{rel} устарел: контекст новее", todo))
        elif max_age_days and now - mtime > max_age_days * 86400:
            steps.append(Step(key, title, False, f"{rel} старше {max_age_days} дней", todo))
        else:
            steps.append(Step(key, title, True, str(rel)))

    artifact("market", "Рыночный ресёрч", "data/reports/market-*.md", "скилл market-research", FRESH_DAYS)
    artifact("profile", "Ревью профиля", "data/reviews/profile-*.md",
             "скилл linkedin-audit, затем сабагент profile-reviewer")
    if any(root.glob("data/cv.*")):
        artifact("cv", "Ревью CV (по желанию)", "data/reviews/cv-*.md",
                 "скилл resume-review, затем сабагент cv-reviewer")
    metrics = root / "data/metrics.json"
    steps.append(Step("metrics", "Метрики", metrics.exists(), "data/metrics.json" if metrics.exists() else "нет файла",
                      "раз в неделю строка в data/metrics.json, затем recommend движка"))
    profile = root / "data/apply-profile.md"
    steps.append(Step("apply", "Отклики (по желанию)", profile.exists(),
                      "data/apply-profile.md" if profile.exists() else "нет ответов для форм",
                      "скиллы job-monitor и job-apply"))
    return steps


def state_text(root: Path) -> str:
    steps = flow_state(root)
    out = [f"Состояние флоу на {date.today().isoformat()}:"]
    for n, s in enumerate(steps, 1):
        out.append(f"{n}. {s.title} — {'готово' if s.ok else 'не готово'}: {s.detail}.")
    nxt = next((s for s in steps if not s.ok and s.key in ("context", "market", "profile")), None)
    if nxt:
        out.append(f"Следующий шаг: {nxt.title}. Обязательно: {nxt.todo}")
    else:
        out.append("Шаги 1–3 готовы. Дальше: метрики раз в неделю и, по желанию, мониторинг с откликами.")
    return "\n".join(out)


# -------------------------------------------------------------- loaded skills


def known_skill(root: Path, name: str) -> str | None:
    """A skill name as the user or the model wrote it -> the project skill it names, or None."""
    parts = (name or "").strip().lstrip("/").split()
    name = parts[0].rsplit(":", 1)[-1] if parts else ""
    return name if name and (root / SKILLS_DIR / name / "SKILL.md").is_file() else None


def skill_from_path(root: Path, file_path: str) -> str | None:
    m = re.search(r"/skills/([^/]+)/SKILL\.md$", file_path or "")
    return known_skill(root, m.group(1)) if m else None


def _session_file(root: Path, session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", session_id or "unknown")[:80]
    return root / STATE_DIR / f"session-{safe}.json"


def recorded_skills(root: Path, session_id: str) -> set[str]:
    try:
        return set(json.loads(_session_file(root, session_id).read_text(encoding="utf-8")).get("skills", []))
    except (OSError, ValueError):
        return set()


def record_skill(root: Path, session_id: str, name: str | None) -> None:
    if not name:
        return
    skills = recorded_skills(root, session_id)
    if name in skills:
        return
    path = _session_file(root, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"skills": sorted(skills | {name})}), encoding="utf-8")


def transcript_skills(root: Path, transcript_path: str | None) -> set[str]:
    """Fallback for skills loaded before the hooks could see them (a resumed session, a hook added mid-session)."""
    found: set[str] = set()
    if not transcript_path or not os.path.isfile(transcript_path):
        return found
    with open(transcript_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "Skill" not in line and "SKILL.md" not in line and "<command-name>" not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("isSidechain"):
                continue
            content = (entry.get("message") or {}).get("content")
            if isinstance(content, str):
                for cmd in re.findall(r"<command-name>/?([^<\s]+)</command-name>", content):
                    found.add(known_skill(root, cmd) or "")
                continue
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                args = block.get("input") or {}
                if block.get("name") == "Skill":
                    found.add(known_skill(root, str(args.get("skill", ""))) or "")
                elif block.get("name") == "Read":
                    found.add(skill_from_path(root, str(args.get("file_path", ""))) or "")
    found.discard("")
    return found


def loaded_skills(root: Path, inp: dict) -> set[str]:
    return recorded_skills(root, inp.get("session_id", "")) | transcript_skills(root, inp.get("transcript_path"))


def prune_sessions(root: Path, now: float | None = None) -> None:
    now = now or time.time()
    for path in (root / STATE_DIR).glob("session-*.json"):
        if now - path.stat().st_mtime > SESSION_TTL_DAYS * 86400:
            path.unlink(missing_ok=True)


# ---------------------------------------------------------------------- rules

Groups = tuple[tuple[str, ...], ...]  # every group is required; any skill inside a group satisfies it


@dataclass(frozen=True)
class Rule:
    pattern: str  # fnmatch against the path relative to the repo root ("*" also crosses "/")
    skills: Groups
    needs_context: bool = True


ONBOARDING: Groups = (("onboarding",), ("grilling",))
FILE_RULES: tuple[Rule, ...] = (
    Rule(CONTEXT, ONBOARDING, needs_context=False),
    Rule(DRAFT, ONBOARDING, needs_context=False),
    Rule("data/reports/market-*.md", (("market-research",),)),
    Rule("data/vacancies/requirements.md", (("vacancy-research",),)),
    Rule("data/vacancies/companies.json", (("vacancy-research",),)),
    Rule("data/vacancies/linkedin-*.jsonl", (("vacancy-research",),)),
    Rule("data/vacancies/inbox.md", (("job-monitor", "job-apply"),)),
    Rule("data/monitor/*", (("job-monitor",),)),
    Rule("data/profile.json", (("linkedin-audit",),)),
    Rule("data/reviews/profile-*.md", (("linkedin-audit",),)),
    Rule("data/reviews/linkedin-*.md", (("linkedin-optimizer",),)),
    Rule("data/reviews/cv-*.md", (("resume-review",),)),
    Rule("data/jd/*", (("jd-match",),)),
    Rule("data/apply-profile.md", (("job-apply",),)),
    Rule("data/applications/*/job.md", (("job-apply",), ("jd-match",))),
    Rule("data/applications/*", (("job-apply",),)),
    Rule("data/job-log.md", (("job-fit", "job-apply"),)),
    Rule("data/drafts/posts/*", (("linkedin-content",),)),
    Rule("data/drafts/messages/*", (("recruiter-messages",),)),
    Rule("data/drafts/profile/*", (("linkedin-profile-writer", "linkedin-optimizer"),)),
)
# Files under data/ that may be written before the context exists and that no skill owns.
OPEN_FILES = ("data/profile.md", "data/cv.*", "data/linkedin-export.json", "data/inbox/*", "data/.flow/*",
              "data/.gitkeep")
# LinkedIn is read and changed only in the user's Chrome, under a skill that says how. A click that sends a
# message or a form looks like any other click to this hook, so those rules stay in the skills.
CHROME_SKILLS = ("job-apply", "job-monitor", "vacancy-research", "linkedin-audit", "recruiter-messages", "job-fit",
                 "jd-match", "onboarding")
TOOL_RULES: tuple[tuple[str, Groups], ...] = (
    ("mcp__claude-in-chrome__*", (CHROME_SKILLS,)),
)
# Tools this project never uses, whatever skill is loaded.
BLOCKED_TOOLS: dict[str, str] = {
    "mcp__linkedin__*": ("LinkedIn MCP в этом проекте не используется. LinkedIn читай и меняй только в Chrome "
                         "(Claude in Chrome) по скиллу из таблицы в AGENTS.md."),
}
AGENT_RULES: dict[str, Groups] = {
    "profile-reviewer": (("linkedin-audit",),),
    "cv-reviewer": (("resume-review",),),
}
# User-facing texts: a soft plain-language check after they are written.
LINT_FILES = ("README.md", "data/reports/*", "data/reviews/*", "data/drafts/*", "data/applications/*/cover.md")
FILLERS = ("важно отметить", "стоит отметить", "в современном мире", "уникальная возможность", "революционный",
           "следует подчеркнуть", "не секрет, что", "delve", "leverage", "game-changer", "passionate",
           "results-driven")
LONG_SENTENCE = 30  # words


def rule_for(rel: str) -> Rule | None:
    return next((r for r in FILE_RULES if fnmatch.fnmatch(rel, r.pattern)), None)


def unmet(groups: Groups, loaded: set[str]) -> list[str]:
    """The groups no loaded skill satisfies, each as «a или b»."""
    return [" или ".join(g) for g in groups if not loaded & set(g)]


def how_to_load(names: list[str]) -> str:
    return (f"Сначала загрузи: {', '.join(names)} (инструмент Skill или чтение {SKILLS_DIR}/<имя>/SKILL.md). "
            "Потом повтори действие.")


def relative(root: Path, file_path: str, cwd: str | None) -> str | None:
    """The path relative to the repo root (symlinks resolved), or None for a file outside the repo."""
    if not file_path:
        return None
    path = Path(file_path)
    if not path.is_absolute():
        path = Path(cwd or root) / path
    try:
        return Path(os.path.realpath(path)).relative_to(os.path.realpath(root)).as_posix()
    except ValueError:
        return None


def check_write(root: Path, rel: str, loaded: set[str], in_subagent: bool = False) -> str | None:
    """Why this file must not be written now, or None."""
    if not rel.startswith("data/") or any(fnmatch.fnmatch(rel, p) for p in OPEN_FILES):
        return None
    rule = rule_for(rel)
    if rule is None or rule.needs_context:
        problem = context_problem(root)
        if problem:
            return (f"Сначала контекст: {problem}. Запусти скиллы onboarding и grilling и закрой вопросы пула. "
                    f"{POOL_HINT} До этого файлы шагов 2–5 не пишутся.")
    if rule is None or in_subagent:  # a subagent follows its own definition; its skill loads are not tracked
        return None
    names = unmet(rule.skills, loaded)
    if names:
        owners = " и ".join(" или ".join(g) for g in rule.skills)
        need = "нужен скилл" if len(rule.skills) == 1 else "нужны скиллы"
        extra = f" {POOL_HINT}" if rule.skills is ONBOARDING else ""
        return f"Чтобы писать {rel}, {need} {owners}. {how_to_load(names)}{extra}"
    if fnmatch.fnmatch(rel, "data/applications/*/*") and not rel.endswith("/gate.json"):
        folder = rel.rsplit("/", 1)[0]
        if not (root / folder / "gate.json").exists():
            return (f"Папку {folder} создаёт проверка лимитов и повторов. Сначала выполни "
                    "`python3 tools/flow/apply.py start --company … --role … --url … --verdict GO`.")
    return None


def check_tool(tool: str, loaded: set[str]) -> str | None:
    for pattern, groups in TOOL_RULES:
        if fnmatch.fnmatch(tool, pattern):
            names = unmet(groups, loaded)
            if names:
                return f"Инструмент {tool} здесь работает только по скиллу {' и '.join(names)}. {how_to_load(names)}"
    return None


def check_agent(agent_type: str, loaded: set[str]) -> str | None:
    names = unmet(AGENT_RULES.get(agent_type, ()), loaded)
    if names:
        return f"Сабагент {agent_type} запускается только по скиллу {' и '.join(names)}. {how_to_load(names)}"
    return None


def lint(text: str) -> list[str]:
    """Plain-language hints for a user-facing text: long sentences and filler phrases. Not a verdict."""
    prose, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and not line.lstrip().startswith(("|", "#", ">")):
            prose.append(re.sub(r"\(https?://\S+\)|`[^`]*`", "", line))
    issues = []
    for sentence in re.split(r"(?<=[.!?…])\s+|\n+", "\n".join(prose)):
        words = sentence.split()
        if len(words) > LONG_SENTENCE:
            issues.append(f"длинное предложение ({len(words)} слов): «{' '.join(words[:8])}…»")
    low = text.lower()
    issues += [f"штамп: «{f}»" for f in FILLERS if f in low]
    return issues


# ---------------------------------------------------------------------- hooks


def plain_rules(root: Path) -> str:
    try:
        body = (root / PLAIN).read_text(encoding="utf-8")
    except OSError:
        return ""
    return re.sub(r"\A---\n.*?\n---\n", "", body, flags=re.DOTALL).strip()


def on_session_start(root: Path, inp: dict) -> str:
    prune_sessions(root)
    parts = ["[Воркспейс LinkedIn: состояние и правила. Это собрал хук, а не пользователь.]", state_text(root),
             "Каждый скилл ведёт свои файлы и действия (таблица в AGENTS.md). Хук не даст записать файл в data/ "
             "или вызвать защищённый инструмент, пока нужный скилл не загружен. Файлы в data/ пиши через Write и Edit."]
    rules = plain_rules(root)
    if rules:
        parts.append("Любой текст для пользователя и любую документацию пиши по правилам скилла plain-language:\n" + rules)
    return "\n\n".join(parts)


def on_prompt(root: Path, inp: dict) -> str | None:
    prompt = str(inp.get("prompt") or "")
    if prompt.startswith("/"):
        record_skill(root, inp.get("session_id", ""), known_skill(root, prompt))
    problem = context_problem(root)
    if problem is None:
        return None
    return (f"[Хук флоу] Контекст пользователя не готов: {problem}. Если просьба касается профиля, CV, вакансий "
            f"или откликов, сначала закрой контекст: ОБЯЗАТЕЛЬНО скиллы onboarding и grilling (он же /grill-me). "
            f"{POOL_HINT}")


def on_expansion(root: Path, inp: dict) -> None:
    record_skill(root, inp.get("session_id", ""), known_skill(root, str(inp.get("command_name") or "")))


def on_pre_tool(root: Path, inp: dict) -> str | None:
    """Returns the reason to deny the call, or None to let it through."""
    tool, args = str(inp.get("tool_name") or ""), inp.get("tool_input") or {}
    session, in_subagent = inp.get("session_id", ""), bool(inp.get("agent_id"))
    if tool == "Skill":
        if not in_subagent:
            record_skill(root, session, known_skill(root, str(args.get("skill", ""))))
        return None
    if tool == "Read":
        if not in_subagent:
            record_skill(root, session, skill_from_path(root, str(args.get("file_path", ""))))
        return None
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        rel = relative(root, str(args.get("file_path") or args.get("notebook_path") or ""), inp.get("cwd"))
        if rel is None or not rel.startswith("data/"):
            return None
        return check_write(root, rel, loaded_skills(root, inp), in_subagent)
    blocked = next((reason for pattern, reason in BLOCKED_TOOLS.items() if fnmatch.fnmatch(tool, pattern)), None)
    if blocked:
        return blocked
    if in_subagent:
        return None
    if tool in ("Agent", "Task"):
        agent_type = str(args.get("subagent_type") or "")
        return check_agent(agent_type, loaded_skills(root, inp)) if agent_type in AGENT_RULES else None
    if any(fnmatch.fnmatch(tool, pattern) for pattern, _ in TOOL_RULES):
        return check_tool(tool, loaded_skills(root, inp))
    return None


def on_post_tool(root: Path, inp: dict) -> str | None:
    tool, args = str(inp.get("tool_name") or ""), inp.get("tool_input") or {}
    if tool not in ("Write", "Edit", "MultiEdit"):
        return None
    rel = relative(root, str(args.get("file_path") or ""), inp.get("cwd"))
    if rel is None:
        return None
    if rel == CONTEXT:
        problem = context_problem(root)
        if problem is None:
            return ("[Хук флоу] Контекст полный: все вопросы пула закрыты. Покажи файл пользователю, получи "
                    "подтверждение и предложи шаг 2.")
        pool = load_pool(root)
        missing = missing_questions((root / CONTEXT).read_text(encoding="utf-8"), pool)
        lines = [f"- {q['label']}: «{q['text']}»" for q in missing]
        return ("[Хук флоу] Контекст неполный. Нет строки «- <название>: <ответ>» для вопросов пула:\n"
                + "\n".join(lines) + "\nЗадай их пользователю дословно (grilling) и допиши ответы. "
                "Отказ записывай словом «отказ», пропуск — «пропущено». Не заполняй догадкой.")
    if any(fnmatch.fnmatch(rel, p) for p in LINT_FILES):
        new_text = str(args.get("content") or args.get("new_string") or "")
        issues = lint(new_text)
        if issues:
            return ("[Хук plain-language] Этот текст увидит пользователь. Упрости:\n- " + "\n- ".join(issues[:6])
                    + "\nЭто подсказки, а не вердикт: цифры, оговорки и термины сохраняй.")
    return None


def run_hook(root: Path, inp: dict) -> dict | None:
    event = inp.get("hook_event_name")
    if event == "SessionStart":
        context = on_session_start(root, inp)
    elif event == "UserPromptSubmit":
        context = on_prompt(root, inp)
    elif event == "UserPromptExpansion":
        on_expansion(root, inp)
        return None
    elif event == "PreToolUse":
        reason = on_pre_tool(root, inp)
        if reason is None:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}
    elif event == "PostToolUse":
        context = on_post_tool(root, inp)
    else:
        return None
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}} if context else None


def main(argv: list[str]) -> int:
    root = find_root()
    command = argv[1] if len(argv) > 1 else "state"
    if command == "hook":
        try:
            out = run_hook(root, json.load(sys.stdin))
            if out:
                print(json.dumps(out, ensure_ascii=False))
        except Exception as exc:  # fail open: never block the session because of this script
            print(f"flow hook failed, letting the action through: {exc!r}", file=sys.stderr)
        return 0
    if command == "state":
        print(state_text(root))
        return 0
    if command == "pool":
        print(pool_text(root))
        return 0
    if command == "check-context":
        problem = context_problem(root)
        print("Контекст полный: все вопросы пула закрыты." if problem is None else f"Контекст не готов: {problem}.")
        return 0 if problem is None else 1
    print("Usage: flow.py hook | state | pool | check-context", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
