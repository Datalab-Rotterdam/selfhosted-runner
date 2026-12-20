import tempfile
import unittest
from pathlib import Path
from unittest import mock

import coordinator as c
from test_scale import FakeGroup, job


class DrainTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.marker = directory / ".runner-drain"
        self.marker.touch()
        self.config = directory / "runners.yaml"
        self.config.write_text("repos: []\n")
        self.containers, self.local_jobs, self.idle = {}, set(), {}
        self.enterContext(mock.patch.multiple(c, CONFIG=self.config, DRAIN_REQUEST=self.marker,
                                              RECONCILE_LOCK=directory / "coordinator.lock"))
        self.enterContext(mock.patch.object(c, "existing", self.containers.copy))
        self.enterContext(mock.patch.object(c, "sidecars", return_value={}))
        self.enterContext(mock.patch.object(c, "running_job", self.local_jobs.__contains__))
        self.enterContext(mock.patch.object(c, "remove", side_effect=self.remove))
        self.enterContext(mock.patch.dict(c.started_at, clear=True))
        self.logs = self.enterContext(mock.patch.object(c, "log"))
        self.now = self.enterContext(mock.patch.object(c.time, "time", return_value=1000))

    def remove(self, name, group=None):
        del self.containers[name]

    def add_runner(self, name, pool="", state="running"):
        self.containers[name] = {"pool": pool, "state": state}

    def next_observation(self):
        self.now.return_value += c.SCALE_INTERVAL

    def test_in_flight_reconcile_cannot_start_another_runner(self):
        group = mock.Mock()
        with mock.patch.object(c, "docker") as docker:
            self.assertFalse(c.start("new", {}, group))
        group.registration_token.assert_not_called()
        docker.assert_not_called()

    def test_idle_runner_is_retired_and_busy_runners_finish(self):
        group = FakeGroup(["idle", "busy", "local"], busy={"busy"})
        for name in ("idle", "busy", "local"):
            self.add_runner(name)
        self.local_jobs.add("local")
        fixed = {name: ({}, group) for name in self.containers}

        c.drain(fixed, {}, self.idle)
        self.assertEqual(group.deleted, [])
        self.next_observation()
        c.drain(fixed, {}, self.idle)
        self.assertEqual(set(self.containers), {"busy", "local"})
        self.assertEqual(group.deleted, [1])

        group.list[1]["busy"] = False
        self.local_jobs.clear()
        c.drain(fixed, {}, self.idle)
        self.next_observation()
        c.drain(fixed, {}, self.idle)
        self.assertEqual(self.containers, {})
        self.assertEqual(group.deleted, [1, 2, 3])

    def test_autoscale_checks_assignments_even_with_a_backlog(self):
        group = FakeGroup(["assigned", "idle"], runs=[
            ("queued", [job("queued")] * 10), ("in_progress", [job("in_progress", "assigned")]),
        ])
        self.add_runner("assigned", pool="repo")
        self.add_runner("idle", pool="repo")
        pools = {"repo": {"group": group, "watch": ["o/r"], "max": 1}}

        c.drain({}, pools, self.idle)
        self.next_observation()
        c.drain({}, pools, self.idle)

        self.assertEqual(set(self.containers), {"assigned"})
        self.assertEqual(group.deleted, [2])

    def test_api_failure_keeps_runner(self):
        group = FakeGroup(["idle"])
        group.url = "https://github.com/o/r"
        self.add_runner("idle")
        fixed = {"idle": ({}, group)}
        c.drain(fixed, {}, self.idle)
        self.next_observation()
        with mock.patch.object(group, "runners", side_effect=OSError("API unavailable")):
            c.drain(fixed, {}, self.idle)
        self.assertEqual(set(self.containers), {"idle"})
        self.assertEqual(self.idle, {})

    def test_wait_reports_completion_only_after_sidecars_are_gone(self):
        self.add_runner("busy")

        def finish_one_container(_):
            self.containers.clear()

        with mock.patch.object(c, "sidecars", side_effect=[{"busy": "busy-dind"}, {"busy": "busy-dind"}, {}]), \
                mock.patch.object(c.time, "sleep", side_effect=finish_one_container) as sleep:
            c.wait_for_drain()
        self.assertEqual(sleep.call_count, 2)
        self.assertIn("Drain complete", self.logs.call_args.args[0])

    def test_wait_exits_if_drain_is_cancelled(self):
        self.add_runner("busy")
        with mock.patch.object(c.time, "sleep", side_effect=lambda _: self.marker.unlink()):
            with self.assertRaisesRegex(SystemExit, "Drain is inactive"):
                c.wait_for_drain()

    def test_main_drains_then_resumes_normal_reconciliation(self):
        operations = mock.Mock()

        def next_iteration(_):
            if self.marker.exists():
                self.marker.unlink()
            else:
                raise SystemExit

        with mock.patch.multiple(c, drain=operations.drain, reconcile=operations.reconcile, PULL_INTERVAL=0), \
                mock.patch.object(c.signal, "signal"), mock.patch.object(c.time, "sleep", next_iteration):
            with self.assertRaises(SystemExit):
                c.main()
        self.assertEqual(operations.mock_calls, [mock.call.drain({}, {}, {}), mock.call.reconcile({}, {})])


if __name__ == "__main__":
    unittest.main()
