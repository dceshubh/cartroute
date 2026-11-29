# Failure Log

A running record of approaches that were tried, how they failed, and what changed as a result. It feeds the README's **Failure Analysis** section, which the capstone spec requires.

Each entry follows this format: `YYYY-MM-DD · Area · What we tried → What happened (with evidence) → What we changed`.

## 2026-11-29 · Solver · Skipping items without considering an empty trip
- **Tried:** the first solver enumerated only non-empty store sets. With a skip penalty set, it skipped an item only when the penalty was cheaper than that item's price.
- **Happened:** the randomized agreement test against the independent brute-force verifier failed on seed 19. The solver returned $9.77, while the true optimum was $6.00: skip the only item and make zero stops, saving the stop and travel cost.
  - Evidence: `tests/test_solver.py::test_solver_matches_brute_force[19]`.
- **Changed:** when skipping is allowed, the empty store set is now a candidate. All 300 randomized cases agree. Semantics are recorded in ADR-008.
- **Lesson:** example-based tests would not have caught this. The independent verifier did.

## 2026-11-29 · Tooling · MILP solver unavailable on Apple Silicon
- **Tried:** the latest PuLP (4.3.1) for the MILP cross-check.
- **Happened:**
  - PuLP 4.x changed its API: `LpVariable(..., cat=...)` raises `TypeError`, and no solver is available.
  - PuLP 2.9's bundled CBC binary is x86-only, so it fails with `OSError: Bad CPU type in executable`.
- **Changed:** PuLP 2.9 with the `highspy` HiGHS backend (ADR-007).

## 2026-11-29 · Store discovery · Public Overpass servers are slow and flaky
- **Tried:** live OSM discovery with a 30 s timeout and two endpoints.
- **Happened:** on the first run both endpoints timed out. A manual `curl` showed `overpass-api.de` answering in 36.6 s while the mirror timed out at 60 s. A later run got HTTP 502 from the main server.
- **Changed:**
  - Client timeout raised to 90 s and server-side query timeout to 60 s.
  - Results are cached per (location, radius), so a slow call happens once.
  - The CLI reports failures cleanly instead of with a traceback.
  - The one successful real response is kept as a recorded fixture: 54 shops, 19 of them mapped to our chains. The parser is tested against it.
- **Open:** a reliable source for live discovery. Options are the Kroger Locations API for QFC/Fred Meyer, or Google Places with a key.

## 2026-11-29 · Store discovery · Target missing from results
- **Tried:** querying OSM for `shop=supermarket|wholesale|grocery`.
- **Happened:** no Target appeared within 5 mi of downtown Bellevue. Target is usually tagged `shop=department_store` in OSM.
- **Changed:** `department_store` is now queried, but such results are kept only when they map to a known chain, so other department stores are filtered out.
- **Not yet verified live:** the public server was returning 502. It is covered by a unit test.

## 2026-11-29 · Packaging · CLI not importable after first install
- **Happened:** `cartroute: ModuleNotFoundError`. The first `uv sync` ran before `src/cartroute/` existed, so no editable `.pth` file was written.
- **Changed:** reinstalled the package with `uv sync --reinstall-package cartroute`. This is documented here in case it recurs on a fresh clone; a normal `uv sync` on a complete checkout works.

## 2026-11-29 · Review · Four independent review agents on the first cut
Reviewers covered solver maths (adversarial counterexamples), data layer and API grounding, a fresh-clone run with a spec-compliance check, and code quality with mutation testing. Fixed in the same branch:
- **Solver bugs:**
  - Duplicate `required_store_ids` produced a wrong plan or a false "infeasible".
  - One pack size per line missed cheaper mixes: qty 3 with a 2-pack at $3 and a single at $2 cost $6 instead of $5.
  - Products of different sizes were compared as equals.
  - Displayed totals could be off by a cent.
  - A typo'd reward rate (120 %) was accepted.
- **Crash:** mixing naive and timezone-aware timestamps (e.g. receipts vs Kroger rows) raised `TypeError` inside price selection.
- **Data-layer bugs:**
  - One Kroger 404 or 429 discarded every price already fetched.
  - Overpass `remark` responses (HTTP 200 with partial data) were cached permanently.
  - Duplicate store, chain and card ids were silently overwritten.
  - Errors gave no file or row context.
- **Chat:** content-block replies from Responses-API or reasoning models would always route to "question". Fixed with `message.text`. SQLite connections are now closed.
- **Security hygiene:** API secrets appeared in `repr()`, and receipt photos outside `raw/` could be committed.
- **Tests:** 5 of 18 injected bugs survived the suite (radius edge, `valid_from` edge, skip tie, road factor, card tie-break). Boundary tests were added; all 8 targeted mutants are now caught.
- **Process:** `check-runs` accepted synthetic runs despite its help text. It now rejects them, and demo runs go to the git-ignored `.cartroute/runs/`.

## 2026-11-29 · Store discovery · Target fix verified live
- **Happened:** after the query was changed to `nwr` + `department_store`, a live call succeeded: 61 elements, 56 named shops, 21 mapped. Both downtown Bellevue Targets were found, which the earlier query had missed, and non-chain department stores were filtered out.
- **Changed:** the recorded fixture was replaced with this response, and the test counts were updated.
