# Judge: price faithfulness (binary)

Items: 47 (25 real extracted rows, 22 perturbed copies).
- Perturbed rows the judge rejected: 22/22
- Real rows the judge accepted: 24/25 (true labels AI-drafted; judge κ 0.96 vs an AI labeller, human κ not done)

Human labels: fill data/labels/judge_labelling.csv (two independent labellers), then run `cartroute judge-kappa` for human–human and judge–human κ with 95% CIs.
