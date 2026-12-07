# Training memory admission: targeted history page-cache recovery

The training worker keeps the existing minimum 192 MiB working-set headroom and 128 MiB raw container headroom. A full file cache can prevent optional training even when working-set admission passes. The worker may now issue up to two best-effort Linux POSIX_FADV_DONTNEED requests per training attempt, under its existing heavy-work lock, only when measured inactive file cache is sufficient and the existing raw reserve is not met. Recheck both guards after every request. An unsuccessful hint, unsupported platform, unavailable memory accounting or genuinely insufficient working-set headroom must defer training.

The advice is limited to the middle, page-aligned region of named local history database files (learning, runtime audit, research archive); preserve 16 MiB at both ends, skip small/non-regular files and symlinks. Do not touch WAL/SHM, broker execution state, change kernel limits, force a checkpoint, delete files, move live SQLite, or run global cache drops. DONTNEED is advisory and the kernel may not reclaim pages; it can also incur later read I/O. Do not represent advised bytes as freed memory.

Log AI_TRAINING_CACHE_ADVICE with raw/working-set and cache counters before/after, advice call count and duration. Compare training state, successful usable model publication, OOM counters and trading-loop latency with a comparable workload. No change to training features, data selection, risk, order authority, V7 holdout protocol or subscription. No additional scheduler. Existing twice-daily allocator maintenance remains unchanged.

Reference: https://man7.org/linux/man-pages/man2/posix_fadvise.2.html ; https://docs.kernel.org/admin-guide/cgroup-v2.html .
