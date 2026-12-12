"""Runner removals that can race GitHub handing the runner a job: kept as rare as they can be.

Run: python3 -m unittest discover tests  (needs pyyaml, like the coordinator)
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import coordinator as c  # noqa: E402
from test_scale import IDLE_LOG, JOB_LOG, FakeGroup, job  # noqa: E402


class ChurnTest(unittest.TestCase):
    def setUp(self):
        self.logs, self.removed, self.started = {}, [], []
        self.now = 1000.0
        patches = [
            mock.patch.object(c, "docker", self.fake_docker),
            mock.patch.object(c, "remove", lambda name, group=None: self.removed.append(name)),
            mock.patch.object(c, "start", lambda name, spec, group, pool="": self.started.append(name) or True),
            mock.patch.object(c, "log", lambda msg: None),
            mock.patch.object(c.time, "time", lambda: self.now),
            mock.patch.object(c, "SCALE_DOWN_DELAY", 300),
            mock.patch.dict(c.idle_since, clear=True),
            mock.patch.object(c, "noted", set()),
            mock.patch.object(c, "registered", set()),
            mock.patch.object(c, "started_at", {}),
            mock.patch.object(c.disk, "check", lambda entries, mirror: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_docker(self, *args, check=True, **kw):
        assert args[0] == "logs", args
        name = args[-1]
        return SimpleNamespace(returncode=0 if name in self.logs else 1, stdout=self.logs.get(name, ""), stderr="")

    def pool(self, group, max_=5):
        return {"group": group, "watch": ["o/r"], "min": 0, "max": max_, "prefix": "p", "base": {}}

    # scale-down delay

    def test_surplus_runner_removed_only_after_the_delay(self):
        g = FakeGroup(["a"])
        self.logs = {"a": IDLE_LOG}
        c.scale_pool("s", self.pool(g), {"a"})
        self.assertEqual(self.removed, [])
        self.now += 299
        c.scale_pool("s", self.pool(g), {"a"})
        self.assertEqual(self.removed, [])
        self.now += 1
        c.scale_pool("s", self.pool(g), {"a"})
        self.assertEqual(self.removed, ["a"])

    def test_a_job_resets_the_delay(self):
        g = FakeGroup(["a"])
        self.logs = {"a": IDLE_LOG}
        c.scale_pool("s", self.pool(g), {"a"})
        self.now += 200
        g.runs["in_progress"].append({"id": 9, "jobs": [job("in_progress", "a")]})
        c.scale_pool("s", self.pool(g), {"a"})  # GitHub gave it a job
        g.runs["in_progress"].clear()
        self.now += 200
        c.scale_pool("s", self.pool(g), {"a"})
        self.assertEqual(self.removed, [])

    # other coordinators' idle runners

    def test_idle_runners_of_another_coordinator_take_queued_jobs(self):
        g = FakeGroup(["p-a", "other-1", "other-2"], runs=[("queued", [job("queued")] * 3)], busy={"p-a"})
        for n in g.labels:
            g.labels[n] = {"self-hosted", "linux", "x64", "docker"}
        c.scale_pool("s", self.pool(g), {"p-a"})
        self.assertEqual(len(self.started), 1)  # 3 queued, 2 taken by the other coordinator's idle runners

    def test_runners_without_our_labels_do_not_count(self):
        g = FakeGroup(["p-a", "gpu-1"], runs=[("queued", [job("queued")])], busy={"p-a"})
        g.labels = {"p-a": {"self-hosted", "linux", "docker"}, "gpu-1": {"self-hosted", "linux", "gpu"}}
        c.scale_pool("s", self.pool(g), {"p-a"})
        self.assertEqual(len(self.started), 1)

    # settings changes

    def reconcile_one(self, info, group, fixed_spec):
        with mock.patch.object(c, "existing", return_value={"r-1": info}), \
                mock.patch.object(c, "sidecars", return_value={}), \
                mock.patch.object(c, "check_registration", lambda name, group: None):
            group.refresh = lambda: False
            group.ready = False  # no starts
            c.reconcile({"r-1": (fixed_spec, group)}, {})

    def test_settings_change_waits_for_the_job(self):
        g = FakeGroup(["r-1"], busy={"r-1"})
        self.logs = {"r-1": JOB_LOG}
        info = {"hash": "old", "pool": "", "state": "running", "status": "Up", "images": ""}
        self.reconcile_one(info, g, {"new": 1})
        self.assertEqual(self.removed, [])
        self.assertEqual(g.deleted, [])
        # job done, runner idle: now it is replaced
        g.busy, g.list[0]["busy"] = set(), False
        self.logs = {"r-1": JOB_LOG + "2026-12-07 20:31:09Z: Job x completed with result: Succeeded\n"}
        self.reconcile_one(info, g, {"new": 1})
        self.assertEqual(self.removed, ["r-1"])
        self.assertEqual(g.deleted, [1])

    def test_settings_change_removes_a_runner_that_never_came_online(self):
        g = FakeGroup([])
        info = {"hash": "old", "pool": "", "state": "running", "status": "Up", "images": ""}
        c.started_at["r-1"] = self.now - c.REGISTER_TIMEOUT - 1
        self.logs = {"r-1": ""}
        self.reconcile_one(info, g, {"new": 1})
        self.assertEqual(self.removed, ["r-1"])

    def test_settings_change_after_restart_keeps_runner_until_the_list_was_read(self):
        g = FakeGroup([])
        g.checked = False  # coordinator just restarted, GitHub not asked yet
        info = {"hash": "old", "pool": "", "state": "running", "status": "Up", "images": ""}
        self.logs = {"r-1": IDLE_LOG}
        self.reconcile_one(info, g, {"new": 1})
        self.assertEqual(self.removed, [])

    def test_runner_dropped_from_config_finishes_its_job(self):
        info = {"hash": "h", "pool": "", "state": "running", "status": "Up", "images": ""}
        self.logs = {"r-1": JOB_LOG}
        with mock.patch.object(c, "existing", return_value={"r-1": info}), \
                mock.patch.object(c, "sidecars", return_value={}):
            c.reconcile({}, {})
            self.assertEqual(self.removed, [])
            self.logs = {"r-1": IDLE_LOG}
            c.reconcile({}, {})
            self.assertEqual(self.removed, ["r-1"])


if __name__ == "__main__":
    unittest.main()
