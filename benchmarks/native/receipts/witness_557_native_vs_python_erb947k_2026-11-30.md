# Witness 557 native — analysis

code `1dcd8607`; bed gene set `729ca5d9fe20` (947531 genes); native p1=True p2=False

- native vs python (same code): **EXACT_REPRODUCE** (summary max abs diff 0.0, per-needle diffs 0, paired delivered +0/-0)
- native vs earlier python witness (c120148a): **EXACT_REPRODUCE** (summary max abs diff 0.0, per-needle diffs 0, paired delivered +0/-0)
- native vs v0.11.4 witness: **EXACT_REPRODUCE** (summary max abs diff 0.0, per-needle diffs 0, paired delivered +0/-0)

| | p1_native | p2_python | prev_python_c120148a | ref_v0114 |
|---|---|---|---|---|
| query wall mean (ms) | 17109.1 | 19882.7 | 19760.3 | 27273.7 |
| query wall p50 (ms) | 17297.1 | 19204.4 | 18993.4 | 25590.8 |
| query wall p90 (ms) | 24336.9 | 29298.0 | 29208.5 | 41760.3 |
| query wall p95 (ms) | 26071.3 | 32666.9 | 33640.6 | 47115.0 |
| query wall max (ms) | 182454.0 | 173586.5 | 161154.9 | 241372.6 |
| sum of query wall (s) | 8041.3 | 9344.9 | 9287.3 | 12818.7 |

| stage median (ms) | p1_native | p2_python | prev_python_c120148a | ref_v0114 |
|---|---|---|---|---|
| authority | 896.5 | 3101.6 | 2813.7 | 5265.5 |
| fts5 | 2585.4 | 2691.3 | 2382.6 | 3202.2 |
| tag_exact | 1439.0 | 1465.2 | 1330.3 | 1857.2 |
| tag_prefix | 1351.9 | 1370.7 | 1271.4 | 1771.6 |
| access_rate | 461.6 | 239.1 | 1464.3 | 624.4 |
| lex_anchor | 299.6 | 301.8 | 286.4 | 388.1 |
| tier_telemetry | 129.4 | 134.2 | 121.9 | 166.2 |
| body_fetch | 17.8 | 17.3 | 17.0 | 22.9 |
| fusion_prep | 10.3 | 10.7 | 10.3 | 14.9 |
| publish_scores | 3.1 | 3.1 | 2.9 | 4.4 |
| harmonic | 3.1 | 3.2 | 2.7 | 4.3 |
| coact_expand | 0.4 | 0.5 | 0.8 | 0.9 |
| rerank_combine | 0.1 | 0.1 | 0.1 | 0.1 |
| rrf_telemetry | 0.0 | 0.0 | 0.0 | 0.0 |
