# Roadmap

What CartRoute could do next. Everything listed in `docs/STATUS.md` §1 is built; the items here are not.

| # | Enhancement | Why | Approach |
|---|---|---|---|
| 1 | **Store-specific prices beyond Kroger** | Only Kroger API rows and receipts are always for the exact store; store-website prices are chain-wide | Partner price feeds where a chain offers one; more weight on receipts. A store-browser agent is built and opt-in; the large chains withhold prices from automated browsers (ADR-033) |
| 2 | **Per-store prices for every store of a chain** | Each brand is priced at its store nearest home, and that price is applied to its other stores in range (ADR-024) | Price the 2–3 nearest stores per brand where prices differ by neighbourhood |
| 3 | **Delivery-app markup correction** | Many independents have delivery-app prices only, which can run above shelf prices | Measure the gap on items that also appear on receipts, then discount those rows |
| 4 | **Cap-aware optimisation** | Store choice uses an offer's full rate; the cap is applied only to the reported reward (ADR-013) | Model per-card spend caps exactly in the solver |
| 5 | **Encoder pre-screen for the price judge** | The LLM judge samples 1 in 10 prices; an encoder could screen all of them cheaply (ADR-032) | Jev or the Decisions API scores every row; the LLM judges only uncertain ones; choose by agreement with human labels |
| 6 | **Alert delivery** | Alarms are shown on the Monitoring page and returned as a non-zero exit code | Email, Slack or CloudWatch alarms once hosted |
| 7 | **Release pipeline** | CI builds and checks the container stack; deploying is manual (`deploy/aws/README.md`) | Push images to a registry; deploy job with a post-deploy smoke test |
| 8 | **Scale-out state** | SQLite on one volume suits one host (HLD §7) | LangGraph Postgres checkpointer and stores; several app replicas behind the edge |
| 9 | **One sandboxed container per session** | Agents run inside the app container, isolated by the gateways | Per-session containers (e.g. ECS tasks) if many users share a host |
| 10 | **Background card research** | Research for 3–4 cards takes 1–2.5 minutes in the page | Run it as a background job and notify when done |
| 11 | **Themes** | Light only | CSS variables per theme and a per-user picker |
| 12 | **Local receipt redaction** | Receipt photos reach the vision model before card digits are redacted | Local OCR and redaction before the model call |
