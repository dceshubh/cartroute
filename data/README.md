# Real data

This folder holds **real, dated data** used for evaluation. Every row carries its source and capture
time. Synthetic data lives only in `examples/demo_world/` and `tests/`.

| Path | Format | Committed? | What goes in it |
|---|---|---|---|
| `stores.yaml` | `stores: [Store]` | yes | Stores you shop at (from `cartroute discover` / `kroger-locations`), with `source` |
| `products.jsonl` | one `Product` per line | yes | Your catalog (~40–50 products) with `aliases` and optional `external_ids.kroger` |
| `prices/*.jsonl` | one `PriceObservation` per line | yes | Dated price captures, one file per capture, e.g. `prices/2026-W48_kroger.jsonl` |
| `lists/*.yaml` | `ShoppingList` | yes | Real shopping lists; `source` says where each came from |
| `receipts/raw/` (anything under `receipts/` except `extracted/`) | images / PDFs | **no** (git-ignored, PII) | Original receipts |
| `receipts/extracted/*.json` | `ExtractedReceipt` | yes (redacted) | Line items per receipt; `labelled_by` set on hand-labelled gold receipts |
| `labels/` | JSONL | yes | Human labels (labeller id + timestamp on every row) |

Receipt-line → canonical-item gold labels live in `evals/datasets/real/receipt_line_labels.jsonl` (vocabulary:
`canonical_items.yaml`). They are **AI-drafted**, spot-checked by the maintainer and fully re-checked by a second coding agent
(`labelled_by` records this; `needs_human_review` stays `true` because no human reviewed every line). A full human review uses
`make review-labels` (CSV export) and `make review-labels IMPORT=1 REVIEWER=<name>`.
| `private/profile.yaml`, `private/cards.yaml` | YAML | **no** | Home location, memberships, card metadata — templates in `config/examples/` |

Run against real data:

```bash
uv run cartroute lists --world data --private data/private
uv run cartroute plan  --world data --private data/private --list <list_id>
make e0 REAL=1            # writes a reportable run folder to runs/
```

Schemas are the Pydantic models in `src/cartroute/domain/models.py` and `src/cartroute/data/`.
Loading fails loudly, naming the file and row, on: unknown stores, products, chains or cards; duplicate ids; or missing provenance fields. Timestamps without a timezone are treated as UTC.
