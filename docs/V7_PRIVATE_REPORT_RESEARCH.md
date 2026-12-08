# Private historical V7 report samples (offline only)

The owner can combine overlapping report ZIPs in an isolated private workspace, deduplicate immutable decision identities and same-feed UTC bars, exclude conflicts, and reconstruct complete chronological recorded-plan paths and counterfactual replay windows using the existing V7 algorithms. The reports and prepared data must not be committed to this public repository.

This tool is the final fitting adapter for an already prepared private sample bundle, not a raw ZIP importer or a production model loader. It checks its expected SHA-256, schema, eight cohort keys, finite feature vectors and outcome types, and unique source hashes. One bundle at a time; do not concatenate overlapping bundles. The offline preparation must independently establish identity deduplication, point-in-time features, feed provenance, path completeness, sample selection before outcomes and actual report coverage.

Use the existing repository environment and its normal offline dependencies:

    python scripts/fit_v7_report_samples.py /private/prepared.json --sha256 EXPECTED_HASH --output /private/v7_offline_fit.json

The adapter calls the existing fixed V7 fit for each cohort and returns its research diagnostics. The result is a new private artifact. It refuses the runtime model filename and existing output files. It never writes the production state, touches a broker, starts a scheduler, changes risk, grants authority, or changes the locked independent evaluation calendar. Historical rolling holdout is exploratory. A prepared dataset or completed fit is not evidence of profitability, operational readiness, or independently authenticated raw labels.

Keep the original reports, source hashes, derived samples and private results in the owner's approved archive. Publish only generic code and synthetic tests, never the private records or trained coefficients.
