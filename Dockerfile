# Telegram frontend for the LinkedIn workspace (bot/ + shared skills, subagents and harness).
FROM python:3.12-slim

# bubblewrap + socat: Claude Code's Bash sandbox on Linux; ripgrep for Grep/Glob.
RUN apt-get update \
 && apt-get install -y --no-install-recommends bubblewrap socat ripgrep ca-certificates git \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 bot
WORKDIR /app

COPY bot/pyproject.toml bot/pyproject.toml
COPY bot/linkedin_bot bot/linkedin_bot
COPY harness harness
RUN pip install --no-cache-dir ./bot ./harness

# Shared, read-only content the agent works with.
COPY AGENTS.md CLAUDE.md ./
COPY .agents .agents
COPY tools tools
RUN ln -s .agents .claude && chown -R root:root /app && chmod -R a+rX /app

# The owner's workspace (data/), bot state and Claude Code sessions live on the volume.
ENV BOT_STATE_DIR=/state/bot \
    BOT_WORKSPACE=/state/workspace \
    HOME=/state/home \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN mkdir -p /state/home /state/bot /state/workspace && chown -R bot:bot /state
VOLUME /state
USER bot

CMD ["python", "-m", "linkedin_bot"]
