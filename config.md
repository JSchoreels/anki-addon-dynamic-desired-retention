# Dynamic Desired Retention

Requires an Anki build with `gui_hooks.reviewer_will_compute_desired_retention`.
Grade rules and field-rule interval bounds also require
`gui_hooks.reviewer_will_update_scheduling_states`.

Configure ordered search rules in JSON. The first search rule whose Anki search
query matches the current review card provides the desired retention override.
If no search rule matches, field rules can read a note field and match configured
threshold values.

Search rules, field rules and grade rules can be edited from
`Tools > FSRS Dynamic Desired Retention Table`.
In the editor, `90`, `90%`, and `0.90` all mean 90%.
The editor displays those values as `90`.
When editing JSON directly, use decimal values: `0.9` means 90%.

`cache_matches_during_review` defaults to `true`. Bulk rule matches are reused
during a review session, so state-dependent searches may use an earlier match
until review is left or rules are reloaded. Set it to `false` to recalculate
bulk matches on every refresh. Single-card answer scheduling and Card Info
continue to evaluate their rules separately.

Use decimal desired retention values:

```json
{
  "rules": [
    {
      "query": "Frequency<1000 note:Japanese",
      "desired_retention": 0.9
    }
  ],
  "field_rules": [
    {
      "note_type": "Japanese",
      "field": "Frequency",
      "scope_query": "deck:Japanese",
      "filter_query": "tag:excluded",
      "field_value_mode": "absolute",
      "relative_top_direction": "lower",
      "value_type": "number",
      "linear_between_thresholds": false,
      "minimum_desired_retention": 0.5,
      "minimum_retention_minimum_interval": 30,
      "minimum_retention_maximum_interval": 365,
      "thresholds": [
        {
          "value": "1000",
          "desired_retention": 0.9,
          "minimum_interval": 2,
          "maximum_interval": 30
        },
        {
          "value": "20000",
          "desired_retention": 0.6
        }
      ]
    }
  ],
  "grade_rules": []
}
```

For numeric field rules without `linear_between_thresholds`, thresholds act as
steps. With `relative_top_direction: "lower"`, values up to `1000` resolve to
`0.9`, values from `1001` through `20000` resolve to `0.6`, and values above
`20000` resolve to `0.5`. With `relative_top_direction: "higher"`, higher field
values receive the higher desired retention and the threshold order is reversed.
The editor always includes a `Minimum Retention` row for numeric rules; older
rules without one are initialized to 50% when opened in the editor.

Each threshold slice can set optional `minimum_interval` and `maximum_interval`
values in days. The special `Minimum Retention` slice stores its bounds as
`minimum_retention_minimum_interval` and
`minimum_retention_maximum_interval` on the field rule. Interval bounds are
positive whole numbers of days, and a maximum must not be lower than its
matching minimum. When a field rule matches, these bounds clamp the answer
button review intervals for that slice.

`scope_query` is an optional Anki search query that must match for a field rule
to apply. `filter_query` is the exclusion query: if it matches the current card,
the field rule is skipped.

For numeric field rules with `linear_between_thresholds`, a field value between
two thresholds is interpolated linearly. Values outside the configured threshold
range are clamped to the nearest threshold, except values above the highest
threshold use `minimum_desired_retention` when it is set.

Numeric field rules can also set `"field_value_mode": "relative"`. In that mode
threshold values are top-percentile cutoffs for the selected field, computed at
review time from cards matching the same note type and optional `scope_query`,
minus cards matching `filter_query`.
`"relative_top_direction": "lower"` means `Top 10%` uses the lowest 10% of
numeric field values. `"relative_top_direction": "higher"` means `Top 10%` uses
the highest 10%.

Numeric threshold desired retention must follow the selected direction: rows
closer to `Higher DR for` must not have lower desired retention than later rows,
and `minimum_desired_retention` must not be higher than the least-important
threshold.

Grade rules are disabled by default. `grade_rules` stores enabled answer-button
rules only:

```json
{
  "grade_rules": [
    {
      "grade": "again",
      "mode": "absolute",
      "value": 0.9
    },
    {
      "grade": "easy",
      "mode": "relative",
      "value": -0.2
    }
  ]
}
```

`grade` is one of `again`, `hard`, `good`, or `easy`. Absolute values replace
the review desired retention. Relative values move from the current review
desired retention toward 100% when positive and toward 0% when negative.

In the field-rule editor, conflicting threshold rows are highlighted instead of
shown in a separate error column. The editor also shows read-only workload
estimates for each threshold slice. `Workload` is the sum of `1 / interval` for
matching cards that have FSRS stability; `Workload Ratio` is that slice's share
of the field rule's total estimated workload. Below the threshold table,
`Total Workload` sums the slice workloads and `Expected Retention` shows the
workload-weighted desired retention. The estimates run in the background and
show `...` while refreshing. Intervals are computed through Anki's FSRS interval
API for each card and desired retention, so the active card-level FSRS preset is
used when available. When Anki's batch ADR target helper returns a native
Dynamic DR mapping for that card and desired retention, the workload estimate
uses the Good-button ADR retention as the interval target; otherwise it uses the
fixed desired retention. The same slice interval bounds are applied to the
projected intervals before the workload is summed.

When no rule matches, the add-on returns `null` to Anki's hook, and Anki uses the
deck/preset desired retention.

## Randomizer

The randomizer is off by default. When enabled, a small random share of answers
gets a randomized desired retention, so the next interval is multiplied by a
random factor. This adds diversity to review data (for example to train
models). It is configured in JSON only:

```json
{
  "randomizer": {
    "enabled": true,
    "rate": 0.02,
    "max_factor": 2.0
  }
}
```

`rate` is the share of answers that are randomized (`0` to `1`). A rate of `1`
with a small `max_factor` behaves like a wider fuzz on every review; a low rate
with a large `max_factor` gives few but strongly shifted reviews. `max_factor`
(`1` to `4`) bounds the interval multiplier, drawn log-uniformly between
`1/max_factor` and `max_factor`. The factor is converted to a desired retention
with the FSRS-6 default forgetting curve, clamped to 50%-99%; this is
approximate for other decays and for RWKV curves. When no rule matches, the deck
preset desired retention is the starting point.

The draw is a hash of the card id and its review count: it changes after each
answer, stays the same while the card is shown (and re-scored), and follows the
card through sync and undo without storing anything. The randomizer setting
stays in the local add-on config and is not synced with the collection.
