# V7 crypto recovery of previously cached gaps

A cached incomplete or empty immutable provider response previously returned
before the existing crypto_rest_backfill lookup. This could leave an eligible
recorded-plan opportunity permanently without a label after a later ordinary
backfill had already collected its complete compatible path.

The research reader now permits the existing read-only REST archive lookup
after a cached empty/gap result for crypto only. It retains all known primary
and cached minutes for corroboration. A label still requires one entire
complete positive-volume window from a single explicitly sourced archive,
with all observed minutes present and identical; conflicting or zero-volume
primary/cached/archive observations remain unknown. Missing fragments are
not concatenated into a label. Cached responses remain immutable, and cached
gaps still do not queue a provider retry. Existing memory, time, SQL row and
API budgets remain unchanged. No new data acquisition, order/risk/model
authority or scheduler. The path-reader revision requests one ordinary guarded
model refresh under the existing scheduling mechanism.

Tests reproduce empty/partial cached responses hiding a complete corroborating
archive, and preserve missing labels for conflicts, zero volume or still
incomplete windows. Actual label recovery depends on available compatible
archived data. No claim of recovered production sample count or profitability
before the deployed training report is inspected.
