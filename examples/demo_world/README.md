# Demo world — SYNTHETIC

Everything in this folder is **synthetic**: store names, coordinates, prices, cards, and lists.
It exists so the planner, tests, and demos run end-to-end before real data is loaded.
**Numbers produced from it are not results** and must never appear in reports (`synthetic: true`
is set on the profile, lists, and every price row; run folders record `any_synthetic: true`).

The home coordinate is a public point in downtown Bellevue, WA — not anyone's address.
