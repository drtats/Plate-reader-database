# ADR-0047 Reviewed cultivation identity repair

Accepted 2026-12-14.

The shared-rule restriction below is extended by ADR 0048 for explicitly reviewed
matching-rule changes. Inconsistent saved rules and experiment numbers remain protected.

The previous condition-reassignment option ran after strict saved-component and
duplicate validation. A copied identity, such as the same ID on wells A10 and A11,
therefore blocked preview even when reassignment was explicitly enabled. Domain
issue context held the conflicting field, but the displayed exception omitted it.

Extend the existing opt-in `reassign_changed_conditions` setting to authorize
reviewed repairs for selected experiments. Valid primary plate/condition/replicate
components remain required. Redundant fields are checked against the actual well
identity and current strain; condition fingerprints may be updated after explicit
review. The deterministic regrouping path repairs duplicated slots and preserves
valid IDs where possible. Shared rules and experiment numbers cannot be changed by
this option. Unselected inconsistent identities continue to block allocation.

Current external ID reservations retain all owners. A duplicate ID must be retired
for every owner, with all affected experiments selected. Retaining it on one owner
would conflict with the other owner's history on the next operation. Previous IDs
remain reserved and are displayed in later previews. Changed IDs and their history
use the existing audit event and atomic metadata-save transaction. Stale previews
and failed saves cannot partially apply a repair. Raw observations and scientific
layout metadata are not modified by the repair.

Errors name the experiment, well and offending field, show saved and expected
values, and explain how to request a reviewed repair. The metadata-only library
projection now includes the experiment name for these diagnostics. No schema
migration or automatic write on preview/rerun is introduced.
