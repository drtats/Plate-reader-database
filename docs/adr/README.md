# Architecture Decision Records

ADRs record decisions that constrain multiple modules or phases.

- Use the next available four-digit number.
- Copy `template.md`.
- Mark the status as proposed, accepted, superseded, or rejected.
- Link superseding and superseded records.
- Do not rewrite the reasoning of an accepted ADR; add a new ADR instead.

## Accepted decisions

- [ADR-0001](0001-streamlit-python-platform.md): Streamlit/Python platform
- [ADR-0002](0002-turso-storage-adapters.md): storage adapters and Turso drivers
- [ADR-0003](0003-layered-module-boundaries.md): dependency boundaries
- [ADR-0004](0004-immutable-raw-data.md): immutable raw observations
- [ADR-0005](0005-schema-v1-and-numbered-migrations.md): schema and migrations
- [ADR-0006](0006-oidc-and-database-roles.md): authentication and authorization
- [ADR-0007](0007-standard-sqlite-portable-format.md): portable export format
- [ADR-0008](0008-additive-mic-contract-extension.md): additive MIC workflow contracts
- [ADR-0009](0009-defer-automatic-offline-sync.md): defer automatic offline sync
- [ADR-0010](0010-official-python-libsql-remote-adapter.md): official remote libSQL adapter
- [ADR-0011](0011-restore-rich-import-metadata-and-layout.md): rich import metadata/layout
- [ADR-0012](0012-complete-backend-parity-before-ui-work.md): backend parity before UI work
- [ADR-0013](0013-unify-growth-metadata-and-layout-editors.md): unified Growth editors
- [ADR-0014](0014-activate-template-and-saved-option-backend.md): supporting data backend/UI
- [ADR-0015](0015-restore-growth-overview-and-qc.md): lazy Growth overview and QC
- [ADR-0016](0016-detect-stale-growth-backgrounds.md): stale Growth background detection
- [ADR-0017](0017-restore-typed-mic-result-search.md): typed MIC result search and columns
- [ADR-0018](0018-restore-configurable-mic-visualization.md): configurable MIC visualization
- [ADR-0019](0019-dependency-free-growth-pdf-export.md): dependency-free Growth PDF export
- [ADR-0020](0020-use-system-arrow-memory-pool.md): stable Arrow allocator for editors
- [ADR-0021](0021-support-private-hosted-access-identity.md): private hosted-access identity
- [ADR-0022](0022-store-growth-series-as-compressed-matrices.md): compressed Growth series
- [ADR-0023](0023-separate-library-discovery-and-plate-comparison.md): separate Library and comparison
- [ADR-0024](0024-select-individual-wells-for-plate-comparison.md): individual-well comparison selection
- [ADR-0025](0025-add-library-medium-and-inoculum-summaries.md): Library medium/inoculum summaries
- [ADR-0026](0026-add-multi-run-growth-tabular-export.md): multi-run Growth tabular export
- [ADR-0027](0027-make-layout-custom-columns-assay-wide.md): assay-wide layout custom columns
- [ADR-0028](0028-backfill-existing-layout-column-definitions.md): pre-registry column backfill
- [ADR-0029](0029-show-custom-layout-fields-in-run-library.md): custom Run Library columns
- [ADR-0030](0030-share-growth-run-summary-tables.md): shared Library/export summary columns
- [ADR-0031](0031-separate-experiment-and-well-export-rows.md): homogeneous experiment metadata export
- [ADR-0032](0032-name-single-run-growth-exports.md): experiment/hash single-run filenames
- [ADR-0033](0033-export-all-growth-layout-columns.md): complete Growth layout export columns
- [ADR-0046](0046-growth-checkerboard-layout-and-exports.md) covers Growth checkerboard layouts and exports.
- [ADR-0047](0047-reviewed-cultivation-identity-repair.md): reviewed cultivation identity repair.
- [ADR-0048](0048-reviewed-cultivation-matching-rule-changes.md): reviewed cultivation matching-rule changes.
