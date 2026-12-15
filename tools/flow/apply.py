#!/usr/bin/env python3
"""Gate and journal for job applications (skill job-apply). Standard library only.

  apply.py start --company C --role R --url U --verdict GO|CAVEATS [--channel easy-apply|site]
  apply.py finish <folder> --status sent|waiting|unsure|skipped [--note TEXT]
  apply.py status

`start` decides in code, not from the model's memory, whether one more application may go out now:
the context is complete, the form answers are confirmed, the mode allows it, the daily limits are not
reached, this is not a repeat, and the pause since the last one has passed. It then creates the application
folder with gate.json; the write hook lets the skill fill that folder only after this.
`finish` records the outcome in gate.json (limits and repeats are counted from these files) and adds a
human-readable row to data/job-log.md.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flow  # noqa: E402

APPLICATIONS = "data/applications"
PROFILE = "data/apply-profile.md"
JOB_LOG = "data/job-log.md"
DAILY_LIMIT = 10  # used when apply-profile.md gives no number
REPEAT_DAYS = 60
MIN_GAP_SECONDS = 60
COUNTED = ("started", "waiting", "sent", "unsure")  # everything but "skipped" uses up the daily limit
STATUS_RU = {"sent": "отправлено", "waiting": "ждёт пользователя", "unsure": "не уверен", "skipped": "пропущено",
             "started": "начато"}
CHANNEL_RU = {"easy-apply": "Easy Apply", "site": "сайт компании"}
SENIORITY = {"senior", "sr", "junior", "jr", "middle", "mid", "lead", "principal", "staff", "head", "i", "ii", "iii"}
LEGAL = {"inc", "llc", "ltd", "gmbh", "ag", "bv", "sa", "plc", "corp", "co", "limited"}


class Refused(Exception):
    """An application must not start now; the message says why, in Russian, for the user."""


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+[+#]*", text.lower())


def slug(text: str, limit: int = 40) -> str:
    return "-".join(_words(text))[:limit].strip("-") or "x"


def company_key(name: str) -> str:
    return "".join(w for w in _words(name) if w not in LEGAL)


def role_key(role: str) -> str:
    return " ".join(sorted(set(_words(role)) - SENIORITY))


def gates(root: Path) -> list[dict]:
    out = []
    for path in sorted((root / APPLICATIONS).glob("*/gate.json")):
        try:
            gate = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        gate["folder"] = path.parent.relative_to(root).as_posix()
        out.append(gate)
    return out


def limits(root: Path) -> tuple[int, int]:
    """(applications a day, of them LinkedIn Easy Apply) from apply-profile.md."""
    text = (root / PROFILE).read_text(encoding="utf-8")
    total = re.search(r"Откликов в день, всего:\s*(\d+)", text)
    easy = re.search(r"Easy Apply в LinkedIn:\s*(\d+)", text)
    day = int(total.group(1)) if total else DAILY_LIMIT
    return day, min(int(easy.group(1)), day) if easy else day


def mode(root: Path, verdict: str) -> str:
    """"auto" or "ask". Raises Refused when the user does not want applications."""
    answer = (flow.find_answer((root / flow.CONTEXT).read_text(encoding="utf-8"), "Режим откликов") or "").lower()
    if "не нужны" in answer:
        raise Refused("в контексте стоит «Отклики не нужны». Поменять режим — через скилл onboarding")
    return "auto" if "авто" in answer and verdict == "GO" else "ask"


def excluded(root: Path, company: str, role: str) -> None:
    """Raises Refused for what the user excluded in context.md: a stop-listed company or a grade in the job title."""
    text = (root / flow.CONTEXT).read_text(encoding="utf-8")
    target = company_key(company)
    for name in re.split(r"[,;]", flow.find_answer(text, "Стоп-лист компаний") or ""):
        key = company_key(name)
        if key and flow.is_answered(name) and key in target:
            raise Refused(f"«{company}» в стоп-листе компаний из контекста ({name.strip()})")
    grades = flow.find_answer(text, "Не откликаться на грейды") or ""
    if flow.is_answered(grades):
        hit = [w for w in _words(role) if w in set(_words(grades))]
        if hit:
            raise Refused(f"в тайтле «{role}» грейд «{hit[0]}», а он в строке «Не откликаться на грейды» контекста")


def start(root: Path, company: str, role: str, url: str, verdict: str, channel: str = "site",
          now: datetime | None = None) -> dict:
    now = now or datetime.now()
    today = now.date().isoformat()
    problem = flow.context_problem(root)
    if problem:
        raise Refused(f"контекст не готов: {problem}")
    profile = root / PROFILE
    if not profile.exists():
        raise Refused(f"нет {PROFILE}. Собери ответы для форм по шаблону скилла job-apply и покажи пользователю")
    if not re.search(r"подтверждено пользователем,\s*\d{4}-\d{2}-\d{2}", profile.read_text(encoding="utf-8")):
        raise Refused(f"{PROFILE} не подтверждён: в заголовке нет даты подтверждения пользователем")
    if verdict not in ("GO", "CAVEATS"):
        raise Refused("нужен вердикт job-fit: GO или CAVEATS (после «да» пользователя). На SKIP не откликаемся")
    how = mode(root, verdict)
    excluded(root, company, role)

    folder = f"{APPLICATIONS}/{today}-{slug(company)}-{slug(role)}"
    existing = gates(root)
    for gate in existing:
        if gate["folder"] == folder and gate.get("status") in ("started", "waiting"):
            return gate  # the same application, resumed
    since = (now - timedelta(days=REPEAT_DAYS)).date().isoformat()
    for gate in existing:
        same_company = company_key(gate.get("company", "")) == company_key(company)
        same_role = gate.get("url") == url or role_key(gate.get("role", "")) == role_key(role)
        if same_company and same_role and gate.get("status") in COUNTED and gate.get("date", "") >= since:
            raise Refused(f"повтор: в {gate.get('company')} на «{gate.get('role')}» уже откликались "
                          f"{gate.get('date')} ({STATUS_RU.get(gate.get('status'), gate.get('status'))}, {gate['folder']})")
    day_limit, easy_limit = limits(root)
    todays = [g for g in existing if g.get("date") == today and g.get("status") in COUNTED]
    if len(todays) >= day_limit:
        raise Refused(f"дневной лимит исчерпан: {len(todays)} из {day_limit}. Продолжим завтра")
    easy_today = sum(1 for g in todays if g.get("channel") == "easy-apply")
    if channel == "easy-apply" and easy_today >= easy_limit:
        raise Refused(f"дневной лимит Easy Apply исчерпан: {easy_today} из {easy_limit}")
    sent = [g["finished_at"] for g in todays if g.get("status") == "sent" and g.get("finished_at")]
    if sent:
        gap = (now - datetime.fromisoformat(max(sent))).total_seconds()
        if gap < MIN_GAP_SECONDS:
            raise Refused(f"пауза между откликами: подожди ещё {int(MIN_GAP_SECONDS - gap) + 1} с")

    gate = {"company": company, "role": role, "url": url, "channel": channel, "verdict": verdict, "mode": how,
            "date": today, "started_at": now.isoformat(timespec="seconds"), "status": "started"}
    path = root / folder
    path.mkdir(parents=True, exist_ok=True)
    (path / "gate.json").write_text(json.dumps(gate, ensure_ascii=False, indent=1), encoding="utf-8")
    gate["folder"] = folder
    gate["today"] = f"{len(todays) + 1} из {day_limit}"
    return gate


def finish(root: Path, folder: str, status: str, note: str = "", now: datetime | None = None) -> dict:
    now = now or datetime.now()
    path = root / folder / "gate.json"
    if not path.exists():
        raise Refused(f"в {folder} нет gate.json: отклик не начинали через `apply.py start`")
    gate = json.loads(path.read_text(encoding="utf-8"))
    gate.update(status=status, finished_at=now.isoformat(timespec="seconds"), note=note)
    path.write_text(json.dumps(gate, ensure_ascii=False, indent=1), encoding="utf-8")
    row = " · ".join([f"- {now.date().isoformat()}", "отклик", gate["company"], gate["role"], gate["url"],
                      CHANNEL_RU.get(gate.get("channel"), gate.get("channel") or ""), STATUS_RU[status], folder]
                     + ([note] if note else []))
    log = root / JOB_LOG
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else ["# Журнал вакансий и откликов", ""]
    at = next((i for i, line in enumerate(lines) if line.strip() and not line.startswith("#")), len(lines))
    lines.insert(at, row)  # newest first, right under the heading
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    gate["folder"] = folder
    return gate


def status_text(root: Path, now: datetime | None = None) -> str:
    today = (now or datetime.now()).date().isoformat()
    all_gates = gates(root)
    todays = [g for g in all_gates if g.get("date") == today and g.get("status") in COUNTED]
    day_limit = limits(root)[0] if (root / PROFILE).exists() else DAILY_LIMIT
    out = [f"Отклики сегодня: {len(todays)} из {day_limit}."]
    waiting = [g for g in all_gates if g.get("status") in ("waiting", "unsure", "started")]
    if waiting:
        out.append("Ждут вас или не закончены:")
        out += [f"- {g.get('company')} · {g.get('role')} · {STATUS_RU.get(g.get('status'))} · {g['folder']}"
                + (f" · {g['note']}" if g.get("note") else "") for g in waiting]
    return "\n".join(out)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Gate and journal for job applications.")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("start")
    s.add_argument("--company", required=True)
    s.add_argument("--role", required=True)
    s.add_argument("--url", required=True)
    s.add_argument("--verdict", required=True)
    s.add_argument("--channel", choices=sorted(CHANNEL_RU), default="site")
    f = sub.add_parser("finish")
    f.add_argument("folder")
    f.add_argument("--status", required=True, choices=["sent", "waiting", "unsure", "skipped"])
    f.add_argument("--note", default="")
    sub.add_parser("status")
    args = parser.parse_args(argv[1:])
    root = flow.find_root()
    try:
        if args.command == "start":
            gate = start(root, args.company, args.role, args.url, args.verdict.upper(), args.channel)
            how = ("авто — отправляй сам" if gate["mode"] == "auto"
                   else "спрашивать — отправляй только после «да» пользователя")
            print(f"Можно откликаться.\nПапка: {gate['folder']}\nРежим: {how}.")
            if gate.get("today"):
                print(f"Сегодня это отклик {gate['today']}.")
            if not any(root.glob("data/cv.*")):
                print("Внимание: нет data/cv.*. Откликайся только туда, где CV не обязательно.")
        elif args.command == "finish":
            gate = finish(root, args.folder.rstrip("/"), args.status, args.note)
            print(f"Записано: {gate['company']} · {gate['role']} · {STATUS_RU[args.status]}. Строка добавлена в {JOB_LOG}.")
        else:
            print(status_text(root))
    except Refused as exc:
        print(f"{'Отклик не начат' if args.command == 'start' else 'Не записано'}: {exc}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
