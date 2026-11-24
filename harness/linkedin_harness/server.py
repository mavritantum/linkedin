"""Local stdio MCP; no cookies, network calls or publishing tools."""
from mcp.server.fastmcp import FastMCP
from .core import audit, draft, lint, metrics_summary, recommend

mcp = FastMCP('linkedin-harness')

@mcp.tool()
def audit_profile(profile: dict) -> dict:
    """Check a user-supplied profile against a transparent heuristic rubric."""
    return audit(profile)

@mcp.tool()
def lint_text(text: str, max_words: int = 180) -> dict:
    """Flag wordiness in Russian or English; not an AI detector."""
    return lint(text, max_words)

@mcp.tool()
def prepare_draft(profile: dict, fact_ids: list[str], kind: str = 'post', language: str = 'ru', context: str = '') -> dict:
    """Create an extractive seed and grounded brief for the calling LLM to edit; never publishes."""
    return draft(profile, fact_ids, kind, language, context)

@mcp.tool()
def suggest_activity(profile: dict, metrics: list[dict] | None = None, state: dict | None = None, today: str | None = None) -> dict:
    """Recommend up to three actions, prioritizing profile gaps and relevant inbound."""
    return recommend(profile, metrics, state, today)

@mcp.tool()
def summarize_metrics(rows: list[dict]) -> dict:
    """Summarize manually collected weekly inbound. Missing weeks are not zero."""
    return metrics_summary(rows)


def main():
    mcp.run(transport='stdio')


if __name__ == '__main__':
    main()
