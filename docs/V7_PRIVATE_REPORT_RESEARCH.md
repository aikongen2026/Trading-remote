# Private historical V7 report samples (offline only)

The owner can combine overlapping report ZIPs in an isolated private workspace, deduplicate immutable decision identities and same-feed UTC bars, exclude conflicts, and reconstruct complete chronological recorded-plan paths and counterfactual replay windows using the existing V7 algorithms. The reports and prepared data must not be committed to this public repository.

This tool is the final fitting adapter for an already prepared private sample bundle, not a raw ZIP importer or a production model loader. It checks its expected SHA-256, schema, eight cohort keys, finite feature vectors and outcome types, and unique source hashes. One bundle at a time; do not concatenate overlapping bundles. The offline preparation must independently establish identity deduplication, point-in-time features, feed provenance, path completeness, sample selection before outcomes and actual report coverage.

Use the existing repository environment and its normal offline dependencies:

    python scripts/fit_v7_report_samples.py /private/prepared.json --sha256 EXPECTED_HASH --output /private/v7_offline_fit.json

The adapter calls the existing fixed V7 fit for each cohort and returns its research diagnostics. The result is a new private artifact. It refuses the runtime model filename and existing output files. It never writes the production state, touches a broker, starts a scheduler, changes risk, grants authority, or changes the locked independent evaluation calendar. Historical rolling holdout is exploratory. A prepared dataset or completed fit is not evidence of profitability, operational readiness, or independently authenticated raw labels.

Keep the original reports, source hashes, derived samples and private results in the owner's approved archive. Publish only generic code and synthetic tests, never the private records or trained coefficients.

## Staged worker intake

A private, owner-prepared package staged under the existing state directory at `private_v7_research/<package-id>` can be read by the existing V7 training scheduler. The manifest and its two JSON members must agree on source revision, source identities, non-authority flags, checksums and counts; a conservative full outcome horizon must precede the report cutoff. Private file modes, bounded reads, the existing PAPER/fresh-status gate, disk reserve, memory admission and shared heavy-work lock apply. Multiple packages are ambiguous and are never concatenated automatically. The same fixed V7 fitter is used, with a memory admission check between cohorts. A new fit is written atomically once to a private immutable `private_report_fit_v1.json` in that package directory. An existing matching fit is read, not fitted again; a conflicting result is preserved. The worker logs only aggregate status/counts. This is an integrated historical research input, not replacement of the live model, an independent evaluation, a journal importer, or authority to trade. The ordinary training worker continues its normal schedule. No source records, coefficients, or package IDs belong in GitHub.
