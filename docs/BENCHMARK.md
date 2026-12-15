# Benchmark

## Benchmark

`tools/bench.py` runs the whole performance matrix automatically: workers,
prefetch, Tor instances/circuit caps, browser tier, inline icons, then an
endurance run. Every point gets a fresh database, a log and a row in
`results.csv`, with a Markdown summary. It needs a working Tor and the
virtualenv:

```bash
.venv/bin/python tools/bench.py -h     # all options
```

By default it runs 60 minutes per point across the full matrix: about 20 hours
(16 points plus the 4-hour endurance run).

## What it measures

Per point: pages/hour and attempts/hour (charged on crawl time, not Tor bootstrap),
success rate, p50/p90 latency, the top error buckets, peak CPU and PSS of the whole
process tree, Tor traffic through the control port, and database/WAL growth.

## Phases

1. workers (20/40/60/80) against the external daemon, light-only;
2. prefetch per worker (4/6/8) at the best worker count;
3. Tor instances and circuit caps (external vs 1/2/3 direct instances, 128/256);
4. browser tier off vs on;
5. inline icons off vs on (triage every 15 minutes);
6. an endurance run of the overall winner.

Each phase feeds its winner to the next, and every point uses a fresh database.
Results go to `bench-results/results.csv` and `summary.md`; `--resume` continues
an interrupted session, `--quick` halves the matrix.
