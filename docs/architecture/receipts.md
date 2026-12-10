# Receipt agent

[← Architecture index](README.md)

The receipt agent reads a photo, screenshot or PDF of a grocery receipt and returns validated, redacted line items. PDFs are read as text; images go to the vision model. Code then checks that the line totals reconcile with the printed subtotal (±$0.05), that prices are plausible and the store is a known chain, and removes card and member numbers. Saved receipts become purchase history, which feeds receipt prices to the market, preference inference, and the trip lifecycle: a receipt saved within 3 days of a planned trip closes it and records the actual spend.

```mermaid
flowchart LR
    F[/photo · screenshot · PDF/] --> FC[file_to_content]
    FC -->|PDF| TXT[text]
    FC -->|image| IMG[image]
    TXT & IMG --> X["extract_receipt<br/>gpt-6.2-sol structured output"]
    X --> V{"validate<br/>reconcile ±$0.05<br/>plausible prices · known chain"}
    V -->|ok| RD["_clean: redact card<br/>and member numbers"]
    V -->|mismatch| W[warning shown; user decides]
    RD --> SAVE[("history.sqlite")]
    SAVE --> INF[infer_preferences]
    SAVE --> MK[receipt prices → market]
    SAVE --> TRIP{"planned trip<br/>within 3 days?"}
    TRIP -->|yes| DONE["finish_trip(actual_spend)"]
```

Mapping raw lines ("KS ORG A2 4C") to canonical items was studied as a retrieval ablation: exact/alias, BM25, embeddings, hybrid (RRF) and LLM pick-or-abstain. The LLM arm reached 86.3% top-1 (CI 79.5–92.3) against 81.2% for hybrid, with 92.9% correct abstention.

![Purchases and preferences (receipt details blurred)](../images/preferences.png)

## Components

| Name | File | Responsibility |
|---|---|---|
| `extract_receipt`, `file_to_content` | `src/cartroute/agents/receipts.py` | File → model input → `ReceiptOut` |
| `validate`, `ParsedReceipt` | `src/cartroute/agents/receipts.py` | `RECONCILE_TOLERANCE = 0.05`, `MAX_LINE_PRICE = 1000` |
| `_clean`, `_redact_grouped` | `src/cartroute/agents/receipts.py` | Removes 14–19 digit runs and grouped card numbers |
| `receipt_id` | `src/cartroute/agents/receipts.py` | Content hash, so the same receipt is never saved twice |
| Retrievers (`ExactAliasRetriever`, `BM25Retriever`, `EmbeddingRetriever`, `HybridRetriever`, `HistoryPriorRetriever`) | `src/cartroute/agents/retrieval.py` | Arms of the retrieval ablation |
| `PurchaseHistory` | `src/cartroute/memory/history.py` | Storage |
| Upload UI | `src/cartroute/ui/views/profile.py` | Upload, review, save |

## Decisions

- ADR-017: receipts, purchase history and preferences.
- ADR-021: receipt-line resolution, hybrid retrieval with LLM pick-or-abstain.
- ADR-014: receipts close trips.

## Failure modes

| Failure | Handling |
|---|---|
| Lines don't add up to the subtotal | Flagged; the user reviews before saving |
| Implausible line price | Rejected in `validate` |
| Unknown store | Rejected or labelled; no prices fed to the market |
| Card or member number on the receipt | Redacted from extracted lines before saving |
| The same receipt uploaded twice | Content-hash id; saved once |
| The photo itself contains card digits | **Known gap:** the image is sent to the vision model as-is; only extracted lines are redacted. A local OCR and redaction step first would close it ([security.md](security.md)) |
| Raw receipt files | `data/receipts/raw/` is git-ignored |

## How to verify

| Command | What it shows |
|---|---|
| `uv run pytest tests/test_receipts_memory.py tests/test_retrieval.py` | Reconciliation, redaction, dedup, trip closing, retrieval arms |
| `make retrieval-ablation` | LIVE: the retrieval ablation |
| `make review-labels` | Human review of AI-drafted line labels |
