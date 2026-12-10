# Retrieval ablation: receipt line → canonical item

**Labels are AI-drafted by a coding agent.** A later maintainer spot-check and second-agent full pass corrected 2 of 119 labels; this run used the labels before those corrections and has not been re-run.

119 lines from 13 real redacted receipts; 117 with a vocabulary target (scored), 2 labelled unknown (abstention only). Vocabulary: 139 items. Repeated purchases count once per line. 95% bootstrap CIs over lines (2000 resamples).

| Arm | What | top-1 % | recall@5 % | MRR | mean latency ms | p95 ms |
|---|---|---|---|---|---|---|
| exact | exact / alias phrase match | 63.2 [53.8, 71.8] | 63.2 [53.8, 71.8] | 0.632 [0.538, 0.718] | 1.4 [0.7, 2.6] | 1.9 |
| bm25 | BM25, words + char 3-grams | 78.6 [70.9, 85.5] | 82.9 [75.2, 89.7] | 0.807 [0.734, 0.875] | 0.5 [0.4, 0.6] | 1.0 |
| embed | embeddings (cosine) | 79.5 [71.8, 86.3] | 85.5 [78.6, 91.5] | 0.828 [0.761, 0.890] | 1040.2 [1001.9, 1083.7] | 1531.8 |
| hybrid | RRF(bm25, embed) | 81.2 [73.5, 88.0] | 84.6 [77.8, 90.6] | 0.831 [0.760, 0.894] | 1053.2 [1014.2, 1104.3] | 1348.1 |
| history | hybrid + history prior | 82.1 [75.2, 88.9] | 85.5 [78.6, 91.5] | 0.839 [0.772, 0.901] | 1038.6 [981.8, 1127.9] | 1254.5 |
| llm **(chosen)** | hybrid → LLM pick-or-abstain | 86.3 [79.5, 92.3] | 87.2 [80.3, 92.3] | 0.875 [0.809, 0.926] | 3063.1 [2898.4, 3242.4] | 5339.7 |
| history_llm | history → LLM pick-or-abstain | 86.3 [79.5, 92.3] | 88.0 [81.2, 93.2] | 0.877 [0.814, 0.933] | 3094.1 [2827.4, 3473.3] | 4821.3 |

**Decision (pre-registered, docs/PLAN.md §4): simplest arm within 2 points of the best top-1 (86.3%) → `llm`.** Arm order, simplest first: exact → bm25 → embed → hybrid → history → llm → history_llm.

## Abstention (LLM arms)

Abstaining is correct when the gold is unknown or no acceptable item is among the top-10 candidates.

| Arm | abstained | should abstain | precision | recall | accuracy if answered | wrong picks |
|---|---|---|---|---|---|---|
| llm | 14/119 | 17 | 92.9% | 76.5% | 98.1% | 4 |
| history_llm | 15/119 | 16 | 86.7% | 81.2% | 99.0% | 3 |

## Cost

| Arm | embedding tokens | LLM input tokens | LLM output tokens |
|---|---|---|---|
| exact | 0 | 0 | 0 |
| bm25 | 0 | 0 | 0 |
| embed | 575 | 0 | 0 |
| hybrid | 575 | 0 | 0 |
| history | 575 | 0 | 0 |
| llm | 575 | 42441 | 4743 |
| history_llm | 575 | 42449 | 5055 |

Token counts are from the API responses (vocabulary embeddings excluded when served from the disk cache). Embedding tokens on composite arms repeat the embed arm's call. Dollar cost is not computed here.

Models: embeddings `text-embedding-3-small`, reranker `gpt-6-luna`. History prior: mappings from receipts dated strictly earlier (AI-drafted gold standing in for the shopper's confirmed mappings).
