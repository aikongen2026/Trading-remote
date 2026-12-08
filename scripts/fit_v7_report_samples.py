#!/usr/bin/env python3
"""Fit existing V7 research cohorts from a prepared private sample bundle.

The standalone CLI is offline. The same bounded fitter is also used by the
guarded V7 worker for private historical research, never order authority.
Keep source reports and derived coefficients private.
"""
import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trading_intelligence_v6 import fit
from v7_plan_learning import (
    SCHEMA, STOCK_FEATURES, CRYPTO_FEATURES, PLAN_FEATURES, EXIT_FEATURES,
)
from v7_historical_replay import (
    REPLAY_SCHEMA, FEATURES, EXIT_FEATURES as REPLAY_EXIT_FEATURES,
)

BUNDLE_SCHEMA = "v7_private_historical_development_v1"
MAX_BYTES = 4 * 1024 * 1024
MAX_ROWS = 8192
HASH = re.compile(r"[a-f0-9]{64}")
REV = re.compile(r"[a-f0-9]{40}")
OUTCOMES = frozenset(("TARGET", "STOP", "TRAIL", "TIMEOUT"))
COHORTS = {}
for market, features in (("stock", STOCK_FEATURES), ("crypto", CRYPTO_FEATURES)):
    for kind, target in (("entry", "plan_net"), ("exit", "exit_advantage")):
        COHORTS[f"v7_{kind}_{market}"] = (
            features + PLAN_FEATURES + (EXIT_FEATURES if kind == "exit" else ()),
            target, SCHEMA,
        )
        COHORTS[f"v7_replay_{kind}_{market}"] = (
            FEATURES if kind == "entry" else REPLAY_EXIT_FEATURES,
            target, REPLAY_SCHEMA,
        )


def numeric(value, limit):
    return type(value) in (float, int) and math.isfinite(value) and abs(value) <= limit


def load_bundle(path, expected_sha256):
    """Validate a single prepared bundle; never join overlapping bundles here."""
    with Path(path).open("rb") as src:
        raw = src.read(MAX_BYTES + 1)
    return parse_bundle(raw, expected_sha256)


def parse_bundle(raw, expected_sha256):
    """Validate the exact bytes already read by the private intake."""
    if not isinstance(expected_sha256, str) or not HASH.fullmatch(expected_sha256):
        raise ValueError("expected_sha256_required")
    if len(raw) > MAX_BYTES:
        raise ValueError("bundle_too_large")
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("bundle_checksum_mismatch")
    data = json.loads(raw)
    if (not isinstance(data, dict) or data.get("schema") != BUNDLE_SCHEMA
            or data.get("order_authority") is not False
            or data.get("auto_promotion") is not False
            or not REV.fullmatch(str(data.get("source_revision") or ""))):
        raise ValueError("bundle_schema")
    sources = data.get("source_files")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 32:
        raise ValueError("bundle_sources")
    hashes = set()
    for source in sources:
        if (not isinstance(source, dict)
                or not HASH.fullmatch(str(source.get("sha256") or ""))
                or source["sha256"] in hashes
                or not re.fullmatch(r"TradingBot_AI_ANALYSE_\d{1,2}d_\d{8}_\d{6}UTC\.zip",
                                    str(source.get("name") or ""))):
            raise ValueError("bundle_source_identity")
        hashes.add(source["sha256"])
    records = data.get("records")
    if not isinstance(records, dict) or set(records) != set(COHORTS):
        raise ValueError("bundle_cohorts")
    count = 0
    for key, rows in records.items():
        features, _, _ = COHORTS[key]
        if not isinstance(rows, list):
            raise ValueError("bundle_rows")
        count += len(rows)
        if count > MAX_ROWS:
            raise ValueError("bundle_row_limit")
        for row in rows:
            if (not isinstance(row, list) or len(row) != 4
                    or not numeric(row[0], 4.2e9) or row[0] <= 0
                    or not isinstance(row[1], list) or len(row[1]) != len(features)
                    or not all(numeric(value, 1e5) for value in row[1])
                    or not numeric(row[2], 1e7)
                    or not isinstance(row[3], str) or row[3] not in OUTCOMES):
                raise ValueError("bundle_sample")
    return data


def fit_bundle(data, digest, *, memory_ok=lambda: True):
    """Use the existing fixed optimizer, chronology, embargo and cost stress."""
    result = {}
    for key, (features, target, cohort) in COHORTS.items():
        if not memory_ok():
            raise RuntimeError("ai_memory_deferred")
        model = fit(data["records"][key], features, target)
        model.update(cohort=cohort, order_authority=False, auto_promotion=False,
                     activation_ready=False)
        result[key] = model
    return {
        "schema": "v7_offline_report_fit_v1",
        "mode": "PAPER_SHADOW_ONLY",
        "source_revision": data["source_revision"],
        "bundle_sha256": digest,
        "source_files": data["source_files"],
        "order_authority": False,
        "auto_promotion": False,
        "activation_ready": False,
        "trained_models": sum(x.get("model") is not None for x in result.values()),
        "models": result,
        "limitations": [
            "Prepared private historical labels; raw paths are not independently rederived here.",
            "One deduplicated source bundle only; do not concatenate overlapping reports.",
            "Later historical holdout is exploratory, not the frozen independent prospective evaluation.",
            "No operational model replacement or order authority.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True,
                        help="New private output file, not a runtime state path")
    args = parser.parse_args()
    # Refuse the actual runtime model name even if supplied by mistake.
    from trading_intelligence_v6 import MODEL_FILE
    if args.output.name == MODEL_FILE or args.output.resolve() == args.bundle.resolve():
        raise ValueError("operational_output_forbidden")
    data = load_bundle(args.bundle, args.sha256)
    result = fit_bundle(data, args.sha256)
    payload = json.dumps(result, allow_nan=False, indent=2)
    with args.output.open("x", encoding="utf-8") as dst:
        dst.write(payload)
    print("V7 historical research fit complete; order authority remains disabled.")


if __name__ == "__main__":
    main()
