# Demo video plan (recorded: 6 min 30 s)

A walkthrough in seven parts: the problem, onboarding a new user, shopping and how the multi-agent search works, memory, gateways and evaluation, monitoring and guardrails, and the trip lifecycle. Everything shown is the app running locally with live prices; slides explain what the screens can't show. No card numbers exist anywhere.

**Length:** 6 min 30 s, 1008 words. The capstone spec asks for a concise walkthrough; this cut gives more time to the problem, the search design and memory.

**Watch:** https://www.youtube.com/watch?v=FNYP8Mzg_h0

## The narrative

1. **Problem.** No fixed retail price in the US; shelf prices, store offers (weekly ads, member prices, coupons) and card offers (store-dependent rewards, rotating categories, Visa-only Costco) all change, and every stop costs gas and time.
2. **The idea.** An agentic system that knows what you want, where you live, how far you'll drive and how many stops you'll make, and returns an itinerary: stores in order, items at each, the card to pay with, at the lowest total trip cost (prices − offers − rewards + travel + a per-stop penalty).
3. **The search.** OpenStreetMap discovery (123 stores in the demo) → brands ranked (your chains, known chains, supermarkets and warehouse clubs, small grocers; nearest first) → top 15 → one price agent per brand in parallel, orchestrated by the planner, each with a fixed fallback chain (official API → store site → delivery apps → receipts → stale price) → code validation → exact solver.
4. **Memory.** Short-term: the LangGraph checkpointer thread with compaction and a memory writer. Long-term: preferences in a LangGraph store (stated rules filter, learned habits rank), purchase history, profile. SQLite locally; a managed database in production.

## The two users

| User | Account | What it shows |
|---|---|---|
| New shopper | Rohan, created on camera | Onboarding from one message (home, membership, employer discount, cards), cited card research, a first trip and the parallel search |
| Returning shopper | `test_shopper` (a test account with real receipts) | 13 real receipts → purchase history; stated preferences ("milk → organic A2", "only Amul paneer"); a plain "milk" request priced as organic A2; closing a trip |

The returning shopper's home location, store numbers, receipt barcodes and receipt totals are blurred; item names and prices stay.

## Rubric coverage

| Rubric criterion | Part |
|---|---|
| Problem specificity | 1 |
| Data processing (ingestion) | 3 (live prices), 4 (receipts), 5 (how the eval data was collected) |
| Retrieval design | 3 (discovery, domain-restricted search, fallbacks), 4 (memory) |
| Orchestration (agents, tools, context) | 3, 4, 5 |
| Evaluations (LLM-as-a-judge, metrics) | 5 |
| Decision reasoning, failure analysis | 3, 5 |
| Monitoring, guardrails, scalability | 5, 6 |
| Trip lifecycle (re-plan, close, refresh) | 7 |

## Word-by-word script (as recorded)

| # | Time | Screen | Narration |
|---|---|---|---|
| | | **1 · Problem** | |
| 1 | 0:00–0:03 | Sign-in page | This is CartRoute, a chat-first grocery planner. |
| 2 | 0:03–0:16 | HLD page: the problem | Here's the problem. In the US there is no fixed retail price. The same gallon of milk costs different amounts at Costco, Walmart, Safeway and Whole Foods, and the cheapest store changes week to week. |
| 3 | 0:16–0:38 | Slide: what keeps changing | And it isn't just shelf prices. Every store runs its own weekly ads, member prices and coupons. Card offers keep changing too: rewards depend on the store, issuers rotate categories and limited-time offers, and Costco takes only Visa. And every extra stop costs gas and time. Nobody can track all of that by hand, every week. |
| 4 | 0:38–1:07 | Slide: the idea and the objective | So CartRoute is an agentic system that plans the whole trip. It knows what you want to buy, where you live, how far you'll drive and how many stores you'll visit. It returns an itinerary: go to this store first, buy these items, pay with this card, then the next stop. It minimises the total cost of the trip: prices, minus offers and card rewards, plus gas for the miles, plus a penalty for every extra stop, so the plan stays convenient. |
| | | **2 · New user** | |
| 5 | 1:07–1:23 | Onboarding: facts proposed for confirmation | Here's a new user. I describe myself in one message: home, Costco membership, ten percent off at Whole Foods through my employer, and two cards. An agent extracts the facts, code validates them, and nothing is saved until I confirm. |
| 6 | 1:23–1:29 | Card research with cited sources | Research agents then read each card issuer's pages, and every reward rate cites its source. |
| | | **3 · Shopping and the search** | |
| 7 | 1:29–1:45 | Shop: list waiting for confirmation | Now I shop. From here on I only say what I need: the items and quantities, the day, and how many stores I'm willing to visit, typed or spoken. Here: Saturday, at most two stores. The planner pauses so I can check the list before any search costs money. |
| 8 | 1:45–2:05 | Slide: store discovery and ranking | Then the search starts. OpenStreetMap finds every grocery store within my radius: a hundred and twenty-three here. They're grouped into brands and ranked: chains I already use first, then major chains, then supermarkets and warehouse clubs, then small grocers, nearest first. The top fifteen brands get priced. |
| 9 | 2:05–2:37 | Slide: multi-agent price search | This is multi-agent orchestration. The main planner agent launches fifteen price agents in parallel, one per brand. Each works down a fixed fallback chain: the store's official API where one exists, like Kroger's for QFC and Fred Meyer; then a web search restricted to the store's own website and weekly ad; then delivery apps like Instacart, DoorDash and Uber Eats; then my past receipts; and last, the most recent price seen, marked stale. Code checks every price before the solver uses it. |
| 10 | 2:37–2:42 | Shop: 15 brands, 123 stores checked | Here it checked fifteen brands across a hundred and twenty-three stores, and priced all five items. |
| 11 | 2:42–2:52 | Shop: the itinerary | The itinerary lists each stop: the product, its price, any offer, where the price came from, and the card to tap, with rewards off the total. |
| 12 | 2:52–3:01 | HLD page: plan-a-trip flow | The language model never does the arithmetic. A deterministic solver picks stores, cards and route, and it is verified against brute force. |
| | | **4 · Memory** | |
| 13 | 3:01–3:21 | Profile: what I remember, receipts (blurred) | Now a returning user: me. CartRoute remembers my cards, memberships, past carts and preferences. Thirteen of my real receipts built a purchase history, and it learned I buy organic A2 milk. In chat I've also told it that milk means organic A2, and only Amul paneer. Those stated preferences are firm rules. |
| 14 | 3:21–3:26 | Shop: "Add milk and paneer…" | So now I just say: milk and paneer, Saturday, at most two stores. |
| 15 | 3:26–3:36 | Shop: milk priced as organic A2; paneer to pick up | Plain milk becomes organic A2 milk. No nearby store lists Amul paneer online, so it won't swap in another brand; it tells me to pick it up there instead of guessing. |
| 16 | 3:36–4:17 | Slide: memory layers and backends | Here's how memory works. Short-term memory is the conversation thread: my list, the trip and the last plan, kept by a LangGraph checkpointer, one thread per user. Past sixty percent of its token budget, older turns are summarised, and a memory writer saves lasting facts first. Long-term memory has three parts: preferences in a LangGraph store, where stated rules filter every price and learned habits only rank; purchase history, one row per receipt line; and my profile, with cards stored as metadata only. Locally it's all SQLite; in production it moves to a managed database. |
| | | **5 · Gateways and evaluation** | |
| 17 | 4:17–4:42 | HLD page: deploy mode, gateways | In deploy mode the app holds no keys. Model calls go through our own L-L-M gateway, with pinned models, rate limits and per-user budgets. Tools like store discovery and the Kroger API run over M-C-P, behind a gateway with an allow-list, pinned tool definitions and single-use signed tokens. It scales with stores, not users: prices are cached per store and shared. |
| 18 | 4:42–5:03 | Slide: how the eval data was built | Every evaluation runs on dated data with a source. I uploaded thirteen real receipts. They were redacted, and their hundred and nineteen lines were labelled by an A-I agent, spot-checked by me, then fully re-checked by a second agent. The golden chat requests, the card-rate gold set and the judge's agreement set were built the same way. |
| 19 | 5:03–5:22 | HLD page: comparisons | Each component had to beat a simpler one, under a rule written before the run: simple shoppers versus the solver, an L-L-M alone versus the solver, one agent versus one per store, full history versus compaction, and a retrieval ablation for receipt lines. |
| 20 | 5:22–5:32 | HLD page: component checks | Then component checks: the golden set with binary checks and repeats, the solver against brute force, and an L-L-M judge for price faithfulness. |
| | | **6 · Monitoring and guardrails** | |
| 21 | 5:32–5:42 | Monitoring page | In production, every run records its status, latency, tokens and end-to-end cost, web searches included, and is traced in LangSmith with personal data masked. |
| 22 | 5:42–5:52 | Monitoring: online evals and alarms | Code checks run on every run, a sampled judge checks fresh prices, and six alarms watch errors, latency, coverage, store failures and spend. |
| 23 | 5:52–6:06 | HLD page: guardrails | Guardrails: web pages and receipts stay inside sub-agents, and only validated rows reach the planner. Business rules live in code, card numbers are refused, and a prompt-injection suite runs against the real models in C-I. |
| | | **7 · Trip lifecycle** | |
| 24 | 6:06–6:11 | Shop: "skip Fred Meyer" re-plan | A trip is a cycle. I edit in plain words, like skip Fred Meyer, and it re-plans. |
| 25 | 6:11–6:15 | HLD page: scheduled re-price | On the morning I shop, a scheduler re-prices the trip. |
| 26 | 6:15–6:22 | Shop: close the trip with a receipt | When I'm back, I mark it done or upload the receipt. That closes the trip, records what I spent, and adds to my history. |
| 27 | 6:22–6:28 | Profile: refresh card rates | Card offers refresh weekly or on request, and a new trip can start any time. |
| 28 | 6:28–6:30 | Sign-in page | CartRoute: plan the trip, not just the list. |

## How it is made

| Part | Method |
|---|---|
| Screens | Lossless 2× browser captures (Chrome DevTools Protocol) of the running app, the HLD page and HTML slides; encoded H.264 at 2560×1440, 16 Mbps, 30 fps |
| Voice | ElevenLabs, voice Brian, speed 1.04; acronyms spelled as spoken ("L-L-M", "M-C-P", "A-I") |
| Captions | One short line per scene in a bar under the screen |
| Live waits | Planning sessions run before recording, so the cache is warm and the Monitoring page shows real runs |

**What "milk" resolves to.** A habit learned from receipts ("organic A2 milk → Kirkland Organic A2") applies only to requests at least that specific; a plain "milk" request takes a preference only when one was stated for milk. On the demo account "milk → organic A2" was stated in chat, so plain "milk" is priced as organic A2; the narration says so.

## Status

Recorded 2026-12-09 from the app running locally. Found while recording the first cut: an explicit preference ("only Amul paneer") was bypassed by receipt prices; fixed before the final capture (see FAILURE_LOG, 2026-12-09).
