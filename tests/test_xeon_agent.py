"""Tests for agent/xeon_agent.py. Standard library only:  python3 -m unittest -v"""

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
import xeon_agent as xa  # noqa: E402


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


STAT_A = """cpu  100 0 100 800 0 0 0 0 0 0
cpu0 50 0 50 400 0 0 0 0 0 0
cpu1 50 0 50 400 0 0 0 0 0 0
intr 12345
ctxt 999
"""
STAT_B = """cpu  250 0 150 1000 0 0 0 0 0 0
cpu0 150 0 50 400 0 0 0 0 0 0
cpu1 50 0 100 600 0 0 0 0 0 0
"""


class StatTests(unittest.TestCase):
    def test_parse_stat_busy_and_total(self):
        s = xa.parse_stat(STAT_A)
        self.assertEqual(s["cpu"], (200, 1000))
        self.assertEqual(s[0], (100, 500))
        self.assertNotIn("intr", s)

    def test_iowait_counts_as_idle(self):
        s = xa.parse_stat("cpu0 10 0 10 70 10 0 0 0\n")
        self.assertEqual(s[0], (20, 100))

    def test_delta_percentages(self):
        a, b = xa.parse_stat(STAT_A), xa.parse_stat(STAT_B)
        self.assertEqual(xa.stat_delta_pct(a["cpu"], b["cpu"]), 50.0)  # 200 busy / 400 total
        self.assertEqual(xa.stat_delta_pct(a[0], b[0]), 100.0)
        self.assertEqual(xa.stat_delta_pct(a[1], b[1]), 20.0)
        self.assertEqual(xa.stat_delta_pct(None, b[1]), 0.0)

    def test_cpulist(self):
        self.assertEqual(xa.parse_cpulist("0-3,8,10-11\n"), [0, 1, 2, 3, 8, 10, 11])
        self.assertEqual(xa.parse_cpulist(""), [])
        self.assertEqual(xa.parse_cpulist("\n"), [])


class MeminfoTests(unittest.TestCase):
    def test_proc_meminfo(self):
        m = xa.parse_meminfo("MemTotal:       65536 kB\nMemAvailable:   32768 kB\nHugePages_Total:       0\n")
        self.assertEqual(m["MemTotal"], 65536 * 1024)
        self.assertEqual(m["MemAvailable"], 32768 * 1024)
        self.assertEqual(m["HugePages_Total"], 0)

    def test_node_meminfo_prefix(self):
        m = xa.parse_meminfo("Node 2 MemTotal:  1000 kB\nNode 2 MemFree:  250 kB\nNode 2 MemUsed:  750 kB\n")
        self.assertEqual(m, {"MemTotal": 1024000, "MemFree": 256000, "MemUsed": 768000})


DISKSTATS = """   7       0 loop0 10 0 80 0 0 0 0 0 0 5 0 0 0 0 0 0 0
 259       0 nvme0n1 1000 0 2048 10 500 0 4096 20 0 300 30 0 0 0 0 0 0
 259       1 nvme0n1p1 900 0 2000 10 400 0 4000 20 0 290 30 0 0 0 0 0 0
   8       0 sda 1 2 3
 253       0 dm-0 1 0 8 0 1 0 8 0 0 1 0 0 0 0 0 0 0
"""


class DiskTests(unittest.TestCase):
    def test_parse_diskstats(self):
        d = xa.parse_diskstats(DISKSTATS)
        self.assertEqual(d["nvme0n1"], (2048, 4096, 300))
        self.assertNotIn("sda", d)  # truncated line ignored

    def test_whole_disk_filter_uses_sys_block(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("nvme0n1", "loop0", "dm-0", "zram0"):
                os.makedirs(os.path.join(root, "block", name))
            sys_block = os.path.join(root, "block")
            self.assertTrue(xa.is_whole_disk("nvme0n1", sys_block))
            self.assertFalse(xa.is_whole_disk("nvme0n1p1", sys_block))
            for name in ("loop0", "dm-0", "zram0", "ram0"):
                self.assertFalse(xa.is_whole_disk(name, sys_block))

    def test_whole_disk_guess_without_sysfs(self):
        missing = "/nonexistent/block"
        self.assertTrue(xa.is_whole_disk("sda", missing))
        self.assertFalse(xa.is_whole_disk("sda1", missing))
        self.assertTrue(xa.is_whole_disk("nvme0n1", missing))
        self.assertFalse(xa.is_whole_disk("nvme0n1p2", missing))

    def test_disk_rates_from_two_samples(self):
        with tempfile.TemporaryDirectory() as root:
            proc, sysr = os.path.join(root, "proc"), os.path.join(root, "sys")
            os.makedirs(os.path.join(sysr, "block", "nvme0n1", "device"))
            write(sysr, "block/nvme0n1/device/model", "Samsung SSD 980 PRO 1TB   \n")
            write(proc, "diskstats", " 259 0 nvme0n1 0 0 0 0 0 0 0 0 0 0 0\n")
            with mock.patch.object(xa, "PROC", proc), mock.patch.object(xa, "SYS", sysr), \
                    mock.patch.object(xa.time, "monotonic", side_effect=[100.0, 102.0]):
                s = xa.Sampler()
                s.sample()
                write(proc, "diskstats", " 259 0 nvme0n1 0 0 4000 0 0 0 2000 0 0 1000 0\n")
                disk = s.sample()["disks"][0]
        self.assertEqual(disk["name"], "nvme0n1")
        self.assertEqual(disk["model"], "Samsung SSD 980 PRO 1TB")
        self.assertEqual(disk["read_bps"], 4000 * 512 / 2)
        self.assertEqual(disk["write_bps"], 2000 * 512 / 2)
        self.assertEqual(disk["busy_pct"], 50.0)


NET_DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 264051999  273254    0    0    0     0          0         0 264051999  273254    0    0    0     0       0          0
  eth0:1858381675 2032324    0    0    0     0          0     25983 419378758  757564    0    0    0     0       0          0
tailscale0: 2099465   14495    0    0    0     0          0         0  1070601   14699    0    0    0     0       0          0
"""


class NetTests(unittest.TestCase):
    def test_parse_net_dev(self):
        n = xa.parse_net_dev(NET_DEV)
        self.assertEqual(n["eth0"], (1858381675, 419378758))
        self.assertEqual(n["tailscale0"], (2099465, 1070601))
        self.assertIn("lo", n)
        self.assertEqual(len(n), 3)

    def test_iface_up(self):
        with tempfile.TemporaryDirectory() as root:
            write(root, "class/net/eth0/operstate", "up\n")
            write(root, "class/net/eth1/operstate", "down\n")
            write(root, "class/net/tailscale0/operstate", "unknown\n")
            write(root, "class/net/tailscale0/carrier", "1\n")
            with mock.patch.object(xa, "SYS", root):
                self.assertTrue(xa.iface_up("eth0"))
                self.assertFalse(xa.iface_up("eth1"))
                self.assertTrue(xa.iface_up("tailscale0"))
                self.assertFalse(xa.iface_up("missing0"))


MOUNTS = """sysfs /sys sysfs rw,nosuid 0 0
proc /proc proc rw 0 0
/dev/nvme0n1p2 / ext4 rw,relatime 0 0
/dev/nvme0n1p1 /boot/efi vfat rw 0 0
tmpfs /run tmpfs rw 0 0
/dev/nvme0n1p2 /var/lib/docker ext4 rw 0 0
/dev/loop3 /snap/core22/1380 squashfs ro 0 0
/dev/sdb1 /mnt/my\\040data xfs rw 0 0
C:\\134 /mnt/c 9p rw 0 0
tank/home /tank zfs rw 0 0
"""


class MountTests(unittest.TestCase):
    def test_filters_pseudo_snaps_and_duplicates(self):
        got = xa.parse_mounts(MOUNTS)
        self.assertEqual(got, [
            ("/dev/nvme0n1p2", "/", "ext4"),
            ("/dev/nvme0n1p1", "/boot/efi", "vfat"),
            ("/dev/sdb1", "/mnt/my data", "xfs"),
            ("tank/home", "/tank", "zfs"),
        ])


class ProcTests(unittest.TestCase):
    def test_parse_pid_stat_with_tricky_comm(self):
        fields = ["S"] + ["0"] * 10 + ["150", "50"] + ["0"] * 4 + ["8", "0", "12345"] + ["0"] * 20
        text = "4242 (my (weird) proc) " + " ".join(fields) + "\n"
        self.assertEqual(xa.parse_pid_stat(text), ("my (weird) proc", 200, 8, 12345))
        self.assertIsNone(xa.parse_pid_stat(""))
        self.assertIsNone(xa.parse_pid_stat("1 (x) S 1 2"))

    def test_top_procs_from_fake_proc(self):
        def stat(pid, comm, ticks, threads):
            f = ["S"] + ["0"] * 10 + [str(ticks), "0"] + ["0"] * 4 + [str(threads), "0", "77"] + ["0"] * 20
            return f"{pid} ({comm}) " + " ".join(f) + "\n"

        with tempfile.TemporaryDirectory() as proc:
            write(proc, "1/stat", stat(1, "init", 100, 1))
            write(proc, "1/statm", "1000 250 0 0 0 0 0\n")
            write(proc, "1/status", "Name:\tinit\nUid:\t0\t0\t0\t0\n")
            write(proc, "50/stat", stat(50, "stress", 0, 4))
            write(proc, "50/statm", "1000 100 0 0 0 0 0\n")
            write(proc, "50/status", "Name:\tstress\nUid:\t4000000\t0\t0\t0\n")
            write(proc, "60/stat", stat(60, "gone", 0, 1))  # exits: no statm/status
            with mock.patch.object(xa, "PROC", proc):
                before = xa.scan_procs()
                write(proc, "50/stat", stat(50, "stress", 2 * xa.CLK_TCK * 3, 4))
                after = xa.scan_procs()
                rows = xa.Sampler._procs(after, before, 2.0)
        self.assertEqual([r["pid"] for r in rows], [50, 1])
        self.assertEqual(rows[0]["cpu_pct"], 300.0)  # 3 cores busy, like top
        self.assertEqual(rows[0]["threads"], 4)
        self.assertEqual(rows[0]["user"], "4000000")  # unknown uid falls back to the number
        self.assertEqual(rows[0]["mem_bytes"], 100 * xa.PAGE)
        self.assertEqual(rows[1]["user"], "root")

    def test_process_groups_cover_every_process(self):
        def stat(pid, comm, ticks, threads):
            f = ["S"] + ["0"] * 10 + [str(ticks), "0"] + ["0"] * 4 + [str(threads), "0", "77"] + ["0"] * 20
            return f"{pid} ({comm}) " + " ".join(f) + "\n"

        with tempfile.TemporaryDirectory() as proc:
            for pid in (10, 11, 12):
                write(proc, f"{pid}/stat", stat(pid, "stress-ng-cpu", 0, 1))
                write(proc, f"{pid}/statm", "1000 10 0 0 0 0 0\n")
                write(proc, f"{pid}/status", "Uid:\t4000000\t0\t0\t0\n")
            write(proc, "20/stat", stat(20, "sshd", 0, 2))
            write(proc, "20/statm", "1000 500 0 0 0 0 0\n")
            write(proc, "20/status", "Uid:\t0\t0\t0\t0\n")
            with mock.patch.object(xa, "PROC", proc):
                before = xa.scan_procs()
                for pid in (10, 11, 12):
                    write(proc, f"{pid}/stat", stat(pid, "stress-ng-cpu", 2 * xa.CLK_TCK, 1))
                after = xa.scan_procs()
                groups = xa.Sampler._proc_groups(after, before, 2.0)
                totals = xa.proc_totals(after)
        self.assertEqual([g["name"] for g in groups], ["stress-ng-cpu", "sshd"])
        self.assertEqual(groups[0]["count"], 3)
        self.assertEqual(groups[0]["cpu_pct"], 300.0)
        self.assertEqual(groups[0]["mem_bytes"], 30 * xa.PAGE)
        self.assertEqual(groups[0]["users"], ["4000000"])
        self.assertEqual(groups[1]["users"], ["root"])
        self.assertEqual(groups[1]["threads"], 2)
        self.assertEqual(totals, {"processes": 4, "threads": 5})


class TopologyTests(unittest.TestCase):
    def make_sys(self, root):
        # 2 sockets x 2 cores x 2 threads; cpus 0-3 on package 0, 4-7 on package 1
        for cpu in range(8):
            base = f"devices/system/cpu/cpu{cpu}"
            write(root, f"{base}/topology/physical_package_id", f"{cpu // 4}\n")
            write(root, f"{base}/topology/core_id", f"{(cpu // 2) % 2}\n")
            write(root, f"{base}/cpufreq/scaling_cur_freq", f"{(2000 + cpu * 100) * 1000}\n")
        write(root, "devices/system/node/node0/cpulist", "0-3\n")
        write(root, "devices/system/node/node0/meminfo", "Node 0 MemTotal: 1000 kB\nNode 0 MemFree: 400 kB\n")
        write(root, "devices/system/node/node1/cpulist", "4-7\n")
        write(root, "devices/system/node/node1/meminfo", "Node 1 MemTotal: 1000 kB\nNode 1 MemFree: 1000 kB\n")
        write(root, "devices/system/node/node2/cpulist", "\n")
        write(root, "devices/system/node/node2/meminfo", "Node 2 MemTotal: 4000 kB\nNode 2 MemUsed: 1000 kB\n")

    def test_sockets_and_numa(self):
        stat_a = "".join(f"cpu{c} 0 0 0 100 0 0 0 0\n" for c in range(8))
        stat_b = "".join(f"cpu{c} {50 if c < 4 else 0} 0 0 {150 if c < 4 else 200} 0 0 0 0\n"
                         for c in range(8))
        with tempfile.TemporaryDirectory() as root:
            self.make_sys(root)
            with mock.patch.object(xa, "SYS", root), mock.patch.object(xa, "PROC", root):
                cpu = xa.Sampler()._cpu(xa.parse_stat(stat_b), xa.parse_stat(stat_a))
                nodes = xa.numa_nodes()
        s0, s1 = cpu["sockets"]
        self.assertEqual((s0["id"], s0["cpus"], s0["cores"], s0["threads"]), (0, [0, 1, 2, 3], 2, 4))
        self.assertEqual((s1["id"], s1["cpus"]), (1, [4, 5, 6, 7]))
        self.assertEqual(s0["pct"], 50.0)
        self.assertEqual(s1["pct"], 0.0)
        self.assertEqual(s0["mhz_avg"], 2150.0)
        self.assertEqual(cpu["per_cpu_pct"], [50.0] * 4 + [0.0] * 4)
        self.assertEqual([(n["id"], n["kind"]) for n in nodes], [(0, "dram"), (1, "dram"), (2, "pmem")])
        self.assertEqual(nodes[0]["used_bytes"], 600 * 1024)
        self.assertEqual(nodes[2]["used_bytes"], 1000 * 1024)
        self.assertEqual(nodes[2]["cpus"], [])

    def test_missing_sysfs_falls_back_to_one_socket(self):
        with tempfile.TemporaryDirectory() as root:
            write(root, "cpuinfo", "processor\t: 0\ncpu MHz\t\t: 2100.5\nmodel name\t: Test CPU\n"
                                   "processor\t: 1\ncpu MHz\t\t: 1900.5\n")
            with mock.patch.object(xa, "SYS", root), mock.patch.object(xa, "PROC", root):
                cpu = xa.Sampler()._cpu(xa.parse_stat("cpu0 1 0 0 1\ncpu1 1 0 0 1\n"), {})
                self.assertEqual(xa.numa_nodes(), [])
        self.assertEqual(len(cpu["sockets"]), 1)
        self.assertEqual(cpu["sockets"][0]["cpus"], [0, 1])
        self.assertEqual(cpu["sockets"][0]["mhz_avg"], 2000.5)
        self.assertEqual(cpu["model"], "Test CPU")

    def test_empty_proc_does_not_crash(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(xa, "SYS", root), mock.patch.object(xa, "PROC", root), \
                    mock.patch.object(xa, "ETC", root):
                snap = xa.Sampler().sample()
        self.assertEqual(snap["cpu"]["per_cpu_pct"], [])
        self.assertEqual(snap["disks"], [])
        self.assertEqual(snap["memory"]["nodes"], [])
        self.assertIsNone(snap["os"])


class HostHeaderTests(unittest.TestCase):
    allowed = xa.normalize_hosts(["Xeon.Tail1234.ts.net."])

    def test_accepts(self):
        for h in ("127.0.0.1", "localhost:8766", "[::1]:8766", "LOCALHOST.",
                  "xeon.tail1234.ts.net", "XEON.tail1234.ts.net.:443"):
            self.assertTrue(xa.host_allowed(h, self.allowed), h)

    def test_rejects(self):
        for h in (None, "", "evil.com", "127.0.0.1:abc", "[::1]x", "xeon.evil.com",
                  "localhost.evil.com"):
            self.assertFalse(xa.host_allowed(h, self.allowed), h)


KEYS = {"ts", "hostname", "os", "kernel", "uptime_s", "load", "cpu", "memory", "disks",
        "filesystems", "net", "procs", "proc_groups", "proc_totals", "gpus"}


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sampler = xa.Sampler()
        cls.sampler.sample()
        cls.sampler.sample()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), xa.make_handler(cls.sampler, xa.normalize_hosts([])))
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def test_api_host_contract(self):
        status, body = self.get("/api/host?x=1")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(set(d), KEYS)
        self.assertEqual(set(d["cpu"]), {"total_pct", "per_cpu_pct", "sockets", "model"})
        self.assertEqual(set(d["memory"]), {"total_bytes", "used_bytes", "available_bytes", "cached_bytes",
                                            "swap_total_bytes", "swap_used_bytes", "nodes"})
        self.assertGreater(len(d["cpu"]["per_cpu_pct"]), 0)
        self.assertGreater(d["memory"]["total_bytes"], 0)
        self.assertEqual(len(d["load"]), 3)
        for s in d["cpu"]["sockets"]:
            self.assertEqual(set(s), {"id", "pct", "cpus", "cores", "threads", "mhz_avg"})
        for p in d["procs"]:
            self.assertEqual(set(p), {"pid", "name", "user", "cpu_pct", "mem_bytes", "threads"})
        self.assertLessEqual(len(d["procs"]), xa.TOP_PROCS)
        for g in d["proc_groups"]:
            self.assertEqual(set(g), {"name", "count", "cpu_pct", "mem_bytes", "threads", "users"})
        self.assertGreater(d["proc_totals"]["processes"], 0)
        for n in d["net"]:
            self.assertNotEqual(n["iface"], "lo")

    def test_bad_host_forbidden(self):
        status, _ = self.get("/api/host", host="evil.example")
        self.assertEqual(status, 403)

    def test_other_paths_404(self):
        self.assertEqual(self.get("/")[0], 404)
        self.assertEqual(self.get("/api/state")[0], 404)


if __name__ == "__main__":
    unittest.main()
