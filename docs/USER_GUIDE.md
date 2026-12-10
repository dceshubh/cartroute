# CartRoute — how it works, in and out

This guide follows one shopper through the app and, at each step, explains what happens behind the screen: which agent runs, what code checks it, what is stored, and what can go wrong.

## Run it

```bash
make setup                       # uv sync
cp .env.example .env             # add OPENAI_API_KEY; optional KROGER_CLIENT_ID/SECRET, LANGSMITH_API_KEY
make app                         # http://localhost:8501
```

Without `OPENAI_API_KEY` the app still runs: sign-in, profile forms, the exact solver on the demo catalogue, and Kroger prices (if those keys are set). Chat, card research, web prices and receipts need the key.

State lives in `.cartroute/` (git-ignored): `accounts.sqlite` (accounts, profiles, transcripts, research waiting for review), `planner.sqlite` (LangGraph checkpoints, one thread per user), `market.sqlite` (price cache, failure log for the circuit breaker), `history.sqlite` (receipts and purchases), `memory.sqlite` (LangGraph Store: preferences), `cache/` (OpenStreetMap store lists).

## 1. Sign in (Home)

Create an account (username + password, hashed with salted PBKDF2). **Home** shows a setup checklist (cards, rates checked this week, memberships/discounts, home location, first trip), four stats, the planned trip if there is one, and shortcuts.

## 2. Tell it about yourself (Assistant)

Type or speak, e.g. *"I have a Costco Anywhere Visa and a Prime Visa, I'm a Costco and Prime member, 20% off at Whole Foods through my employer, home 98004."*

Behind the screen:
1. **Extraction** (`agents/onboarding.py`): the extractor model returns a structured `ProfileExtraction`, with recent turns and pending changes as context; a second, cheaper pass looks for anything missed.
2. **Validation in code** (`propose_changes`): known chains only, discounts ≤ 50%, card networks from the name or asked, duplicate cards recognised under other spellings ("Costco Citi card" = "Costco Anywhere Visa"), card numbers refused, unknown stores turned into questions.
3. **You confirm** each proposed change; only then is the profile saved, with an audit event.
4. Saving a new card starts **card research** (below). You can also tell it about a targeted offer ("10% back at Safeway up to $5 until Dec 31") — it becomes a dated, capped, activated rule that research refreshes never delete.

## 3. Your cards and offers (My profile → Cards & offers)

Each card is a tile with **used**, **on hold** and **ignored** offers, each with its source link and a reason:
- *used*: counts when planning (e.g. "2% back at Costco");
- *on hold*: grocery-relevant but not for you now ("needs Prime", "needs activation", "Walmart doesn't take Apple Pay", "ended Dec 10");
- *ignored*: not part of a grocery trip ("5% on gas at Costco"), online-only ("3x online grocery"), new-account promotions.

**Research agents** (`agents/offers.py`): one per card, in parallel. A web-search model writes notes with citations; an extractor turns them into candidate rules and benefits; code keeps only what cites a page the search actually returned, caps rates at 15%, drops online-only and new-account rules, expired offers and unknown chains. Each card records when it was checked; older than 7 days → "refresh" banners, and the scheduler re-checks weekly (results wait for your review).

**Manage data** can merge duplicate cards, clear one section, clear chats, or start over (typed confirmation). **Purchases & preferences** shows what CartRoute remembers and your receipts; each preference can be forgotten.

## 4. Shop

### Build a list and plan
Chat: *"milk, eggs, bread and paneer"* → the list on the right updates. *"Plan it for Saturday, at most 2 stores"* → a confirmation panel lists the items; untick anything, press **Plan it**.

Behind the screen (`agents/shopping.py`, a LangGraph graph — see `docs/diagrams/planner_graph.mmd`):
1. **understand** — one structured call: intent (log items, plan, edit, show/clear list, trip done, question), items with quantities ("a dozen eggs" = 1 carton), trip changes, stated preferences.
2. **update_list** — code applies the change; preferences are written to long-term memory immediately.
3. **resolve → confirm** — the graph pauses (`interrupt`) for your confirmation; edits to an existing trip skip this.
4. **plan** — the **live market** prices the list, then the **exact solver** chooses stores, the card per stop and the visiting order.
5. The reply and the trip card show what to buy where, with which card and why ("1% back at everything else"), discounts, and each price's source.

### The live market (`agents/market.py`, `docs/diagrams/market_graph.mmd`)
1. **Discover** grocery stores within your radius on OpenStreetMap (supermarkets, grocers, greengrocers, warehouse clubs; chains and independents), grouped into brands. Up to 15 brands are scanned (`CARTROUTE_MAX_BRANDS`): first the chains you're a member of or have receipts from, then every known chain (Costco, Walmart, Safeway, …), then independents, nearest first.
2. **Fan out** one price agent per brand in parallel (LangGraph `Send`):
   - QFC / Fred Meyer: the official Kroger API at the nearest store — products must name the item, prepared dishes are skipped, a stated brand preference is required;
   - everyone else: a web-search agent given the address of the brand's store nearest you (your usual product passed as a hint). It looks for that store's price first, then another store of the chain in your city, then one within your radius, never further. Extraction records which location each price is for; code keeps a price only if its page was cited, the item is on your list and the amount is plausible.
   - Each line in the plan says where its price applies: *this store*, *price from &lt;another store&gt;*, or *location not stated* (e.g. a chain website that shows one price for all stores).
3. **Compare like with like**: produce by the pound when any store sells it loose (one tomato ≈ 0.25 lb → $/lb; a 25 lb case is a pack you buy whole); packaged goods per package.
4. **Fill gaps** with your receipt prices from the last 60 days (live prices win).
5. **Cache** per store, item and preference for 3 days. On failure: one retry, then the last known price labelled *stale*; a store failing 3 times in 6 hours is skipped for a while; a price moving > 50% is flagged.

Items nobody prices stay on the trip ("also pick up, no price data yet") at a planned stop, outside the totals. Delivery-app prices are marked and the reply warns that they may differ in store.

### Change it, finish it
*"Skip Walmart"*, *"remove eggs"*, *"add paneer"*, *"max 2 stores"* re-plan without asking again. **Mark done** (or *"done shopping"*) archives the trip with its date, stores and cost; past trips are listed. **Re-plan** re-prices with your current cards and offers.

### Receipts
**Upload a receipt** (photo, screenshot or PDF): the receipt agent extracts lines (vision for images, text layer for PDFs); code checks that they add up to the printed subtotal, removes card numbers, maps the store to a chain and each line to a plain item ("KS ORG A2 4C" → "a2 milk"). **Save** stores the purchase history, learns preferences from items bought 3+ times, and — if dated within 3 days of the planned trip — closes the trip with the actual spend. Re-uploading the same file is recognised.

### Memory and long conversations
Explicit preferences ("we only buy Amul paneer") always apply: no other brand is substituted, and if no store near you lists that brand, the item is shown as "no price data yet". Learned ones only rank results. A plain item ("milk") does not take a preference for a narrower one ("organic A2 milk"); name the narrower item to use it. When a conversation grows past 60% of a 4k-token budget, a memory writer saves lasting preferences first, then older turns become a summary; the model sees preferences + summary + the last 6 turns (E3: −71% tokens, same recall). Transcripts are never deleted.

## 5. Behind the scenes, always on

| Concern | How |
|---|---|
| Trust boundary | Web pages, search notes and receipt text stay inside their agents; only validated rows reach the planner |
| Arithmetic | Only code does it (solver and rules engine); the LLM never computes totals |
| Privacy | Card metadata only; card-number guard on profile text; PII masked in traces; raw receipts and local state git-ignored |
| Tracing | LangSmith (when `LANGSMITH_API_KEY` is set; agent `cartroute-agent`, environment `local`): one trace per turn with named spans per agent; online-eval scores attached |
| Monitoring | **Monitoring** page (sidebar): alarms, error rate, latency p50/p95, items priced, store failures, tokens, end-to-end AI cost with a breakdown (model tokens, web searches, judge, speech; by run kind; data APIs free, hosting fixed per month), online evals, recent runs with trace ids. `make monitor` prints the same and exits 1 if an alarm fires |
| Scheduler | `cartroute scheduler --once` or `--hour 6`: re-prices trips dated today/tomorrow and posts the change; re-researches stale cards for review |
| Deploy mode | `CARTROUTE_DEPLOY_MODE=aws`: the app reaches OpenAI only through the LLM gateway (pinned models, budgets, per-user limits, usage ledger) and Kroger / OpenStreetMap / geocoding only through the MCP gateway (tool allow-list, pinned definitions, signed per-call tokens, audit). The app holds no provider keys. Same features as local mode |
| Price sources | Strict order for every store: (1) its own website or weekly ad (Kroger API for QFC / Fred Meyer), (2) Instacart / DoorDash / Uber Eats, (3) your receipts, (4) the last price seen, marked stale. Nothing else is accepted. Each line shows its source; delivery-app and costco.com prices count as online prices |

## 6. Command line

| Command | Does |
|---|---|
| `make app` | Web app |
| `make test`, `make lint` | Test suite, lint |
| `make demo-shop`, `make demo-plan`, `make verify` | Offline demos and solver verification |
| `uv run cartroute import-receipts --user U` | Load structured receipts into a user's history |
| `make scheduler` | Refresh trips and stale card rates once (live) |
| `make eval-cards`, `make e1`, `make e2`, `make e3`, `make retrieval-ablation`, `make security`, `make sweep` | Experiments (most are live) |
| `make review-labels` | Human review of AI-drafted receipt-line labels |
| `uv run cartroute judge-kappa --run <judge run folder>` | κ after human labelling |
| `uv run cartroute results` | Regenerate RESULTS.md from run folders |
| `make check-runs` | Reject run folders that aren't reportable |
| `make monitor` | Metrics, online evals and alarms for the last 24 h (`HOURS=`) |
| `make stack-local` | Deploy mode without Docker: MCP tool server, MCP gateway, LLM gateway and the app (http://localhost:8502) as local processes |
| `make stack-env`, `make stack-up`, `make stack-check`, `make stack-logs`, `make stack-down` | Deploy mode with Docker: write per-service env files, start the six containers (http://localhost), check both gateways, logs, stop |
| `uv run cartroute platform-check` | In aws mode: LLM gateway reachable, every pinned MCP tool exposed |
| `make mcp-pin` | Re-pin the MCP tool definitions after a reviewed change (CI fails on unreviewed changes) |

## 7. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| "AI off" in the sidebar | No `OPENAI_API_KEY` in `.env` |
| `429 … enforced spend limit` | The OpenAI project's limit; raise it or use another key |
| Voice: "needs the Audio permission" | API key lacks `api.model.audio.request` |
| "The store search for 10 mi failed, so I used stores within 5 mi" | Public OpenStreetMap servers were down; results from a smaller cached area |
| A store shows "stale" prices | Its price agent failed; the last known price is shown with its age |
| aws mode: `budget_exceeded` / `user_budget_exceeded` | The LLM gateway's daily budget (service or per user) is spent; raise `CARTROUTE_LLM_DAILY_BUDGET_USD` / `CARTROUTE_LLM_USER_DAILY_BUDGET_USD` |
| aws mode: app won't start, "needs OPENAI_BASE_URL …" | Deploy mode fails fast on missing gateway settings; run `make stack-env` |
| QFC / Fred Meyer missing an item | Kroger had no product that names the item (or your stated brand) at the nearest store |
