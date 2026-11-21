# CartRoute

**A chat-first grocery planner that knows your usual products and your cards, and tells you which store to buy each item from and which card to pay with, across up to 3 stores.**

> **Status: Planning.** No code yet. The plan is under owner review. Read these first:
> - [`docs/PLAN.md`](docs/PLAN.md): phases, schedule, decision rules
> - [`docs/HLD.md`](docs/HLD.md): architecture
> - [`docs/hld.html`](docs/hld.html): interactive HLD (open it in a browser)
> - [`docs/DECISIONS.md`](docs/DECISIONS.md): ADRs
> - [`AGENTS.md`](AGENTS.md): conventions for contributors and AI agents

## The problem
Grocery prices in the US aren't fixed. The same gallon of milk costs different amounts at Walmart, Costco, Safeway and Whole Foods in the same week, and the cheapest store changes from week to week. Promotions, memberships (Costco, Prime) and card rewards by store category (2–5%) change the price again. No existing tool combines all three of these:
- *your* habitual products
- *your* cards and memberships
- a route across several stores

## How it works (target)
1. **Log** items in chat as you think of them ("milk, bread"). "Milk" resolves to your usual milk.
2. **Ask** for a plan: "shopping Saturday, at most 3 stores, within 15 miles." You confirm the item list. Scouts fetch prices in parallel. An exact solver picks the stores, the order to visit them in, and which card to use at each.
3. **Upload receipts** after shopping. CartRoute learns what you bought, where, and at what price.

The LLM handles intent, ambiguity, messy pages and receipts, and the conversation. **Code does all the arithmetic.**

## Built vs stretch
_This section is filled in as phases complete._

## Results
_Each number links to a run in `runs/`._

## Failure analysis
_Compiled from [`docs/FAILURE_LOG.md`](docs/FAILURE_LOG.md)._

---
This is an individual capstone for the AI System Design cohort, Nov 2026. All code is written fresh in this repository. Project ideas #17 (agent memory) and #20 (trajectory eval) from the cohort list were inspiration only.
