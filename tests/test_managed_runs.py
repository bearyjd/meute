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
                             "stopped")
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

    def test_unconfirmed_run_blocks_manual_scheduled_and_runner_admission(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET phase='unconfirmed' WHERE id=?", (run_id,))
            with self.assertRaises(managed.FleetHeld):
                managed.launch(db, slot="weekly")
            with self.assertRaises(managed.FleetHeld):
                managed.launch(db, selection="a" * 32, key="manual-start")
            with self.assertRaises(managed.FleetHeld):
                managed.require_admission(db, ignore=run_id)
        self.assertEqual(self.spawn.call_count, 1)

    def test_reconcile_requires_drain_and_preserves_unconfirmed_result(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("""UPDATE runs SET phase='unconfirmed', invocation='expected',
                              cgroup='/test', hierarchy=?, reason='job result was lost' WHERE id=?""",
                           (managed.cgroup_hierarchy(), run_id))
            info = {"LoadState": "loaded", "InvocationID": "expected", "ControlGroup": "",
                    "ActiveState": "inactive", "MainPID": "0", "Job": ""}
            with patch.object(managed, "show_unit", return_value=info):
                with patch.object(managed, "empty", return_value=False):
                    with self.assertRaisesRegex(managed.Refused, "reconciliation-evidence"):
                        managed.reconcile(db, run_id, "operator", "reconcile-example")
                self.assertEqual(managed.held_run(db), run_id)
                with patch.object(managed, "empty", return_value=True):
                    result = managed.reconcile(db, run_id, "operator", "reconcile-example")
            self.assertEqual(result["phase"], "unconfirmed")
            self.assertIsNone(result["proof"])
            self.assertEqual(result["reason"], "job result was lost")
            self.assertEqual(result["reconciliation"]["evidence"], "cgroup-drained")
            self.assertEqual(result["reconciliation"]["operator"], "operator")
            self.assertIsNone(managed.held_run(db))
            self.assertNotEqual(managed.launch(db, slot="daily")["id"], run_id)
            with patch.object(managed, "drained_evidence") as proof:
                replay = managed.reconcile(db, run_id, "operator", "reconcile-example")
            proof.assert_not_called()
            self.assertEqual(replay, result)

    def test_reconcile_refuses_a_different_invocation_even_if_empty(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="weekly")["id"]
            with managed.write(db):
                db.execute("""UPDATE runs SET phase='unconfirmed', invocation='expected',
                              cgroup='/test', hierarchy=? WHERE id=?""",
                           (managed.cgroup_hierarchy(), run_id))
            info = {"LoadState": "loaded", "InvocationID": "different", "ActiveState": "inactive",
                    "MainPID": "0", "Job": ""}
            with (patch.object(managed, "show_unit", return_value=info),
                  patch.object(managed, "empty", return_value=True) as empty):
                with self.assertRaisesRegex(managed.Refused, "reconciliation-evidence"):
                    managed.reconcile(db, run_id, "operator", "reconcile-example")
            empty.assert_not_called()
            self.assertEqual(managed.held_run(db), run_id)

    def test_reconcile_requires_matching_machine_for_reboot_proof(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="weekly")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET phase='unconfirmed', boot='old', machine=NULL WHERE id=?",
                           (run_id,))
            with self.assertRaisesRegex(managed.Refused, "reconciliation-evidence"):
                managed.reconcile(db, run_id, "operator", "reconcile-example")
            with managed.write(db):
                db.execute("UPDATE runs SET machine=? WHERE id=?", (managed.machine_identity(), run_id))
            result = managed.reconcile(db, run_id, "operator", "reconcile-example")
            self.assertEqual(result["reconciliation"]["evidence"], "same-host-reboot")

    def test_reconcile_key_cannot_bind_to_a_second_run(self):
        with managed.database() as db:
            daily = managed.launch(db, slot="daily")["id"]
            weekly = managed.launch(db, slot="weekly")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET phase='unconfirmed'")
            response = managed.reconcile(db, daily, "operator", "reconcile-example")
            self.assertEqual(response["reconciliation"]["evidence"], "admission-closed")
            with self.assertRaisesRegex(managed.Refused, "key-conflict"):
                managed.reconcile(db, weekly, "operator", "reconcile-example")
            self.assertEqual(managed.held_run(db), weekly)

    def test_invalid_reconciliation_record_never_releases_hold(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            for record in ("{}", "true", "damaged"):
                with managed.write(db):
                    db.execute("UPDATE runs SET phase='unconfirmed', reconciliation=? WHERE id=?",
                               (record, run_id))
                self.assertEqual(managed.held_run(db), run_id)


class BoundedListingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(managed, "STATE", Path(temp.name) / "state"))
        self.enterContext(patch.object(managed.subprocess, "run"))

    def seed(self, db, phase, created, run_id, **extra):
        with managed.write(db):
            db.execute("""INSERT INTO runs (id, origin, slot, operator, boot, phase, created,
                          manifest, policy, reconciliation) VALUES (?, 'scheduled', 'daily',
                          'local', 'b', ?, ?, 'm', 'p', ?)""",
                       (run_id, phase, created, extra.get("reconciliation")))

    def test_live_and_held_runs_are_always_listed_and_do_not_use_the_limit(self):
        with managed.database() as db:
            for index in range(30):
                self.seed(db, "finished", 1000 + index, f"{index:032x}")
            for index, phase in enumerate(("launching", "running", "stopping", "unconfirmed")):
                self.seed(db, phase, 1 + index, f"{0xaa0 + index:032x}")
            result = managed.list_runs(db, 5)
        phases = [run["phase"] for run in result["runs"]]
        self.assertEqual(len(result["runs"]), 9)
        for phase in ("launching", "running", "stopping", "unconfirmed"):
            self.assertIn(phase, phases)
        self.assertEqual(phases.count("finished"), 5)
        self.assertTrue(result["truncated"])
        # The newest finished runs are the ones kept, newest first.
        self.assertEqual([run["created"] for run in result["runs"]][:5], [1029, 1028, 1027, 1026, 1025])

    def test_truncated_is_false_when_everything_fits(self):
        with managed.database() as db:
            for index in range(3):
                self.seed(db, "stopped", 10 + index, f"{index:032x}")
            self.assertEqual(managed.list_runs(db, 3)["truncated"], False)
            self.assertEqual(len(managed.list_runs(db, 3)["runs"]), 3)
            self.assertEqual(managed.list_runs(db, 2)["truncated"], True)

    def test_reconciled_unconfirmed_runs_remain_listed(self):
        record = '{"operator": "op", "evidence": "cgroup-drained", "observed_at": 1}'
        with managed.database() as db:
            self.seed(db, "unconfirmed", 1, "a" * 32, reconciliation=record)
            for index in range(3):
                self.seed(db, "finished", 100 + index, f"{index:032x}")
            ids = [run["id"] for run in managed.list_runs(db, 1)["runs"]]
        self.assertIn("a" * 32, ids)

    def test_limit_is_validated_and_missing_database_is_empty(self):
        with managed.database(readonly=True) as db:
            self.assertEqual(managed.list_runs(db), {"runs": [], "truncated": False})
        with managed.database() as db:
            for bad in (0, 201, -1, "5", True, None):
                with self.assertRaises(managed.Refused):
                    managed.list_runs(db, bad)
            self.assertEqual(managed.list_runs(db, 200)["runs"], [])


class QuickStopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(managed, "STATE", Path(temp.name) / "state"))
        self.spawn = self.enterContext(patch.object(managed.subprocess, "run"))

    def test_stop_before_any_admission_closes_without_a_hold(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            result = managed.request_stop(db, run_id, "local", "stop-test")
            self.assertEqual(result["phase"], "stopped")
            self.assertFalse(result["fleet_hold"])
            self.assertEqual(result["proof"]["evidence"], "admission-closed")
            self.assertIsNone(managed.held_run(db))
            self.assertIsNone(managed.run_row(db, run_id)["launch_hash"])
            replay = managed.request_stop(db, run_id, "local", "stop-test")
            self.assertEqual(replay["phase"], "stopped")
            # A late worker is refused before it does any work.
            with patch.object(managed.subprocess, "run") as runner:
                with patch.object(managed, "show_unit", return_value={
                        "InvocationID": "x", "MainPID": str(managed.os.getpid()),
                        "ControlGroup": "/c"}):
                    with patch.dict(managed.os.environ, {"INVOCATION_ID": "x"}):
                        with patch.object(managed.Path, "read_text", return_value="0::/c"):
                            with patch.object(managed.Path, "is_file", return_value=True):
                                with patch.object(managed.Path, "read_bytes", return_value=b"n"):
                                    with patch.dict(managed.os.environ, {"CREDENTIALS_DIRECTORY": "/x"}):
                                        self.assertEqual(managed.worker(db, run_id), 0)
            runner.assert_not_called()
            self.assertNotEqual(managed.launch(db, slot="daily")["id"], run_id)

    def test_stop_after_admission_or_different_boot_or_machine_keeps_the_hold(self):
        for column, value in (("invocation", "inv"), ("cgroup", "/c"), ("boot", "old"),
                              ("machine", "f" * 64)):
            with self.subTest(column=column), managed.database() as db:
                run_id = managed.launch(db, slot="daily")["id"]
                with managed.write(db):
                    db.execute(f"UPDATE runs SET {column}=? WHERE id=?", (value, run_id))
                with patch.object(managed, "stop_unit"):
                    result = managed.request_stop(db, run_id, "local", f"stop-{column}")
                self.assertEqual(result["phase"], "stopping")
                self.assertEqual(managed.held_run(db), run_id)
                with managed.write(db):
                    db.execute("DELETE FROM runs WHERE id=?", (run_id,))

    def test_running_run_still_goes_through_stopping(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET phase='running', invocation='i', cgroup='/c'")
            self.assertEqual(managed.request_stop(db, run_id, "local", "stop-run")["phase"],
                             "stopping")
