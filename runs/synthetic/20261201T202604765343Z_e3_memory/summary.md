# E3: full history vs compaction + structured memory (SYNTHETIC sessions)

Probes: 19 over 4 simulated shoppers, each 6 sessions x 30 turns.

| Arm | Recall | Tokens / turn |
|---|---|---|
| A. full history | 100% | 5123 |
| B. compaction + memory | 100% | 1488 |

Recall difference B - A: +0% (95% CI +0% to +0%).
Token reduction: 71% (95% CI 70% to 71%).
Cached share of prompt tokens on arm-B probe calls: 0% (the provider caches prompt prefixes of 1024+ tokens only).

**Pre-registered rule** (recall no worse AND >= 30% fewer tokens): **adopt B**.
