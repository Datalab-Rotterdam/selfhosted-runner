"""Per-entry images and caches, the registry mirror and the disk check.

Run: python3 -m unittest discover tests  (needs pyyaml, like the coordinator)
"""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import coordinator as c  # noqa: E402

GiB = 2 ** 30


def ok(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class ParseTest(unittest.TestCase):
    def parse(self, cfg):
        with mock.patch.dict(c.os.environ, {"PAT": "x"}):
            return c.parse(cfg)

    def test_image_per_entry_then_defaults_then_top(self):
        fixed, _ = self.parse({
            "image": "top", "defaults": {"pat_env": "PAT"},
            "repos": [{"url": "https://github.com/o/a", "image": "own"}, {"url": "https://github.com/o/b"}],
        })
        self.assertEqual(fixed["runner-o-a-1"][0]["image"], "own")
        self.assertEqual(fixed["runner-o-b-1"][0]["image"], "top")
        fixed, _ = self.parse({"image": "top", "defaults": {"pat_env": "PAT", "image": "dflt"},
                               "repos": [{"url": "https://github.com/o/a"}]})
        self.assertEqual(fixed["runner-o-a-1"][0]["image"], "dflt")

    def test_cache_sets_entry_and_env(self):
        fixed, pools = self.parse({"defaults": {"pat_env": "PAT"}, "repos": [
            {"url": "https://github.com/o/a", "cache": True},
            {"url": "https://github.com/o/b"},
            {"url": "https://github.com/o", "cache": True, "autoscale": {"max": 2}, "watch_repos": ["a"]},
        ]})
        a = fixed["runner-o-a-1"][0]
        self.assertEqual(a["cache"], "runner-o-a")
        self.assertEqual(a["env"]["XDG_CACHE_HOME"], "/cache/xdg")
        self.assertEqual(a["env"]["RUNNER_TOOL_CACHE"], "/cache/toolcache")
        b = fixed["runner-o-b-1"][0]
        self.assertIsNone(b["cache"])
        self.assertNotIn("XDG_CACHE_HOME", b["env"])
        self.assertEqual(pools["o"]["base"]["cache"], "runner-o")

    def test_mirror_only_for_dind_and_can_be_turned_off(self):
        repos = [{"url": "https://github.com/o/a", "docker": "dind"}, {"url": "https://github.com/o/b"}]
        fixed, _ = self.parse({"defaults": {"pat_env": "PAT"}, "repos": repos})
        self.assertTrue(fixed["runner-o-a-1"][0]["mirror"])
        self.assertFalse(fixed["runner-o-b-1"][0]["mirror"])
        fixed, _ = self.parse({"registry_mirror": False, "defaults": {"pat_env": "PAT"}, "repos": repos})
        self.assertFalse(fixed["runner-o-a-1"][0]["mirror"])


class SizeTest(unittest.TestCase):
    def test_parse_size(self):
        self.assertEqual(c.parse_size("0B"), 0)
        self.assertEqual(c.parse_size("75.5MB"), 75.5e6)
        self.assertEqual(c.parse_size("1.2GB"), 1.2e9)
        self.assertEqual(c.parse_size("3kB"), 3000)
        self.assertEqual(c.parse_size("N/A"), 0)

    def test_parse_min_free(self):
        self.assertEqual(c.parse_min_free("10%")(1000), 100)
        self.assertEqual(c.parse_min_free("50g")(1), 50 * GiB)
        self.assertEqual(c.parse_min_free("500M")(1), 500 * 2 ** 20)
        self.assertEqual(c.parse_min_free("1234")(1), 1234)
        with self.assertRaises(ValueError):
            c.parse_min_free("lots")


class FakeDocker:
    """Volumes, a disk and a mirror; records every docker call."""

    def __init__(self, volumes=(), sizes=None, free=5 * GiB, total=100 * GiB, in_use=()):
        self.volumes = dict(volumes)  # name -> entry label
        self.sizes = sizes or {}
        self.free, self.total, self.in_use = free, total, set(in_use)
        self.calls = []

    def __call__(self, *args, check=True, env=None, data=None):
        self.calls.append(args)
        if args[:2] == ("volume", "ls"):
            return ok("".join(f"{n}\t{e}\n" for n, e in self.volumes.items()))
        if args[:2] == ("volume", "create"):
            self.volumes[args[-1]] = args[3].split("=", 1)[1]
            return ok(args[-1])
        if args[:2] == ("volume", "rm"):
            if args[2] in self.in_use:
                return ok(returncode=1, stderr="volume is in use")
            self.volumes.pop(args[2], None)
            self.free += self.sizes.pop(args[2], 0)
            return ok()
        if args[0] == "info":
            return ok("/var/lib/docker\n")
        if args[0] == "inspect":
            return ok("sha256:coordinator\n")
        if args[0] == "run" and "df" in args:
            return ok("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                      f"/dev/sda1 {self.total // 1024} 0 {self.free // 1024} 99% /docker-root\n")
        if args[:2] == ("system", "df"):
            return ok(json.dumps([{"Name": n, "Size": f"{s / 1e9}GB"} for n, s in self.sizes.items()]))
        if args[:2] == ("image", "prune"):
            return ok("Total reclaimed space: 0B\n")
        return ok()

    def did(self, *prefix):
        return [a for a in self.calls if a[:len(prefix)] == prefix]


class DiskTest(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(c, "log", lambda msg: None),
                  mock.patch.object(c.images, "remove_replaced", lambda: None)):
            p.start()
            self.addCleanup(p.stop)

    def check(self, fake, entries=("e",), mirror=True):
        disk = c.Disk()
        with mock.patch.object(c, "docker", fake):
            disk.check(set(entries), mirror)
        return disk

    def test_old_and_orphaned_cache_volumes_removed_current_kept(self):
        fake = FakeDocker({"e-cache-2": "e", "e-cache-1": "e", "gone-cache-1": "gone"}, free=50 * GiB)
        self.check(fake)
        self.assertEqual(set(fake.volumes), {"e-cache-2"})

    def test_volume_in_use_stays_until_free(self):
        fake = FakeDocker({"e-cache-1": "e", "e-cache-2": "e"}, in_use={"e-cache-1"}, free=50 * GiB)
        self.check(fake)
        self.assertIn("e-cache-1", fake.volumes)

    def test_plenty_of_space_touches_nothing(self):
        fake = FakeDocker({"e-cache-1": "e"}, sizes={c.MIRROR: 9 * GiB, "e-cache-1": 9 * GiB}, free=50 * GiB)
        disk = self.check(fake)
        self.assertFalse(fake.did("image", "prune"))
        self.assertFalse(fake.did("rm", "-f", c.MIRROR))
        self.assertFalse(disk.low or disk.critical)

    def test_low_space_empties_mirror_first(self):
        # 8 GiB free of 100, want 10: emptying the 3 GiB mirror is enough, the cache is kept
        fake = FakeDocker({"e-cache-1": "e"}, sizes={c.MIRROR: 3 * GiB, "e-cache-1": 20 * GiB}, free=8 * GiB)
        disk = self.check(fake)
        self.assertTrue(fake.did("image", "prune"))
        self.assertTrue(fake.did("rm", "-f", c.MIRROR))
        self.assertEqual(list(fake.volumes), ["e-cache-1"])
        self.assertFalse(disk.critical)

    def test_still_low_drops_the_biggest_cache(self):
        fake = FakeDocker({"a-cache-1": "a", "b-cache-1": "b"},
                          sizes={"a-cache-1": 2 * GiB, "b-cache-1": 20 * GiB}, free=4 * GiB, in_use={"b-cache-1"})
        disk = self.check(fake, entries=("a", "b"))
        new = [v for v in fake.volumes if v.startswith("b-cache-") and v != "b-cache-1"]
        self.assertEqual(len(new), 1, fake.volumes)  # b gets a fresh volume, the old one goes when unused
        self.assertIn("a-cache-1", fake.volumes)
        self.assertTrue(disk.critical)  # 4 GiB < half of 10: no new runners meanwhile
        with mock.patch.object(c, "docker", fake):
            self.assertEqual(c.cache_volume("b"), new[0])

    def test_unused_mirror_removed(self):
        fake = FakeDocker(free=50 * GiB)
        self.check(fake, entries=(), mirror=False)
        self.assertTrue(fake.did("rm", "-f", c.MIRROR))

    def test_critical_disk_blocks_starts(self):
        with mock.patch.object(c, "disk", SimpleNamespace(critical=True)), \
                mock.patch.object(c, "docker", mock.Mock(side_effect=AssertionError("no docker calls"))):
            self.assertFalse(c.start("r", {}, None))


class SidecarTest(unittest.TestCase):
    def test_dind_gets_mirror_and_cache(self):
        fake = FakeDocker()
        spec = {"mirror": True, "dind_dns": ["1.1.1.1"], "dind_image": "d"}
        with mock.patch.object(c, "docker", fake), mock.patch.object(c, "create_network", lambda *a: None), \
                mock.patch.object(c, "log", lambda msg: None):
            c.start_sidecar("r", spec, "dind-id", "e-cache-1")
        run = fake.did("run")[0]
        self.assertIn("e-cache-1:/cache", run)
        self.assertEqual(run[run.index("dind-id") + 1:],
                         ("--dns", "1.1.1.1", "--registry-mirror", "http://mirror:5000"))
        self.assertTrue(fake.did("network", "connect", "--alias", "mirror", "r-net", c.MIRROR))

    def test_drop_sidecar_detaches_mirror_before_removing_network(self):
        fake = FakeDocker()
        with mock.patch.object(c, "docker", fake):
            c.drop_sidecar("r")
        ops = [a[:2] for a in fake.calls]
        self.assertLess(ops.index(("network", "disconnect")), ops.index(("network", "rm")))


if __name__ == "__main__":
    unittest.main()
