"""Small, read-only memory diagnostics and admission for optional heavy work.

Process RSS and container usage measure different things. Container file cache
is reported separately; an RSS-only check cannot protect a container containing
other processes. This module never changes trading controls or kernel limits.
"""
from __future__ import annotations

import math
import os
import threading
from pathlib import Path

MIB = 1024 * 1024
HEAVY_WORK_LOCK = threading.Lock()


def _read(path):
    try:
        with Path(path).open("r", encoding="ascii") as stream:
            return stream.read(64 * 1024)
    except (OSError, UnicodeError):
        return ""


def _integer(value):
    try:
        number = int(value)
        return number if number >= 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _counters(path):
    result = {}
    for line in _read(path).splitlines():
        parts = line.split()
        if len(parts) >= 2:
            value = _integer(parts[1])
            if value is not None:
                result[parts[0]] = value
    return result


def _paths(proc_root, cgroup_root, version):
    """Own cgroup followed by ancestors; also support namespace-root mounts."""
    roots = [cgroup_root] if version == 2 else [cgroup_root / "memory", cgroup_root]
    relative = None
    for line in _read(proc_root / "self" / "cgroup").splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        if version == 2 and parts[0] == "0" and parts[1] == "":
            relative = parts[2]
            break
        if version == 1 and "memory" in parts[1].split(","):
            relative = parts[2]
            break
    candidates = []
    for root in roots:
        if relative and ".." not in Path(relative).parts:
            path = root / relative.lstrip("/")
            while True:
                candidates.append(path)
                if path == root:
                    break
                path = path.parent
        candidates.append(root)
    return list(dict.fromkeys(candidates))


def _container_record(path, version):
    usage_name = "memory.current" if version == 2 else "memory.usage_in_bytes"
    limit_name = "memory.max" if version == 2 else "memory.limit_in_bytes"
    current = _integer(_read(path / usage_name).strip())
    if current is None:
        return None
    limit = _integer(_read(path / limit_name).strip())
    # v2 uses "max"; v1 uses a huge page-aligned integer for no hard limit.
    if limit is not None and (limit <= 0 or limit >= (1 << 60)):
        limit = None
    stats = _counters(path / "memory.stat")
    if version == 2:
        anon = stats.get("anon")
        file_cache = stats.get("file")
        inactive = stats.get("inactive_file")
        shmem = stats.get("shmem")
        events = _counters(path / "memory.events")
        oom, killed, max_events = events.get("oom"), events.get("oom_kill"), events.get("max")
    else:
        anon = stats.get("total_rss", stats.get("rss"))
        file_cache = stats.get("total_cache", stats.get("cache"))
        inactive = stats.get("total_inactive_file", stats.get("inactive_file"))
        shmem = stats.get("total_shmem", stats.get("shmem"))
        events = _counters(path / "memory.oom_control")
        oom, killed = None, events.get("oom_kill")
        max_events = _integer(_read(path / "memory.failcnt").strip())
    # This is an estimate of the working set, not proof that every cached page
    # can be reclaimed immediately. The heavy-work reserve covers uncertainty.
    reclaimable = min(current, inactive) if inactive is not None else 0
    working_set = max(0, current - reclaimable)
    return {
        "cgroup_version": version,
        "cgroup_scope": "self_or_constraining_ancestor",
        "cgroup_current_bytes": current,
        "cgroup_limit_bytes": limit,
        "cgroup_anon_bytes": anon,
        "cgroup_file_bytes": file_cache,
        "cgroup_inactive_file_bytes": inactive,
        "cgroup_shmem_bytes": shmem,
        "cgroup_working_set_bytes": working_set,
        "cgroup_raw_headroom_bytes": max(0, limit - current) if limit is not None else None,
        "cgroup_working_set_headroom_bytes": max(0, limit - working_set) if limit is not None else None,
        "oom_events": oom,
        "oom_kills": killed,
        "memory_limit_events": max_events,
    }


def memory_snapshot(*, proc_root="/proc", cgroup_root="/sys/fs/cgroup"):
    """Return byte counters only; unavailable counters remain None, never zero.

    Optional roots allow deterministic Linux v1/v2 fixture tests without
    accessing or changing real kernel accounting. No dependencies are needed.
    """
    proc_root, cgroup_root = Path(proc_root), Path(cgroup_root)
    process = {}
    for line in _read(proc_root / "self" / "status").splitlines():
        key, _, value = line.partition(":")
        if key not in {"VmRSS", "VmHWM", "RssAnon", "RssFile", "RssShmem"}:
            continue
        parts = value.split()
        number = _integer(parts[0]) if parts else None
        if number is not None and len(parts) > 1 and parts[1] == "kB":
            process[key] = number * 1024
    out = {
        "available": bool(process),
        "process_rss_bytes": process.get("VmRSS"),
        "process_peak_rss_bytes": process.get("VmHWM"),
        "process_anon_bytes": process.get("RssAnon"),
        "process_file_bytes": process.get("RssFile"),
        "process_shmem_bytes": process.get("RssShmem"),
        "cgroup_version": None,
        "cgroup_current_bytes": None,
        "cgroup_limit_bytes": None,
        "cgroup_anon_bytes": None,
        "cgroup_file_bytes": None,
        "cgroup_inactive_file_bytes": None,
        "cgroup_shmem_bytes": None,
        "cgroup_working_set_bytes": None,
        "cgroup_raw_headroom_bytes": None,
        "cgroup_working_set_headroom_bytes": None,
        "oom_events": None,
        "oom_kills": None,
        "memory_limit_events": None,
    }
    records = []
    for version in (2, 1):
        for path in _paths(proc_root, cgroup_root, version):
            record = _container_record(path, version)
            if record is not None:
                records.append(record)
        if records:
            break
    if records:
        constrained = [r for r in records if r["cgroup_limit_bytes"] is not None]
        # An ancestor can be the binding limit even if our own group says max.
        # Use the tightest observed headroom, including its other processes.
        selected = min(constrained, key=lambda r: r["cgroup_working_set_headroom_bytes"]) if constrained else records[0]
        out.update(selected, available=True)
    return out


def export_memory_status(reserve_mb=64, *, snapshot=None, render=None):
    """Admission status for exports/research/backups; reserve at least 64 MiB.

    Call after acquiring HEAVY_WORK_LOCK and before allocating report data.
    Outside Render an unavailable hard limit is reported but does not block
    local tools/tests. On Render unknown accounting fails closed for optional
    heavy work. Neither result alters order execution or position protection.
    """
    diag = memory_snapshot() if snapshot is None else dict(snapshot)
    if render is None:
        render = os.getenv("RENDER", "").strip().lower() in {"1", "true", "yes", "on"}
    try:
        requested = float(reserve_mb)
        if not math.isfinite(requested):
            raise ValueError
        reserve = math.ceil(max(64.0, requested) * MIB)
    except (TypeError, ValueError, OverflowError):
        reserve = 64 * MIB
    current = _integer(diag.get("cgroup_current_bytes"))
    limit = _integer(diag.get("cgroup_limit_bytes"))
    inactive = _integer(diag.get("cgroup_inactive_file_bytes")) or 0
    known = current is not None and limit is not None and 0 < limit < (1 << 60)
    working_set = max(0, current - min(current, inactive)) if current is not None else None
    headroom = max(0, limit - working_set) if known else None
    allowed = headroom >= reserve if known else not bool(render)
    error = None if allowed else ("MEMORY_HEADROOM_LOW" if known else "MEMORY_STATUS_UNAVAILABLE")
    return {**diag, "available": known, "allowed": allowed, "error": error,
            "reserve_bytes": reserve, "headroom_bytes": headroom,
            "headroom_basis": "cgroup_working_set" if known else "unavailable",
            "unknown_policy": "defer_optional_work" if render else "allow_local_work"}
