"""The agent's workspace: shared skills and engine from the repo, the owner's own data/.

Locally the workspace is the repo itself (the bot and Claude Code share data/). In Docker it is a
directory on the state volume laid out like the repo:
  .agents, .claude      -> symlinks to the repo's .agents (skills, subagents, settings)
  AGENTS.md, CLAUDE.md  -> symlinks to the repo's instructions
  tools                 -> symlink to the repo's tools
  harness/              -> real dir whose entries link into the repo's harness, so that
                           `cd harness && python3 -m linkedin_harness.cli audit ../data/...`
                           resolves `..` to the workspace, not to the repo
  data/, research_notes/ -> the owner's own files
"""
from __future__ import annotations

import os
import re
import shutil
from datetime import date, datetime
from pathlib import Path

LINKS = {".agents": ".agents", ".claude": ".agents", "AGENTS.md": "AGENTS.md", "CLAUDE.md": "CLAUDE.md", "tools": "tools"}
HARNESS_ENTRIES = ("linkedin_harness", "examples", "tests", "pyproject.toml")
PRIVATE_DIRS = ("data", "data/inbox", "research_notes")
KEEP_ON_WIPE = {"research_notes/vendored"}


def ensure(repo: Path, ws: Path) -> Path:
    for d in PRIVATE_DIRS:
        (ws / d).mkdir(parents=True, exist_ok=True)
    if _same(ws, repo):
        return ws
    for name, target in LINKS.items():
        _link(ws / name, repo / target)
    harness = ws / "harness"
    harness.mkdir(exist_ok=True)
    for name in HARNESS_ENTRIES:
        if (repo / "harness" / name).exists():
            _link(harness / name, repo / "harness" / name)
    return ws


def _same(a: Path, b: Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def _link(link: Path, target: Path) -> None:
    if link.is_symlink():
        if Path(os.readlink(link)) == target:
            return
        link.unlink()
    elif link.exists():
        return  # never clobber a real file the owner put there
    link.symlink_to(target)


def wipe(ws: Path) -> None:
    """Delete the owner's data (data/ and research_notes/), never the shared files."""
    for d in ("data", "research_notes"):
        root = ws / d
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if f"{d}/{child.name}" in KEEP_ON_WIPE or child.name == ".gitkeep":
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    ensure_dirs(ws)


def ensure_dirs(ws: Path) -> None:
    for d in PRIVATE_DIRS:
        (ws / d).mkdir(parents=True, exist_ok=True)


def safe_filename(name: str) -> str:
    name = Path(name).name
    name = re.sub(r"[^\w.\-]+", "_", name, flags=re.UNICODE).strip("._")
    return name[:120] or "file"


def unique_path(directory: Path, name: str) -> Path:
    path = directory / safe_filename(name)
    stem, suffix = path.stem, path.suffix
    n = 1
    while path.exists():
        path = directory / f"{stem}-{n}{suffix}"
        n += 1
    return path


# ---- access guard for file tools -------------------------------------------------

WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Glob", "Grep", "LS"}


WRITABLE = ("data", "research_notes")


def check_path(tool: str, tool_input: dict, ws: Path, repo: Path) -> str | None:
    """Return a denial reason, or None if the call stays inside what the agent may touch.

    Reads: the workspace and the repo's shared files, minus secrets and git internals.
    Writes: only data/ and research_notes/ of the workspace.
    """
    if tool not in WRITE_TOOLS and tool not in READ_TOOLS:
        return None
    raw = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    if not raw:
        return None  # Glob/Grep without a path search the cwd
    path = Path(raw)
    if not path.is_absolute():
        path = ws / path
    real = Path(os.path.realpath(path))
    ws_real = Path(os.path.realpath(ws))
    repo_real = Path(os.path.realpath(repo))
    if _is_secret(real):
        return "Эти файлы недоступны."
    if tool in WRITE_TOOLS:
        if any(_within(real, ws_real / d) for d in WRITABLE):
            return None
        return "Писать можно только в data/ и research_notes/."
    for root in (ws_real, repo_real):
        if _within(real, root):
            return None
    return "Доступ вне рабочего пространства запрещён."


def _is_secret(path: Path) -> bool:
    name = path.name
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return True
    return ".git" in path.parts or ".bot-state" in path.parts or name.endswith(".sqlite3")


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


# ---- flow progress by artifacts (AGENTS.md "Флоу") ------------------------------


def _latest(directory: Path, pattern: str) -> Path | None:
    files = sorted(directory.glob(pattern), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def progress(ws: Path) -> list[tuple[str, str]]:
    data = ws / "data"
    ctx = data / "context.md"
    ctx_mtime = ctx.stat().st_mtime if ctx.exists() else None

    def state(path: Path | None, max_age_days: int | None = None) -> str:
        if not path:
            return "—"
        mtime = path.stat().st_mtime
        stamp = datetime.fromtimestamp(mtime).date().isoformat()
        if ctx_mtime and mtime < ctx_mtime:
            return f"устарел ({stamp}, контекст новее)"
        if max_age_days and (date.today() - datetime.fromtimestamp(mtime).date()).days > max_age_days:
            return f"устарел ({stamp})"
        return f"✓ {stamp}"

    return [
        ("1. Контекст", f"✓ {datetime.fromtimestamp(ctx_mtime).date().isoformat()}" if ctx_mtime else "—"),
        ("2. Рыночный ресёрч", state(_latest(data / "reports", "market-*.md"), 30)),
        ("3. Ревью профиля", state(_latest(data / "reviews", "profile-*.md"))),
        ("3b. Ревью CV", state(_latest(data / "reviews", "cv-*.md"))),
        ("4. Метрики", state(data / "metrics.json" if (data / "metrics.json").exists() else None)),
    ]
