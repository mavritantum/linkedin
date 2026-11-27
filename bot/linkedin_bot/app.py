"""Telegram bot entry point: a personal bot for one owner — long polling, commands, files, ticks."""
from __future__ import annotations

import asyncio
import html
import io
import logging
import os
import shutil
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from . import config, schedule, workspace
from .agent import Agent
from .store import Store
from .tg import Telegram, TelegramError

log = logging.getLogger("linkedin_bot")

MAX_UPLOAD = 20 * 1024 * 1024  # Bot API getFile limit
COMMANDS = [
    ("start", "Начать / продолжить"),
    ("status", "Где я во флоу"),
    ("new", "Новая сессия агента (данные сохраняются)"),
    ("cancel", "Прервать текущее действие"),
    ("monitor", "Мониторинг вакансий: /monitor on | off"),
    ("export", "Скачать все мои данные"),
    ("forget", "Удалить все мои данные"),
    ("help", "Как пользоваться"),
]

HELP = """\
<b>Как это работает</b>
Я веду вас по шагам к релевантным входящим от рекрутеров: контекст → ресёрч рынка → ревью профиля → итерации и метрики → (опционально) мониторинг вакансий.

Пишите обычным текстом. Присылайте файлы прямо в чат:
• профиль LinkedIn — просто ссылку на него (<i>linkedin.com/in/…</i>), я открою сам;
• CV — PDF/DOCX;
• скриншоты и описания вакансий.

Я ничего не публикую и никому не пишу от вашего имени. Любое действие наружу — только после вашей кнопки «Разрешить».

/status — прогресс, /new — новая сессия, /cancel — прервать, /export — забрать данные, /forget — удалить всё."""

START_PROMPT = (
    "[Пользователь открыл бота командой /start.] Поздоровайся одной строкой и продолжи флоу из AGENTS.md: "
    "определи шаг по артефактам и предложи следующий; нет data/context.md — начни онбординг."
)
TICK_PROMPT = """\
[Тик мониторинга] Выполни один тик по скиллу job-monitor в режиме Telegram-бота: \
новые вакансии и вакансии-посты по контексту → дедуп по data/monitor/seen.json → жёсткий фильтр job-fit → \
data/vacancies/inbox.md → дайджест через mcp__bot__notify с кнопками (data вида apply_all:<tick-id>, skip_all:<tick-id>). \
Ответы на прошлые дайджесты уже пришли тебе обычными сообщениями. Если нового нет — ничего не отправляй и ответь ровно «—»."""


class Bot:
    def __init__(self, cfg: config.Config) -> None:
        self.cfg = cfg
        self.store = Store(cfg.db_path)
        self.tg = Telegram(cfg.bot_token)
        self.agent = Agent(cfg, self.store, self.tg)
        self.tasks: set[asyncio.Task] = set()
        if cfg.owner_id:
            self.store.owner_id = cfg.owner_id

    @property
    def owner(self) -> int | None:
        return self.store.owner_id

    # ----------------------------------------------------------- lifecycle

    async def run(self) -> None:
        me = await self.tg.call("getMe")
        await self.tg.set_commands(COMMANDS)
        if self.owner:
            log.info("running as @%s for owner %s", me.get("username"), self.owner)
        else:
            log.warning("running as @%s with no owner yet: the first /start claims the bot", me.get("username"))
        self._spawn(self.ticker())
        offset = int(self.store.get("tg_offset", "0") or 0) or None
        while True:
            try:
                updates = await self.tg.get_updates(offset)
            except (TelegramError, httpx.HTTPError) as exc:
                log.warning("getUpdates: %s", exc)
                await asyncio.sleep(5)
                continue
            for upd in updates:
                offset = upd["update_id"] + 1
                self.store.put("tg_offset", str(offset))
                self._spawn(self.handle(upd))

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("task failed", exc_info=task.exception())

    # ------------------------------------------------------------ routing

    async def handle(self, upd: dict[str, Any]) -> None:
        if cq := upd.get("callback_query"):
            if cq["from"]["id"] == self.owner:
                await self.on_callback(cq)
            else:
                await self.tg.answer_callback(cq["id"])
            return
        msg = upd.get("message")
        if not msg or msg.get("chat", {}).get("type") != "private":
            return
        uid = msg["from"]["id"]
        if self.owner is None and (msg.get("text") or "").startswith("/start"):
            self.store.owner_id = uid
            log.warning("bot claimed by %s", uid)
        if uid != self.owner:
            await self.tg.send(uid, "Это личный бот. Разверните свой по инструкции в README проекта.")
            return
        await self.on_message(uid, msg)

    async def on_message(self, uid: int, msg: dict[str, Any]) -> None:
        text = (msg.get("text") or "").strip()
        if text.startswith("/"):
            cmd, _, arg = text[1:].partition(" ")
            handler = getattr(self, f"cmd_{cmd.split('@')[0].lower()}", None)
            if handler:
                await handler(uid, arg.strip())
                return
        if msg.get("document") or msg.get("photo"):
            prompt = await self.save_upload(uid, msg)
            if prompt:
                self._spawn(self.agent.run_turn(uid, prompt))
            return
        if not text:
            await self.tg.send(uid, "Пока понимаю текст, документы и фото.")
            return
        if self.agent.take_free_text(uid, text):
            return  # answered a pending question
        if self.agent.conv.busy:
            await self.tg.send(uid, "Принял, отвечу после текущего шага. /cancel — прервать его.")
        self._spawn(self.agent.run_turn(uid, text))

    async def on_callback(self, cq: dict[str, Any]) -> None:
        uid = cq["from"]["id"]
        data = cq.get("data") or ""
        if data.startswith(("p:", "q:")):
            toast = await self.agent.on_button(uid, data)
            await self.tg.answer_callback(cq["id"], toast or "Этот вопрос уже неактуален")
        elif data.startswith("a:"):
            await self.tg.answer_callback(cq["id"], "Принято")
            self._spawn(self.agent.run_turn(uid, f"[Кнопка] {data[2:]}"))
        elif data == "forget:yes":
            await self.tg.answer_callback(cq["id"])
            await self.forget(uid)
        elif data == "forget:no":
            await self.tg.answer_callback(cq["id"], "Отменено")
            await self.tg.edit(uid, cq["message"]["message_id"], "Удаление отменено.")
        else:
            await self.tg.answer_callback(cq["id"])

    # ----------------------------------------------------------- commands

    async def cmd_start(self, uid: int, _: str) -> None:
        await self.tg.send(uid, HELP)
        self._spawn(self.agent.run_turn(uid, START_PROMPT))

    async def cmd_help(self, uid: int, _: str) -> None:
        await self.tg.send(uid, HELP)

    async def cmd_status(self, uid: int, _: str) -> None:
        lines = [f"{step}: {state}" for step, state in workspace.progress(self.agent.ws)]
        lines.append("5. " + schedule.describe(self.store.monitor))
        label = "Условная стоимость (по подписке)" if self.cfg.subscription else "Расход API"
        lines.append(f"\n{label}: сегодня ${self.store.spent_today():.2f}, всего ${self.store.spent_total():.2f}")
        await self.tg.send(uid, "<b>Прогресс</b>\n" + html.escape("\n".join(lines)))

    async def cmd_new(self, uid: int, _: str) -> None:
        await self.agent.interrupt(uid)
        self.store.session_id = None
        await self.tg.send(uid, "Начинаю новую сессию. Файлы и прогресс сохранены — агент продолжит по ним.")

    async def cmd_cancel(self, uid: int, _: str) -> None:
        stopped = await self.agent.interrupt(uid)
        await self.tg.send(uid, "Остановил." if stopped else "Сейчас ничего не выполняется.")

    async def cmd_monitor(self, uid: int, arg: str) -> None:
        monitor = dict(self.store.monitor)
        if arg.lower() in {"off", "stop", "стоп"}:
            monitor["enabled"] = False
            monitor["next_tick"] = None
            self.store.monitor = monitor
        elif arg.lower() in {"on", "start"}:
            self._spawn(self.agent.run_turn(uid, "Пользователь хочет запустить мониторинг вакансий (шаг 5). "
                                                 "Проверь предпосылки по скиллу job-monitor и включи monitor_schedule."))
            return
        await self.tg.send(uid, html.escape(schedule.describe(monitor)) + "\n/monitor on · /monitor off")

    async def cmd_export(self, uid: int, _: str) -> None:
        ws = self.agent.ws
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for sub in ("data", "research_notes"):
                for path in (ws / sub).rglob("*"):
                    if path.is_file() and not path.is_symlink():
                        zf.write(path, path.relative_to(ws))
        out = self.cfg.state_dir / f"export-{datetime.now(timezone.utc):%Y-%m-%d}.zip"
        out.write_bytes(buf.getvalue())
        try:
            await self.tg.send_document(uid, out, "Все ваши данные")
        finally:
            out.unlink(missing_ok=True)

    async def cmd_forget(self, uid: int, _: str) -> None:
        await self.tg.send(
            uid,
            "Удалить <b>все</b> ваши данные (<code>data/</code> и <code>research_notes/</code>: контекст, отчёты, "
            "ревью, файлы) и историю агента? Это необратимо. Сначала можно сделать /export.",
            [[("🗑 Да, удалить всё", "forget:yes"), ("Отмена", "forget:no")]],
        )

    async def forget(self, uid: int) -> None:
        await self.agent.interrupt(uid)
        async with self.agent.conv.lock:
            workspace.wipe(self.agent.ws)
            self.store.session_id = None
            self.store.monitor = {}
        await self.tg.send(uid, "Готово: данные удалены. /start — начать заново.")

    # ------------------------------------------------------------- files

    async def save_upload(self, uid: int, msg: dict[str, Any]) -> str | None:
        ws = self.agent.ws
        if doc := msg.get("document"):
            file_id, name, size = doc["file_id"], doc.get("file_name") or "file", doc.get("file_size", 0)
        else:
            photo = msg["photo"][-1]
            file_id, size = photo["file_id"], photo.get("file_size", 0)
            name = f"photo-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.jpg"
        if size > MAX_UPLOAD:
            await self.tg.send(uid, "Файл больше 20 МБ — Telegram не даёт ботам такие скачивать. Пришлите поменьше.")
            return None
        workspace.ensure_dirs(ws)
        dest = workspace.unique_path(ws / "data" / "inbox", name)
        await self.tg.download(file_id, dest)
        rel = dest.relative_to(ws)
        caption = (msg.get("caption") or "").strip()
        note = f"\nПодпись: {caption}" if caption else ""
        return (
            f"[Пользователь прислал файл `{rel}`.]{note}\n"
            "Определи, что это (профиль LinkedIn в PDF, ZIP-экспорт LinkedIn, CV, вакансия, скриншот), "
            "и используй по флоу: разложи в нужное место data/ и скажи, что сделал и какой следующий шаг."
        )

    # ------------------------------------------------------------- ticks

    async def ticker(self) -> None:
        while True:
            await asyncio.sleep(60)
            m = self.store.monitor
            if not self.owner or not m.get("enabled") or not m.get("next_tick"):
                continue
            now = datetime.now(timezone.utc)
            if datetime.fromisoformat(m["next_tick"]) > now or self.agent.conv.busy:
                continue
            m = {**m, "last_tick": now.isoformat()}
            m["next_tick"] = schedule.next_tick(m, now=now, last=now).isoformat()
            self.store.monitor = m
            self._spawn(self.agent.run_turn(self.owner, TICK_PROMPT, quiet=True))


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("BOT_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = config.load()
    log.info("auth: %s", cfg.auth)
    if cfg.auth == "subscription-login" and sys.platform != "darwin" \
            and not (Path.home() / ".claude" / ".credentials.json").exists():
        raise SystemExit(
            "Нет авторизации Claude. Выполните `claude setup-token` на машине с браузером и положите токен "
            "в .env как CLAUDE_CODE_OAUTH_TOKEN=… (или задайте ANTHROPIC_API_KEY)."
        )
    if not shutil.which("bwrap") and cfg.sandbox_required and os.uname().sysname == "Linux":
        raise SystemExit("bubblewrap не найден: песочница Bash недоступна (или BOT_SANDBOX_REQUIRED=0 для локальной отладки)")
    bot = Bot(cfg)
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        pass
