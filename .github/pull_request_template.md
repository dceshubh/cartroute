## What this changes
<!-- Functionality added or changed, in user terms. -->

## How it works
<!-- Key design points; link ADRs in docs/DECISIONS.md. -->

## How to try it
<!-- Exact commands and what the reviewer should see. -->

## Checklist
- [ ] `make lint` and `make test` pass
- [ ] New behaviour has tests; randomized/independent checks where logic is non-trivial
- [ ] No synthetic data feeds a reported metric (`make check-runs` passes)
- [ ] No secrets or personal data committed (`.env`, `data/private/`, raw receipts are git-ignored)
- [ ] `docs/FAILURE_LOG.md` updated with anything that failed and how we pivoted
- [ ] `docs/DECISIONS.md` updated for non-obvious choices
- [ ] README / AGENTS.md updated if setup or conventions changed
