# Container env files (generated, git-ignored)

`uv run python deploy/make_env.py` (or `make stack-env`) writes one file per service from the root `.env`:

| File | Holds | Never holds |
|---|---|---|
| `app.env`, `scheduler.env` | deploy mode, gateway URLs, their own LLM-gateway key and MCP token, LangSmith | OpenAI or Kroger keys |
| `llm-gateway.env` | the real `OPENAI_API_KEY`, caller keys, budgets | Kroger keys, MCP secrets |
| `mcp-gateway.env` | caller tokens, signing key, upstream allow-list, audit path | any provider key |
| `mcp-tools.env` | signing key, Kroger keys | OpenAI key, caller tokens |

On AWS, put these values in AWS Systems Manager Parameter Store (SecureString) and write the files at boot
(see `deploy/aws/README.md`) rather than copying them by hand.
