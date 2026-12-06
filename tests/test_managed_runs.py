"""Regression checks for the host-run state machine without a user manager."""
import fcntl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import managed_runs as managed


class ManagedRunsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"
        self.enterContext(patch.object(managed, "STATE", self.state))
        self.spawn = self.enterContext(patch.object(managed.subprocess, "run"))

    def test_read_only_listing_does_not_create_state(self):
        with managed.database(readonly=True) as db:
            self.assertIsNone(db)
        self.assertFalse(self.state.exists())

    def test_scheduled_coordinator_rejoins_a_pending_slot(self):
        with managed.database() as db:
            first = managed.launch(db, slot="daily")
            self.assertEqual(managed.launch(db, slot="daily")["id"], first["id"])
            self.assertNotEqual(managed.launch(db, slot="weekly")["id"], first["id"])
        self.assertEqual(self.spawn.call_count, 2)

    def test_stop_retry_cannot_rebind_to_a_different_run(self):
        with managed.database() as db:
            first = managed.launch(db, slot="daily")["id"]
            second = managed.launch(db, slot="weekly")["id"]
            self.assertEqual(managed.request_stop(db, first, "local", "stop-test")["phase"],
                             "stopping")
        with managed.database() as db:
            with self.assertRaisesRegex(managed.Refused, "key-conflict"):
                managed.request_stop(db, second, "local", "stop-test")
            self.assertEqual(managed.request_stop(db, first, "local", "stop-test")["id"],
                             first)
            self.assertEqual(managed.run_row(db, second)["phase"], "launching")

    def test_recovery_does_not_infer_stopped_from_missing_evidence(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("""UPDATE runs SET phase='running', invocation='example',
                              cgroup='/test', hierarchy=?""", (managed.cgroup_hierarchy(),))
            managed.request_stop(db, run_id, "local", "stop-test")
            with patch.object(managed, "stop_unit", return_value=None):
                managed.recover(db)
            self.assertEqual(managed.run_row(db, run_id)["phase"], "unconfirmed")

    def test_natural_outcome_is_preserved_if_recorded_before_stop_proof(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("""UPDATE runs SET phase='stopping', invocation='example',
                              cgroup='/test', exit_code=7, hierarchy=?""",
                           (managed.cgroup_hierarchy(),))
            identity = {"ActiveState": "inactive", "InvocationID": "example"}
            with (patch.object(managed, "show_unit", return_value=identity),
                  patch.object(managed, "empty", return_value=True),
                  patch.object(managed, "stop_unit") as stop):
                managed.recover(db)
            stop.assert_not_called()
            self.assertEqual(managed.run_row(db, run_id)["phase"], "finished")
            self.assertEqual(managed.run_row(db, run_id)["exit_code"], 7)

    def test_unverified_cgroup_hierarchy_never_reaches_manager(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("""UPDATE runs SET phase='stopping', invocation='example',
                              cgroup='/test', hierarchy='different'""")
            with patch.object(managed, "stop_unit") as stop:
                managed.recover(db)
            stop.assert_not_called()
            self.assertEqual(managed.run_row(db, run_id)["phase"], "unconfirmed")

    def test_stop_proof_survives_opening_a_new_connection(self):
        proof = {"job": "/org/freedesktop/systemd1/job/10", "result": "done",
                 "invocation": "example", "cgroup_empty": True}
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("""UPDATE runs SET phase='stopping', invocation='example',
                              cgroup='/test', hierarchy=?""", (managed.cgroup_hierarchy(),))
            with patch.object(managed, "stop_unit", return_value=proof):
                managed.recover(db)
        with managed.database(readonly=True) as db:
            result = managed.view(managed.run_row(db, run_id))
        self.assertEqual(result["phase"], "stopped")
        self.assertEqual(result["proof"], proof)

    def test_scratch_cleanup_is_durable_while_fleet_lock_is_busy(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET phase='stopped', scratch_pending=1 WHERE id=?",
                           (run_id,))
            target = self.state / "managed-runs" / "tmp" / run_id
            target.mkdir(parents=True)
            other = target.with_name("unrelated")
            other.mkdir()
            with (self.state / ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                managed.recover(db)
                self.assertTrue(managed.view(managed.run_row(db, run_id))["scratch_cleanup_pending"])
                self.assertTrue(target.exists())
            managed.recover(db)
            self.assertFalse(managed.view(managed.run_row(db, run_id))["scratch_cleanup_pending"])
            self.assertFalse(target.exists())
            self.assertTrue(other.exists())
