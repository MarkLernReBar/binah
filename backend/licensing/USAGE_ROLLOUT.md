# Usage schema rollout

The usage-context schema is an expand-only rolling change. New columns retain
database defaults so workers running the previous model can keep inserting
legacy usage rows during a mixed-version window. Indexes are built concurrently;
checks are installed `NOT VALID` and validated in the following migration.

Run `.github/workflows/usage-rollout.yml` only with a full commit SHA, phase
`migrate_enable_verify`, confirmation `APPLY_USAGE_ROLLOUT`, and a GitHub
Environment that requires approval and supplies `TARGET_DATABASE_URL`.
The workflow has one migration runner, enables the default-off reconciliation
schedule only after Environment approval, performs one overlap-safe checkpoint,
and uploads the JSON health gate. It does not deploy application code.

The postflight fails unless `usage-reservations-reconcile-every-5m` is enabled
and reports no expired pre-execution or ambiguous started reservations. Roll
back by disabling that periodic row first. Do not reverse the expand migration
while any old or new application worker is live; the retained columns and
defaults are safe to leave in place while application code is rolled back.
