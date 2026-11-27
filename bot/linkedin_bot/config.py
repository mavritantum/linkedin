"""Settings from the environment. The Telegram token is removed from os.environ after loading
so the agent's subprocesses never see it."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Config:
    bot_token: str
    owner_id: int | None  # None: the first person to /start the bot becomes its owner
    repo_root: Path
    state_dir: Path
    workspace: Path
    model: str
    effort: str
    linkedin_mcp_url: str | None
    sandbox_required: bool
    auth: str = "subscription-login"

    @property
    def subscription(self) -> bool:
        return self.auth != "api-key"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "bot.sqlite3"


def load() -> Config:
    _load_dotenv(REPO_ROOT / ".env")
    token = os.environ.pop("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN не задан (окружение или .env)")
    auth = _auth_mode()
    # TELEGRAM_CHAT_ID is what tools/telegram.sh setup writes; in a private chat it equals the user id.
    owner = os.environ.pop("BOT_OWNER_ID", "") or os.environ.pop("TELEGRAM_CHAT_ID", "")
    if owner and not owner.lstrip("-").isdigit():
        raise SystemExit("BOT_OWNER_ID должен быть числовым Telegram ID")
    state_dir = Path(os.environ.get("BOT_STATE_DIR", REPO_ROOT / ".bot-state")).resolve()
    # Locally the workspace is the repo itself, so the bot and Claude Code share data/.
    workspace = Path(os.environ.get("BOT_WORKSPACE", REPO_ROOT)).resolve()
    return Config(
        bot_token=token,
        owner_id=int(owner) if owner else None,
        repo_root=REPO_ROOT,
        state_dir=state_dir,
        workspace=workspace,
        model=os.environ.get("BOT_MODEL", "claude-opus-5-5"),
        effort=os.environ.get("BOT_EFFORT", "high"),
        linkedin_mcp_url=os.environ.get("LINKEDIN_MCP_URL") or None,
        sandbox_required=os.environ.get("BOT_SANDBOX_REQUIRED", "1") != "0",
        auth=auth,
    )


def _auth_mode() -> str:
    """How the bundled Claude Code CLI will authenticate (its own precedence: API key > OAuth token > login).

    - "subscription-token": CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token` (Pro/Max/Ultra; for servers)
    - "subscription-login": nothing set; the CLI uses the machine's existing `claude` login (local runs)
    - "api-key": ANTHROPIC_API_KEY (pay-as-you-go Console billing)
    """
    for empty in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        if empty in os.environ and not os.environ[empty].strip():
            del os.environ[empty]  # an empty value from .env.example must not shadow a real login
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "api-key"
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return "subscription-token"
    return "subscription-login"
