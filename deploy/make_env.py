"""Write deploy/env/<service>.env for the container stack from your root .env, generating the internal keys.

    uv run python deploy/make_env.py            # create missing env files (never overwrites)
    uv run python deploy/make_env.py --rotate   # regenerate every internal key (restart the stack after)
    uv run python deploy/make_env.py --ci       # dummy provider keys, for the CI smoke test

Each secret is written only into the services that need it (OPENAI_API_KEY → llm-gateway only; Kroger keys →
mcp-tools only). Internal keys are random per install. Nothing is printed except file names.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

from dotenv import dotenv_values

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def build(src: dict[str, str | None], ci: bool) -> dict[str, dict[str, str]]:
    def get(name: str, default: str = "") -> str:
        return (src.get(name) or os.environ.get(name) or default).strip()

    def key(prefix: str) -> str:
        return f"{prefix}-{secrets.token_urlsafe(32)}"

    llm_app, llm_sched = key("crl"), key("crl")
    mcp_app, mcp_sched, signing = key("crm"), key("crm"), secrets.token_urlsafe(48)
    openai = "sk-ci-dummy" if ci else get("OPENAI_API_KEY")
    if not openai:
        sys.exit("OPENAI_API_KEY is not set in .env: the LLM gateway needs it")
    tracing = {
        "LANGSMITH_API_KEY": "" if ci else get("LANGSMITH_API_KEY"),
        "LANGSMITH_ENDPOINT": get("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com"),
        "LANGSMITH_AGENT_ID": get("LANGSMITH_AGENT_ID", "cartroute-agent"),
        "LANGSMITH_AGENT_ENVIRONMENT": "production",
    }
    common = {
        "CARTROUTE_DEPLOY_MODE": "aws",
        "CARTROUTE_LLM_PROVIDER": "openai",
        "OPENAI_BASE_URL": "http://llm-gateway:8820/v1",
        "CARTROUTE_MCP_GATEWAY_URL": "http://mcp-gateway:8810/mcp",
        "CARTROUTE_STATE_DIR": "/data",
        **tracing,
    }
    return {
        "app": {**common, "OPENAI_API_KEY": llm_app, "CARTROUTE_MCP_TOKEN": mcp_app},
        "scheduler": {**common, "OPENAI_API_KEY": llm_sched, "CARTROUTE_MCP_TOKEN": mcp_sched},
        "llm-gateway": {
            "OPENAI_API_KEY": openai,
            "CARTROUTE_LLM_KEY_APP": llm_app,
            "CARTROUTE_LLM_KEY_SCHEDULER": llm_sched,
            "CARTROUTE_LLM_DAILY_BUDGET_USD": get("CARTROUTE_LLM_DAILY_BUDGET_USD", "10"),
            "CARTROUTE_LLM_USER_DAILY_BUDGET_USD": get("CARTROUTE_LLM_USER_DAILY_BUDGET_USD", "2"),
            "CARTROUTE_LLM_RATE_PER_MIN": get("CARTROUTE_LLM_RATE_PER_MIN", "30"),
            "CARTROUTE_STATE_DIR": "/data",
        },
        "mcp-gateway": {
            "CARTROUTE_MCP_TOKEN_APP": mcp_app,
            "CARTROUTE_MCP_TOKEN_SCHEDULER": mcp_sched,
            "CARTROUTE_MCP_SIGNING_KEY": signing,
            "CARTROUTE_MCP_UPSTREAMS": "cartroute-tools=http://mcp-tools:8811/mcp",
            "CARTROUTE_MCP_RATE_PER_MIN": get("CARTROUTE_MCP_RATE_PER_MIN", "60"),
            "CARTROUTE_MCP_AUDIT": "/data/mcp_audit.jsonl",
        },
        "mcp-tools": {
            "CARTROUTE_MCP_SIGNING_KEY": signing,
            "KROGER_CLIENT_ID": "" if ci else get("KROGER_CLIENT_ID"),
            "KROGER_CLIENT_SECRET": "" if ci else get("KROGER_CLIENT_SECRET"),
            "CARTROUTE_STATE_DIR": "/data",
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rotate", action="store_true")
    ap.add_argument("--ci", action="store_true")
    ap.add_argument("--source", default=str(ROOT / ".env"))
    ap.add_argument("--out", default=str(HERE / "env"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    existing = [p.name for p in out.glob("*.env")]
    if existing and args.ci and Path(args.out).resolve() == (HERE / "env").resolve() and not os.environ.get("CI"):
        print(f"{out} has real env files; --ci would overwrite them with dummy keys. Use --out DIR, or run in CI")
        return 1
    if existing and not (args.rotate or args.ci):
        print(
            f"{out} already has {', '.join(sorted(existing))}; use --rotate to regenerate the internal keys"
        )
        return 0
    files = build(dotenv_values(args.source) if Path(args.source).exists() else {}, args.ci)
    for service, values in files.items():
        path = out / f"{service}.env"
        path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        path.chmod(0o600)
        print(f"wrote {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
