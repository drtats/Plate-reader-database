# ADR-0048 Reviewed cultivation matching-rule changes

Accepted 2026-12-14.

Saved rules previously blocked switches from decimal-place matching to significant
figures or exact concentrations, even with explicit reassignment enabled. This
prevented correcting condition groups merged by low-dose rounding.

The existing explicit reassignment setting now authorizes changes to concentration
precision and additional condition fields for selected experiments. The planner
first validates identities against their saved rules, then computes a reviewed
plan using the requested rules. Stable group mappings preserve IDs; splits and
merges use the existing reserved-number and ID-history logic. The earlier legacy
significant-figure-to-decimal upgrade remains compatible: unchanged groups can
be previewed without reassignment, while group changes require it.

Without opt-in, the error identifies the experiment, old rule, requested rule and
the preview/save action needed. Preview never writes. Save recomputes the plan
under the existing transaction and version checks, records provenance and removes
the obsolete precision key from shared and per-well JSON in both directions.
Exactly one precision representation remains, preventing an old decimal setting
from overriding newly selected significant figures. Exact matching is represented
by a null decimal-place value.

Stored scientific concentrations, raw measurements, experiment numbers, team and
system codes remain unchanged. Conflicting existing shared/per-well rules still
block the operation. No schema migration is needed.
