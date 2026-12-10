# Demo video plan (recorded: 4 min 47 s)

A walkthrough in six parts: the problem, the product with two users, the architecture, how the evaluations and their data were built, monitoring and guardrails, and the trip lifecycle. Recorded 2026-12-09 from the app running locally. Results are not the focus; the narration names what was built and why. Everything shown is the app running locally with live prices. No card numbers exist anywhere.

**Length:** the capstone spec asks for a concise 3-minute walkthrough. This cut is 4:47, to cover every rubric area.

## The two users

| User | Account | What it shows |
|---|---|---|
| New shopper | Rohan (`rohan_new`), created on camera | Onboarding from one message (home, membership, employee discount, cards), cited card research, a first trip with edits |
| Returning shopper | `test_shopper` (a test account with real receipts) | 13 real receipts → learned habits and an explicit preference; "my usual"; closing a trip with a receipt |

The returning shopper's home location, store numbers, receipt barcodes and receipt totals are blurred; item names and prices stay.

## Rubric coverage

| Rubric criterion | Part |
|---|---|
| Problem specificity | 1 |
| Data processing (ingestion) | 2 (live prices, receipts), 4 (how the data was collected) |
| Retrieval design | 3 (domain-restricted search, memory), 4 (receipt-line retrieval) |
| Orchestration (agents, tools, context) | 2, 3 |
| Evaluations (LLM-as-a-judge, metrics) | 4 |
| Decision reasoning, failure analysis | 3, 4 |
| Trip lifecycle (re-plan, close, refresh) | 6 |
| Monitoring, guardrails, scalability | 3, 5 |

## Word-by-word script (as recorded)

741 spoken words; the finished video runs 4:47. Six parts: the problem (1–3), the product with two users (4–11), the architecture (12–16), evaluations and their data (17–19), monitoring and guardrails (20–22), and the trip lifecycle (23–27).

| # | Time | Screen | Narration |
|---|---|---|---|
| 1 | 0:00–0:03 | Sign-in page | This is CartRoute, a chat-first grocery planner. |
| 2 | 0:03–0:27 | HLD Overview: the Problem panel | In the US there is no fixed retail price. The same gallon of milk costs different amounts at Costco, Walmart, Safeway and Whole Foods, and the cheapest store changes week to week. On top come weekly offers, memberships, and perks like an employee discount. Card rewards depend on the store, and Costco takes only Visa. And every extra stop costs time and miles. |
| 3 | 0:27–0:39 | HLD Overview: objective and baseline ladder | Today's tools each cover one slice: flyers, single-store delivery, or cashback after you pay. CartRoute tells you which store to buy each item at, which card to pay with, and the order to drive. |
| 4 | 0:39–0:43 | New user (Rohan): empty Home | Here's a new user, starting from an empty account. |
| 5 | 0:43–0:57 | Assistant: one onboarding message → proposed changes | I describe myself in one message: home, Costco membership, ten percent off at Whole Foods through my employer, and two cards. An agent extracts the facts, code validates them, and nothing is saved until I confirm. |
| 6 | 0:57–1:03 | "Review what I found": card rates, each with a source | Research agents then read each card issuer's pages, and every reward rate cites its source. |
| 7 | 1:03–1:13 | Shop: list typed, paused for confirmation | Now I shop. I add groceries, typed or spoken, and ask for Saturday, at most two stores. The planner pauses so I can check the list before any search costs money. |
| 8 | 1:13–1:17 | 15 brands checked (123 stores), prices per item | Then it prices every grocery store nearby, in parallel. |
| 9 | 1:17–1:26 | The itinerary: product, price, offer, source, card | The itinerary lists each stop: the product, its price, any offer, where the price came from, and the card to tap, with rewards off the total. |
| 10 | 1:26–1:39 | Test Shopper: What I remember + 13 receipts (store and totals blurred) | Now a returning user: me. Thirteen of my real receipts built a purchase history. CartRoute learned that I buy organic A2 milk, and stored "only Amul paneer" as a firm rule. |
| 11 | 1:39–1:49 | Plan: organic A2 milk priced; paneer "no price data yet" | So when I ask for my usual, it finds organic A2 milk. No nearby store lists Amul online, so it won't swap in another brand; it tells me to pick it up instead of guessing. |
| 12 | 1:49–2:03 | HLD Architecture diagram | Under the hood, the planner is a LangGraph graph. One model call reads each message: intent, items and trip limits. The graph pauses for confirmation, then fans out one price agent per store brand. |
| 13 | 2:03–2:17 | Solver card + "Plan a trip" flow | Each price agent follows a source order fixed in code: the Kroger API, the store's own website through domain-restricted search, delivery apps, my receipts, then the last price seen, marked stale. |
| 14 | 2:17–2:26 | Solver card + "Plan a trip" flow | The language model never does the arithmetic. A deterministic solver picks stores, cards and route, and it is verified against brute force. |
| 15 | 2:26–2:33 | HLD Memory tab | Memory has two layers: the conversation, compacted as it grows, and long-term preferences in a LangGraph store. |
| 16 | 2:33–2:59 | "Deploy mode: gateways" flow | In deploy mode the app holds no keys. Model calls go through our own L-L-M gateway, with pinned models, rate limits and per-user budgets. Tools like store discovery and the Kroger API run over M-C-P, behind a gateway with an allow-list, pinned tool definitions and single-use signed tokens. It scales with stores, not users: prices are cached per store and shared. |
| 17 | 2:59–3:20 | How the eval data was built (golden set, receipt label, judge set) | Every evaluation runs on dated data with a source. I uploaded thirteen real receipts. They were redacted, and their hundred and nineteen lines were labelled by an A-I agent, spot-checked by me, then fully re-checked by a second agent. The golden chat requests, the card-rate gold set and the judge's agreement set were built the same way. |
| 18 | 3:20–3:39 | HLD Evaluation: comparisons | Each component had to beat a simpler one, under a rule written before the run: simple shoppers versus the solver, an L-L-M alone versus the solver, one agent versus one per store, full history versus compaction, and a retrieval ablation for receipt lines. |
| 19 | 3:39–3:48 | HLD Evaluation: component checks | Then component checks: the golden set with binary checks and repeats, the solver against brute force, and an L-L-M judge for price faithfulness. |
| 20 | 3:48–3:58 | Monitoring: runs, latency, cost end to end, where the money goes | In production, every run records its status, latency, tokens and end-to-end cost, web searches included, and is traced in LangSmith with personal data masked. |
| 21 | 3:58–4:09 | Monitoring: online evals, recent runs | Code checks run on every run, a sampled judge checks fresh prices, and six alarms watch errors, latency, coverage, store failures and spend. |
| 22 | 4:09–4:22 | Rubric fit: guardrails and PII row | Guardrails: web pages and receipts stay inside sub-agents, and only validated rows reach the planner. Business rules live in code, card numbers are refused, and a prompt-injection suite runs against the real models in C-I. |
| 23 | 4:22–4:28 | After "Skip Fred Meyer": re-planned at QFC | A trip is a cycle. I edit in plain words, like skip Fred Meyer, and it re-plans. |
| 24 | 4:28–4:32 | "Scheduled re-price" flow | On the morning I shop, a scheduler re-prices the trip. |
| 25 | 4:32–4:39 | Mark done / Upload a receipt | When I'm back, I mark it done or upload the receipt. That closes the trip, records what I spent, and adds to my history. |
| 26 | 4:39–4:44 | Cards & offers: Refresh rates | Card offers refresh weekly or on request, and a new trip can start any time. |
| 27 | 4:44–4:47 | Sign-in page | CartRoute: plan the trip, not just the list. |

## How it is made

| Part | Method |
|---|---|
| Screens | Lossless 2× browser captures (Chrome DevTools Protocol) of the running app and the HLD page, encoded H.264 at 2560×1440, 16 Mbps, 30 fps |
| Voice | ElevenLabs, voice Brian (American male, free plan), speed 1.04; acronyms spelled as spoken ("L-L-M", "M-C-P", "A-I") |
| Captions | One short line per scene in a bar under the screen |
| Live waits | One real planning session runs before recording, so the cache is warm and the Monitoring page shows real runs; any cut in a live wait is said on screen |

**Part 2 was checked live while recording.** "My usual milk" does not take the learned "organic A2 milk" preference (by design, a broad item never takes a narrower preference), so the recorded request names "organic A2 milk"; the narration says only what the app showed.

## Status

Recorded. Screens are 2× captures (2560 px wide) of the live local app and the HLD page; voice is ElevenLabs Brian. Found while recording: an explicit preference ("only Amul paneer") was bypassed by receipt prices; fixed before the final capture (commit 82ff3f3).
