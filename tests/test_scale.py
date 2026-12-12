"""Scale-down must never remove a runner GitHub has given a job.

Run: python3 -m unittest discover tests  (needs pyyaml, like the coordinator)
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import coordinator as c  # noqa: E402

IDLE_LOG = "2026-12-07 20:30:58Z: Listening for Jobs\n"
JOB_LOG = IDLE_LOG + "2026-12-07 20:31:02Z: Running job: changes\n"
DONE_LOG = JOB_LOG + "2026-12-07 20:31:09Z: Job changes completed with result: Succeeded\n"


class FakeGroup:
    """Runners API with runner list, runs and jobs; records DELETEs."""

    scope = "repos/o/r"

    def __init__(self, runners, runs=(), busy=()):
        self.list = [{"id": i + 1, "name": n, "busy": n in busy, "status": "online"} for i, n in enumerate(runners)]
        self.busy, self.online = set(busy), set(runners)
        self.labels, self.checked, self.next_spawn = {n: {"self-hosted"} for n in runners}, True, 0.0
        self.runs = {"queued": [], "in_progress": []}
        for status, jobs in runs:
            self.runs[status].append({"id": len(self.runs["queued"]) + len(self.runs["in_progress"]) + 1, "jobs": jobs})
        self.deleted = []

    def runners(self):
        return list(self.list)

    def pages(self, route, key, per_page=100):
        if key == "workflow_runs":
            return iter(self.runs[route.rsplit("=", 1)[1]])
        run_id = int(route.split("/runs/")[1].split("/")[0])
        return iter(next(r for rs in self.runs.values() for r in rs if r["id"] == run_id)["jobs"])

    def call(self, route, method="GET"):
        assert method == "DELETE"
        self.deleted.append(int(route.rsplit("/", 1)[1]))


def job(status, runner=None):
    return {"status": status, "runner_name": runner, "labels": ["self-hosted"]}


class ScaleTest(unittest.TestCase):
    def setUp(self):
        self.logs = {}
        self.removed = []
        patches = [
            mock.patch.object(c, "docker", self.fake_docker),
            mock.patch.object(c, "remove", lambda name, group=None: self.removed.append(name)),
            mock.patch.object(c, "start", mock.Mock(return_value=True)),
            mock.patch.object(c, "log", lambda msg: None),
            mock.patch.object(c, "SCALE_DOWN_DELAY", 0),  # the delay has its own tests (test_churn.py)
            mock.patch.dict(c.idle_since, clear=True),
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

    def test_assigned_runner_not_yet_busy_is_kept(self):
        # GitHub gave `a` a job: the job is no longer queued and the runner list doesn't show `a` busy yet
        g = FakeGroup(["a", "b"], runs=[("in_progress", [job("in_progress", "a")])])
        self.logs = {"a": IDLE_LOG, "b": IDLE_LOG}
        c.scale_pool("s", self.pool(g), {"a", "b"})
        self.assertEqual(self.removed, ["b"])
        self.assertEqual(g.deleted, [2])

    def test_assigned_but_not_started_job_counts(self):
        g = FakeGroup(["a"], runs=[("queued", [job("queued", "a")])])
        self.logs = {"a": IDLE_LOG}
        c.scale_pool("s", self.pool(g), {"a"})
        self.assertEqual(self.removed, [])
        self.assertEqual(g.deleted, [])

    def test_runner_whose_log_shows_a_job_is_kept(self):
        # the job API lags too: only the runner's log knows
        g = FakeGroup(["a", "b"])
        self.logs = {"a": JOB_LOG, "b": IDLE_LOG}
        c.scale_pool("s", self.pool(g), {"a", "b"})
        self.assertEqual(self.removed, ["b"])
        self.assertEqual(g.deleted, [2])

    def test_finished_job_and_unreadable_log(self):
        self.logs = {"done": DONE_LOG}
        self.assertFalse(c.running_job("done"))
        self.assertTrue(c.running_job("gone"))

    def test_idle_surplus_removed_queued_jobs_kept(self):
        g = FakeGroup(["a", "b", "c"], runs=[("queued", [job("queued")])])
        self.logs = {n: IDLE_LOG for n in "abc"}
        c.scale_pool("s", self.pool(g), {"a", "b", "c"})
        self.assertEqual(len(self.removed), 2)

    def test_no_scale_down_after_cut_short_scan(self):
        # the queue fills max: the scan stops early and may have missed assignments
        g = FakeGroup(["a", "b", "c"], runs=[("queued", [job("queued"), job("queued")])])
        self.logs = {n: IDLE_LOG for n in "abc"}
        c.scale_pool("s", self.pool(g, max_=2), {"a", "b", "c"})
        self.assertEqual(self.removed, [])

    def test_image_update_skips_assigned_runner(self):
        g = FakeGroup(["p-a"])
        pool = {**self.pool(g), "assigned": {"p-a"}}
        info = {"hash": c.spec_hash({}), "pool": "s", "state": "running", "status": "Up", "images": "old"}
        with mock.patch.object(c, "existing", return_value={"p-a": info}), \
                mock.patch.object(c, "sidecars", return_value={}), \
                mock.patch.object(c.images, "resolve", return_value=(None, None, "new"), create=True), \
                mock.patch.object(c, "registered", {"p-a"}):
            g.refresh = lambda: False
            g.ready = True
            c.reconcile({}, {"s": pool})
            self.assertEqual(self.removed, [])
            pool["assigned"] = set()
            self.logs = {"p-a": IDLE_LOG}
            c.reconcile({}, {"s": pool})
            self.assertEqual(self.removed, ["p-a"])
            self.assertEqual(g.deleted, [1])


if __name__ == "__main__":
    unittest.main()
