# Recorded fixtures (real data)

| File | What | Captured | License / attribution |
|---|---|---|---|
| `overpass_bellevue_downtown_5mi_2026-11-29.json` | Raw Overpass API response to `cartroute.data.discovery.overpass_query(47.6150, -122.2010, 5)`: `nwr` with `shop` in (supermarket, wholesale, grocery, department_store) within 5 mi of a public point in downtown Bellevue, WA. 61 elements. | 2026-11-29 | © OpenStreetMap contributors, ODbL 1.0 — https://www.openstreetmap.org/copyright |

Recorded responses are real third-party data. They are used to test parsers against real-world shapes and are not evaluation datasets. Re-record a fixture whenever the query changes, and update the expected counts in `tests/test_data.py`.
