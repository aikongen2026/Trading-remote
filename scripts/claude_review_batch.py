"""Plan bounded review batches for the exact checked-out public source revision."""
import argparse
from collections import Counter
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

MAX_LINES = 180
MAX_RANGES = 6
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 12 * 1024 * 1024
MAX_RANGE_BYTES = 20000
MAX_BATCH_BYTES = 40000
EXTENSIONS = {".py", ".js", ".ts", ".tsx", ".css", ".html", ".yml", ".yaml",
              ".json", ".toml", ".sh", ".ps1", ".bat", ".webmanifest", ".sql"}
EXACT = {"Dockerfile", "requirements.txt", ".dockerignore", ".gitignore",
         "VERSION.txt", "Procfile", "Makefile"}
PRIORITY = (
    "symbol_pnl.py", "pnl_activity_recovery.py", "broker_history.py",
    "tests/test_symbol_pnl.py", "trade_export.py", "position_state.py",
    "execution_guard.py", "trading_bot.py", "trading_intelligence_v6.py",
    "v7_plan_learning.py", "v7_history_recovery.py", "ai_training_worker.py",
)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def requested_batch(command):
    if command == "@claude review-v7":
        return 1
    match = re.fullmatch(r"@claude review-v7 batch-([1-9][0-9]{0,3})", command)
    if not match:
        raise ValueError("Invalid review command")
    return int(match.group(1))


def exclusion(path, mode):
    low = path.lower()
    parts = PurePosixPath(low).parts
    if mode not in ("100644", "100755"):
        return "non_regular"
    if (not re.fullmatch(r"[A-Za-z0-9._/-]+", path)
            or path.startswith("/") or ".." in parts):
        return "unsafe_path"
    if (any(p.startswith(".env") or p in (".git", ".claude") for p in parts)
            or "credential" in low or "secret" in low
            or low.endswith((".pem", ".key", ".p12", ".pfx"))):
        return "credential_excluded"
    if "vendor" in parts:
        return "third_party"
    if parts and parts[0] == "knowledge":
        return "knowledge_data"
    if (PurePosixPath(path).suffix.lower() not in EXTENSIONS
            and PurePosixPath(path).name not in EXACT):
        return "non_source"
    return None


def priority(path):
    return (PRIORITY.index(path) if path in PRIORITY else len(PRIORITY), path)


def make_plan(root):
    root = root.resolve()
    if Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve() != root:
        raise ValueError("Root must be the repository root")
    revision = git(root, "rev-parse", "HEAD").decode().strip()
    git(root, "diff", "--quiet", "HEAD", "--")
    eligible = []
    excluded = Counter()
    for row in git(root, "ls-tree", "-r", "-z", "--full-tree", "HEAD").split(b"\0"):
        if not row:
            continue
        meta, raw_path = row.split(b"\t", 1)
        mode, kind, _ = meta.decode("ascii").split()
        path = raw_path.decode("utf-8", errors="strict")
        reason = exclusion(path, mode)
        if reason or kind != "blob":
            excluded[reason or "non_regular"] += 1
            continue
        eligible.append(path)
    ranges = []
    unassigned = []
    total_bytes = 0
    total_lines = 0
    for name in sorted(eligible, key=priority):
        path = root / name
        if not path.resolve().is_relative_to(root) or path.is_symlink():
            raise ValueError("Unsafe source checkout")
        size = path.stat().st_size
        if size > MAX_FILE_BYTES or total_bytes + size > MAX_TOTAL_BYTES:
            raise ValueError("Source inventory exceeds review planning budget")
        raw = path.read_bytes()
        total_bytes += len(raw)
        lines = raw.decode("utf-8-sig", errors="strict").splitlines()
        total_lines += len(lines)
        start, current_bytes = 0, 0
        for i, line in enumerate(lines):
            line_bytes = len(line.encode("utf-8")) + 1
            if line_bytes > MAX_RANGE_BYTES:
                if i > start:
                    ranges.append({"path": name, "start": start + 1, "end": i,
                                   "bytes": current_bytes})
                unassigned.append({"path": name, "start": i + 1, "end": i + 1,
                                   "reason": "oversized_line"})
                start, current_bytes = i + 1, 0
                continue
            if i > start and (i - start >= MAX_LINES
                              or current_bytes + line_bytes > MAX_RANGE_BYTES):
                ranges.append({"path": name, "start": start + 1, "end": i,
                               "bytes": current_bytes})
                start, current_bytes = i, 0
            current_bytes += line_bytes
        if start < len(lines):
            ranges.append({"path": name, "start": start + 1, "end": len(lines),
                           "bytes": current_bytes})
    batches, batch, batch_bytes = [], [], 0
    for item in ranges:
        if batch and (len(batch) >= MAX_RANGES
                      or batch_bytes + item["bytes"] > MAX_BATCH_BYTES):
            batches.append(batch)
            batch, batch_bytes = [], 0
        if item["bytes"] > MAX_RANGE_BYTES or item["bytes"] > MAX_BATCH_BYTES:
            raise ValueError("Oversized review range")
        batch.append(item)
        batch_bytes += item["bytes"]
    if batch:
        batches.append(batch)
    git(root, "diff", "--quiet", "HEAD", "--")
    return revision, eligible, total_lines, batches, dict(sorted(excluded.items())), unassigned


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command")
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        index = requested_batch(args.command)
        revision, files, lines, batches, excluded, unassigned = make_plan(args.root)
        if not 1 <= index <= len(batches):
            raise ValueError("Review batch out of range")
        selected = batches[index - 1]
        result = {"revision": revision, "batch": index,
                  "total_batches": len(batches), "files": len(files),
                  "lines": lines, "ranges": selected, "excluded": excluded,
                  "unassigned_ranges": unassigned,
                  "max_ranges": MAX_RANGES, "max_lines_per_range": MAX_LINES}
    except (ValueError, OSError, UnicodeError, subprocess.CalledProcessError):
        print("Review plan rejected: invalid command, source checkout or scope.", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
