# Deploying CartRoute on AWS Lightsail (runbook)

Status: **prepared, not deployed**. Everything here runs the same stack that CI builds
and checks on every push (`.github/workflows/ci.yml`, job `containers`) and that `make stack-local` runs on a
laptop without Docker.

```
            internet
               │  :443 (TLS)            Lightsail instance (Ubuntu, Docker)
   ┌───────────▼───────────┐   ┌────────────────────────────────────────────────────────────────────┐
   │ Lightsail static IP   │──▶│ edge (nginx) ─▶ app ─┬─▶ llm-gateway ─▶ OpenAI                       │
   │ (+ optional Lightsail │   │                       └─▶ mcp-gateway ─▶ mcp-tools ─▶ Kroger, OSM    │
   │  load balancer + cert)│   │ scheduler ───────────────┘   volumes: app-data, llm-data, mcp-audit │
   └───────────────────────┘   └────────────────────────────────────────────────────────────────────┘
```

## Why Lightsail (from the deployment-options review)
One small VM runs the whole compose stack, with a static IP, a firewall, snapshots, and a fixed monthly price:
**$12/month for 2 GB, $24/month for 4 GB** (Linux, public IPv4, 2 vCPUs; aws.amazon.com/lightsail/pricing,
checked at writing). This is the only cost that is not per query; per-query AI cost (tokens, web searches,
judge, speech) is on the Monitoring page and in the LLM gateway's ledger. Kroger and OpenStreetMap are free.
Streamlit needs long-lived websockets and a writable disk for SQLite; both rule out Lambda and make App Runner
awkward. ECS/Fargate is the upgrade path once there are several app replicas, at which point the SQLite stores
must move to RDS/DynamoDB first.

## Steps
1. **Instance:** Lightsail → Create instance → Linux/Ubuntu 24.04, at least **2 GB RAM** (six containers; the
   app peaks during a 15-agent price scan). Attach a **static IP**. Firewall: allow 22 (your IP only), 80, 443.
2. **Docker:** `sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git`, then
   `sudo usermod -aG docker ubuntu` and log in again.
3. **Code:** `git clone` the repo (deploy key, read-only) and check out a tagged commit that passed CI.
4. **Secrets (never in git):**
   - Store each value in **AWS Systems Manager Parameter Store** as a SecureString, e.g. `/cartroute/openai_api_key`,
     `/cartroute/kroger_client_secret`, `/cartroute/langsmith_api_key`.
   - On the instance, build a root `.env` from those parameters, then run `make stack-env` (generates the internal
     gateway keys and the per-service files in `deploy/env/`, mode 600) and delete the root `.env`.
   - Set budgets in it before generating: `CARTROUTE_LLM_DAILY_BUDGET_USD`, `CARTROUTE_LLM_USER_DAILY_BUDGET_USD`.
   - Also set an **OpenAI project spend limit** (provider-side backstop).
5. **Start:** `make stack-up`, then `make stack-check` (both gateways reachable, all pinned tools exposed).
6. **TLS:**
   - Either put a **Lightsail load balancer** in front (managed certificate, forwards to port 80),
   - or run certbot on the instance and add a 443 server block to `deploy/nginx/nginx.conf`.
7. **Tracing:** `make_env.py` sets `LANGSMITH_AGENT_ENVIRONMENT=production`, so hosted traces are separate from
   local ones under agent `cartroute-agent`.
8. **Backups:** enable automatic instance snapshots (daily). The state that matters is in the `app-data` volume
   (accounts, planner threads, history, monitoring) and `mcp-audit` / `llm-data` (audit and usage).
9. **Alarms:** run `docker compose -f deploy/compose.yaml exec -T app cartroute monitor` from cron every 15
   minutes, and send a notification (SNS email) when it exits 1. Add a Lightsail metric alarm on CPU and a
   status-check alarm.

## Release and rollback
- Deploy only commits whose CI run is green: tests, offline eval gates, pin check, and the container smoke test.
- Tag the image with the git SHA (`CARTROUTE_VERSION=<sha> make stack-up`).
- **Roll back first, then diagnose**: `CARTROUTE_VERSION=<previous sha> docker compose -f deploy/compose.yaml up -d`.
- Model versions are pinned in config, and the LLM gateway refuses any other model id, so a rollback restores
  the model choice too.

## Before opening it to graders
- [ ] Demo account and demo data only (no personal receipts or cards on the host).
- [ ] Per-user LLM budget set low (e.g. $1/day) and the service budget sized for expected traffic.
- [ ] Registration: open, or invite-only for the grading window.
- [ ] `make stack-check` green; one full trip planned through the public URL; LangSmith shows the trace.
