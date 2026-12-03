# Reel performance: one definition of quality and views

Candidate C5 of the 2026-11-03 full-codebase architecture review, rated "Worth exploring".
Status: implemented.

## 1. Problem

- A reel's quality score had two implementations: `engine/observability.py::latest_quality_scores()`
  (reel list, insights) and an inline `next(... reversed(jobs) ...)` in
  `api/routers/reels.py::_pipeline_summary()` (reel detail).
- A reel's views (max across its cuts) was written out in `_reel_list_metrics()` and again in
  `engine/analytics/correlation.py::load_reel_stats()`, tied only by a comment.

All copies agreed. The risk was a future change to either definition having to find every copy.

## 2. Design

New module `engine/analytics/reel_performance.py`:

- `ReelPerformance(quality_score: int | None, views: int | None)`, frozen.
- `quality_from(jobs) -> int | None`: one reel's jobs, ascending `created_at`; the last non-null
  `meta["quality_score"]`.
- `performance_for(db, reels) -> dict[int, ReelPerformance]`: one jobs query for all the reels,
  none for an empty list; reads `reel.cuts`.

Views has no public function of its own: every caller that needs views has `Reel` objects.

Callers:

| Caller | Before | After |
|---|---|---|
| `list_reels` | `_reel_list_metrics()` (removed) | `performance_for()`; the template is unchanged |
| `_pipeline_summary()` | inline copy | `quality_from(jobs)` on the jobs it already loads; signature unchanged |
| `load_reel_stats()` | own jobs query, `latest_quality_scores()`, own `max()` | `performance_for()`; keeps its "both figures present" filter, which is a correlation rule |

`latest_quality_scores()` is removed from `engine/observability.py` with no alias.

## 3. Behavior

One difference for data the app writes: `GET /api/insights` with no reels no longer issues a jobs
query (the old `load_reel_stats()` ran one with an empty `IN`). Page output is identical. With
reels, the same single reels query and single jobs query run.

One difference for corrupt data only: the old detail page read jobs newest first and stopped at the
first score, so a job whose `meta` is a truthy non-dict, older than a scored one, was never read.
`quality_from()` reads every job and raises on it, as the list page always did. No code path writes
such a `meta`.

## 4. Not done

- The detail panel's `StageEvent` cost, latency and per-stage aggregation stays in
  `_pipeline_summary()`: nothing else computes its latency totals or per-stage breakdown
  (`engine/generation/estimate.py` does total cost per reel separately, for its historical average,
  and, unlike the panel, excludes no stages), so the move is left out of this change.
- The jobs query still loads every job type; only `generate` jobs record a score. A
  `Job.type == generate` filter would change the query, not the result.
- How `load_reel_stats()` loads reels (every reel with its cuts, once per insights page) is unchanged.

## 5. Verification

- `tests/test_reel_performance.py`: 10 tests committed first, passing on the old code, pinning that
  the list page, the detail page and the insights analysis agree on the quality score, and the list
  page and the insights analysis on views (latest by `created_at`, a later unscored job, zero versus
  missing, max across cuts), plus the list page's jobs query count; 6 more for the new module, the
  empty insights page and, after review, the detail page's single jobs query and a score counting
  whatever the job's status. The list page test also pins its reels and cuts query counts.
- `test_reels_router.py`, `test_correlation.py` and `test_insights_router.py` pass unmodified.
- Mutation battery, 13 mutants (first score wins, truthiness on score and views, a later null
  erasing a score, min instead of max, default 0, missing or descending `order_by`, missing empty
  return, swapped fields, `or` and truthiness in the correlation filter, detail page reading only the
  first job): all killed.
