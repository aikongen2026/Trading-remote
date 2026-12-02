import tempfile
import unittest
from pathlib import Path

from memory_runtime import MIB, export_memory_status, memory_snapshot


class MemoryRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.proc = self.root / "proc"
        self.cg = self.root / "cgroup"
        self.write(self.proc / "self/status", "VmRSS:\t102400 kB\nVmHWM:\t122880 kB\nRssAnon:\t92160 kB\nRssFile:\t10240 kB\n")

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(value), encoding="ascii")

    def snapshot(self):
        return memory_snapshot(proc_root=self.proc, cgroup_root=self.cg)

    def v2(self, current, limit, inactive, path=None):
        path = self.cg if path is None else path
        self.write(path / "memory.current", current)
        self.write(path / "memory.max", limit)
        self.write(path / "memory.stat", f"anon {100*MIB}\nfile {current-100*MIB}\ninactive_file {inactive}\nshmem 0\n")
        self.write(path / "memory.events", "low 0\nmax 4\noom 2\noom_kill 1\n")

    def test_v2_distinguishes_process_rss_cache_and_container_headroom(self):
        self.write(self.proc / "self/cgroup", "0::/\n")
        self.v2(500*MIB, 512*MIB, 180*MIB)
        data = self.snapshot()
        self.assertEqual(data["process_rss_bytes"], 100*MIB)
        self.assertEqual(data["process_peak_rss_bytes"], 120*MIB)
        self.assertEqual(data["process_anon_bytes"], 90*MIB)
        self.assertEqual(data["process_file_bytes"], 10*MIB)
        self.assertEqual(data["cgroup_current_bytes"], 500*MIB)
        self.assertEqual(data["cgroup_file_bytes"], 400*MIB)
        self.assertEqual(data["cgroup_working_set_bytes"], 320*MIB)
        self.assertEqual(data["cgroup_raw_headroom_bytes"], 12*MIB)
        self.assertEqual(data["oom_kills"], 1)
        guard = export_memory_status(snapshot=data, render=True)
        self.assertTrue(guard["allowed"])
        self.assertEqual(guard["headroom_bytes"], 192*MIB)

    def test_headroom_reserve_cannot_be_lowered_below_64_mib(self):
        data = {"cgroup_current_bytes": 449*MIB, "cgroup_limit_bytes": 512*MIB,
                "cgroup_inactive_file_bytes": 0}
        guard = export_memory_status(reserve_mb=1, snapshot=data, render=True)
        self.assertFalse(guard["allowed"])
        self.assertEqual(guard["error"], "MEMORY_HEADROOM_LOW")
        self.assertEqual(guard["reserve_bytes"], 64*MIB)
        data["cgroup_current_bytes"] = 448*MIB
        self.assertTrue(export_memory_status(snapshot=data, render=True)["allowed"])

    def test_missing_stat_uses_conservative_raw_usage(self):
        self.write(self.cg / "memory.current", 480*MIB)
        self.write(self.cg / "memory.max", 512*MIB)
        data = self.snapshot()
        self.assertIsNone(data["cgroup_inactive_file_bytes"])
        self.assertEqual(data["cgroup_working_set_bytes"], 480*MIB)
        self.assertFalse(export_memory_status(snapshot=data, render=True)["allowed"])

    def test_inherited_limit_accounts_for_constraining_ancestor(self):
        self.write(self.proc / "self/cgroup", "0::/service/app\n")
        self.v2(200*MIB, "max", 0, self.cg / "service/app")
        self.v2(480*MIB, 512*MIB, 0, self.cg / "service")
        data = self.snapshot()
        self.assertEqual(data["cgroup_current_bytes"], 480*MIB)
        self.assertEqual(data["cgroup_limit_bytes"], 512*MIB)
        self.assertFalse(export_memory_status(snapshot=data, render=True)["allowed"])

    def test_v1_hierarchical_cache_counters_and_limit(self):
        self.write(self.proc / "self/cgroup", "5:memory:/service\n")
        path = self.cg / "memory/service"
        self.write(path / "memory.usage_in_bytes", 500*MIB)
        self.write(path / "memory.limit_in_bytes", 512*MIB)
        self.write(path / "memory.stat", f"rss 20\ncache 30\ninactive_file 10\ntotal_rss {200*MIB}\ntotal_cache {300*MIB}\ntotal_inactive_file {100*MIB}\n")
        data = self.snapshot()
        self.assertEqual(data["cgroup_version"], 1)
        self.assertEqual(data["cgroup_anon_bytes"], 200*MIB)
        self.assertEqual(data["cgroup_working_set_bytes"], 400*MIB)
        self.assertTrue(export_memory_status(snapshot=data, render=True)["allowed"])

    def test_unknown_or_unlimited_blocks_only_render_optional_work(self):
        for limit in ("max", str((1 << 63)-4096), "invalid"):
            self.v2(200*MIB, limit, 0)
            data = self.snapshot()
            self.assertIsNone(data["cgroup_limit_bytes"])
            remote = export_memory_status(snapshot=data, render=True)
            self.assertFalse(remote["available"])
            self.assertFalse(remote["allowed"])
            self.assertEqual(remote["error"], "MEMORY_STATUS_UNAVAILABLE")
            local = export_memory_status(snapshot=data, render=False)
            self.assertFalse(local["available"])
            self.assertTrue(local["allowed"])

    def test_missing_linux_files_are_safe_and_honest(self):
        data = memory_snapshot(proc_root=self.root / "missing", cgroup_root=self.root / "absent")
        self.assertFalse(data["available"])
        self.assertIsNone(data["process_rss_bytes"])
        self.assertIsNone(data["cgroup_current_bytes"])
        self.assertTrue(export_memory_status(snapshot=data, render=False)["allowed"])
        self.assertFalse(export_memory_status(snapshot=data, render=True)["allowed"])


if __name__ == "__main__":
    unittest.main()
