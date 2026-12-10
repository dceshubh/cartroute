# E1: LLM-only vs LLM + exact solver

Snapshot `bellevue_2026-12-01T2020Z` (REAL prices, live web, cited). Lists: **SYNTHETIC** (invented); prices, stores, distances and card rates are real. Every row below is synthetic-list = yes.

Cost gap = (LLM plan cost − solver plan cost) / solver plan cost, by one shared cost function, over plans with no rule violation. 95% CIs: bootstrap (gap), Wilson (violation rate).

| Arm | Synthetic? | n plans | mean cost gap [95% CI] (per problem) | problems with a valid plan | violation rate [95% CI] | median s | violation kinds |
|---|---|---|---|---|---|---|---|
| llm-only:gpt-6-luna | lists: yes, prices: no | 18 | 0.00% [0.00, 0.00] | 6 | 16.7% [5.8, 39.2] | 10.32 | unavailable_item×6 |
| llm-only:gpt-6.2-sol | lists: yes, prices: no | 18 | 0.00% [0.00, 0.00] | 6 | 0.0% [0.0, 17.6] | 6.78 | none |
| exact solver | lists: yes, prices: no | — | 0 (reference) | all | 0% | <0.1 | none |

## Pre-registered rule (PLAN §4)
Adopt LLM + solver if the LLM-only arm's mean cost gap is above 1%, or its rule-violation rate is above 0, with the 95% CI excluding zero.

- llm-only:gpt-6-luna: meets the rule (violation rate > 0 with CI > 0)
- llm-only:gpt-6.2-sol: does NOT meet the rule

**Decision: rule not met for every LLM-only arm; see above.**
