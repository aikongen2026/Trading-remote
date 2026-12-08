"""Bounded staged historical intake inside the existing PAPER research worker.

One immutable, pre-deduplicated source package at a time. Raw report labels are
not independently authenticated here. Never replace MODEL_FILE, append data to
the production journal, combine overlapping packages, or grant order authority.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from scripts.fit_v7_report_samples import (
    BUNDLE_SCHEMA, COHORTS, MAX_BYTES, fit_bundle, parse_bundle,
)
from v7_plan_learning import MAX_MINUTES
from v7_historical_replay import HOLD

PARENT = "private_v7_research"
RESULT = "private_report_fit_v1.json"
MAX_RESULT_BYTES = 512 * 1024
MANIFEST_LIMIT = 32 * 1024
PACKAGE_NAME = re.compile(r"[a-f0-9]{16}")
SAMPLE_NAME = re.compile(r"V7_report_training_samples_(\d{8})\.json")
FIT_SCHEMA = "v7_private_worker_fit_v1"


def state(name, **extra):
    return {"state": name, "order_authority": False, "auto_promotion": False,
            "activation_ready": False, **extra}


def private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("private_directory_required")


def read_private(path, limit):
    # Reject symlinks, devices, FIFOs and public-readable data; read only a
    # bounded regular file and verify its size after opening.
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > limit:
        raise ValueError("private_file_required")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                 getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as src:
        actual = os.fstat(src.fileno())
        if (not stat.S_ISREG(actual.st_mode) or actual.st_mode & 0o077
                or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)
                or actual.st_size > limit):
            raise ValueError("private_file_changed")
        raw = src.read(limit + 1)
    if len(raw) != actual.st_size or len(raw) > limit:
        raise ValueError("private_file_size")
    return raw


def checked_member(directory, name, spec, limit):
    if not isinstance(spec, dict) or type(spec.get("bytes")) is not int:
        raise ValueError("member_manifest")
    raw = read_private(directory / name, limit)
    if len(raw) != spec["bytes"] or hashlib.sha256(raw).hexdigest() != spec.get("sha256"):
        raise ValueError("member_checksum")
    return raw


def flags(data, *, activation=False):
    return (isinstance(data, dict) and data.get("order_authority") is False
            and data.get("auto_promotion") is False
            and (not activation or data.get("activation_ready") is False))


def choose_package(parent):
    private_directory(parent)
    selected = None
    with os.scandir(parent) as entries:
        for entry in entries:
            if not PACKAGE_NAME.fullmatch(entry.name):
                continue
            if selected is not None:
                return None, "AMBIGUOUS"
            selected = Path(entry.path)
    if selected is None:
        return None, "WAITING_PACKAGE"
    private_directory(selected)
    return selected, None


def load_package(directory, now):
    manifest_raw = read_private(directory / "manifest.json", MANIFEST_LIMIT)
    meta = json.loads(manifest_raw)
    if not flags(meta, activation=True) or meta.get("format") != "private_v7_learning_package_v1":
        raise ValueError("package_manifest")
    files = meta.get("files")
    if not isinstance(files, dict) or len(files) != 2:
        raise ValueError("package_members")
    names = [n for n in files if SAMPLE_NAME.fullmatch(n)]
    if len(names) != 1:
        raise ValueError("package_samples")
    name = names[0]
    research_name = "V7_report_research_" + SAMPLE_NAME.fullmatch(name)[1] + ".json"
    if set(files) != {name, research_name}:
        raise ValueError("package_members")
    raw = checked_member(directory, name, files[name], MAX_BYTES)
    digest = hashlib.sha256(raw).hexdigest()
    data = parse_bundle(raw, digest)
    research = json.loads(checked_member(directory, research_name, files[research_name], MAX_RESULT_BYTES))
    if not flags(research, activation=True) or research.get("schema") != BUNDLE_SCHEMA:
        raise ValueError("research_schema")
    for key in ("source_revision", "source_files"):
        if not meta.get(key) == data.get(key) == research.get(key):
            raise ValueError("source_identity")
    count = sum(map(len, data["records"].values()))
    if not count or type(meta.get("sample_count")) is not int or meta["sample_count"] != count:
        raise ValueError("sample_count")
    cutoff = datetime.fromisoformat(meta["created_from_report_cutoff_utc"].replace("Z", "+00:00"))
    if cutoff.tzinfo is None or not 0 < cutoff.timestamp() <= now + 2:
        raise ValueError("report_cutoff")
    # A prepared label needs its complete outcome horizon before the report
    # cutoff. This cannot prove provenance, but rejects immature/future labels.
    latest = cutoff.timestamp() - 60 * max(MAX_MINUTES, HOLD)
    if any(row[0] > latest for rows in data["records"].values() for row in rows):
        raise ValueError("immature_label")
    return data, digest, hashlib.sha256(manifest_raw).hexdigest(), count


def validate_saved(saved, data, digest, manifest_digest, count):
    if (not flags(saved, activation=True) or saved.get("schema") != "v7_offline_report_fit_v1"
            or saved.get("worker_fit_schema") != FIT_SCHEMA
            or saved.get("mode") != "PAPER_SHADOW_ONLY"
            or saved.get("bundle_sha256") != digest
            or saved.get("manifest_sha256") != manifest_digest
            or saved.get("source_revision") != data["source_revision"]
            or saved.get("source_files") != data["source_files"]
            or saved.get("sample_count") != count):
        raise ValueError("saved_fit_conflict")
    models = saved.get("models")
    if not isinstance(models, dict) or set(models) != set(COHORTS):
        raise ValueError("saved_cohorts")
    for key, (features, target, schema) in COHORTS.items():
        m = models[key]
        if (not flags(m, activation=True) or m.get("samples") != len(data["records"][key])
                or m.get("features") != list(features) or m.get("target") != target
                or m.get("cohort") != schema
                or (m.get("model") is not None and not isinstance(m["model"], dict))):
            raise ValueError("saved_cohort_conflict")
    trained = sum(m.get("model") is not None for m in models.values())
    if saved.get("trained_models") != trained:
        raise ValueError("saved_fit_count")
    return trained


def publish_new(path, raw):
    # A completed result appears atomically. Existing results are immutable;
    # interruption leaves at most our private temporary file, never a partial
    # file at the final name. Do not delete any earlier research or history.
    fd, name = tempfile.mkstemp(prefix=".fit-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def evaluate(parent, now, *, memory_ok, storage_ok):
    """Called only under existing worker's PAPER, resource and heavy-work gates."""
    try:
        directory, reason = choose_package(parent)
        if reason:
            return state(reason)
        data, digest, manifest_digest, count = load_package(directory, now)
        path = directory / RESULT
        if path.exists() or path.is_symlink():
            trained = validate_saved(json.loads(read_private(path, MAX_RESULT_BYTES)),
                                     data, digest, manifest_digest, count)
            return state("ALREADY_FITTED", samples=count, trained_models=trained)
        if not memory_ok():
            return state("MEMORY_DEFERRED")
        fitted = fit_bundle(data, digest, memory_ok=memory_ok)
        fitted.update(worker_fit_schema=FIT_SCHEMA, manifest_sha256=manifest_digest,
                      sample_count=count, fit_at_utc=datetime.fromtimestamp(now, timezone.utc).isoformat())
        trained = validate_saved(fitted, data, digest, manifest_digest, count)
        raw = json.dumps(fitted, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
        if len(raw) > MAX_RESULT_BYTES:
            return state("SIZE_DEFERRED")
        if not memory_ok():
            return state("MEMORY_DEFERRED")
        if not storage_ok():
            return state("STORAGE_DEFERRED")
        publish_new(path, raw)
        return state("FITTED", samples=count, trained_models=trained)
    except RuntimeError as exc:
        if str(exc) == "ai_memory_deferred":
            return state("MEMORY_DEFERRED")
        return state("DEFERRED", error_type=type(exc).__name__)
    except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
        return state("REJECTED")
    except OSError as exc:
        return state("DEFERRED", error_type=type(exc).__name__)
