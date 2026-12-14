"""Regression checks for the host-run state machine without a user manager."""
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import ANY, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import managed_runs as managed
from test_run_selections import Fixture, manifest_doc

REAL_RESET_FAILED = managed.reset_failed


class ManagedRunsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"
        self.enterContext(patch.object(managed, "STATE", self.state))
        self.spawn = self.enterContext(patch.object(managed.subprocess, "run"))
        self.recovery_worker = self.enterContext(patch.object(managed, "start_recovery_worker"))

    def test_read_only_listing_does_not_create_state(self):
        with managed.database(readonly=True) as db:
            self.assertIsNone(db)
        self.assertFalse(self.state.exists())

    def test_missing_database_in_initialized_store_refuses_reads_and_writes(self):
        with managed.database():
            pass
        path = self.state / "managed-runs" / "runs.sqlite3"
        path.unlink()
        for readonly in (True, False):
            with self.subTest(readonly=readonly), self.assertRaisesRegex(managed.Refused, "missing"):
                with managed.database(readonly=readonly):
                    self.fail("opened an initialized store without its database")
            self.assertFalse(path.exists())

    def test_upgrade_marks_existing_store_and_refuses_to_recreate_it_if_removed(self):
        with managed.database():
            pass
        marker = self.state / managed.receipts.MANAGED_STORE_MARKER
        marker.unlink()  # Model a ledger from before the initialization marker.
        with managed.database(readonly=True):
            pass
        self.assertFalse(marker.exists())
        with managed.database():
            pass
        self.assertTrue(marker.is_file())

        store = self.state / "managed-runs"
        store.rename(self.state.parent / "old-store")
        for readonly in (True, False):
            with self.subTest(readonly=readonly), self.assertRaisesRegex(managed.Refused, "store is missing"):
                with managed.database(readonly=readonly):
                    self.fail("lost store opened")
            self.assertFalse(store.exists())
        with self.assertRaisesRegex(OSError, "database is missing"):
            managed.selections.selection_consumed(str(self.state), "a" * 32)

    def test_same_manual_run_id_in_two_stores_gets_distinct_unit_names(self):
        inputs = managed.SelectionInputs({"slot": "daily"}, {"timeout_seconds": 60}, b"", b"", b"")
        identities = []
        with (patch.object(managed.receipts, "writes_enabled", return_value=True),
              patch.object(managed, "check_selection", return_value=inputs)):
            for state in (self.state, self.state.parent / "other-state"):
                with patch.object(managed, "STATE", state), managed.database() as db:
                    request = {"selection": "a" * 32, "operator": "fixture", "key": "start-same"}
                    run_id = managed.launch(db, **request)["id"]
                    unit_name = managed.run_unit(managed.run_row(db, run_id))
                    self.assertIn("--unit=" + unit_name, self.spawn.call_args.args[0])
                    self.assertEqual(managed.launch(db, **request)["id"], run_id)
                    self.assertEqual(managed.run_unit(managed.run_row(db, run_id)), unit_name)
                    identities.append((run_id, unit_name))
        self.assertEqual(identities[0][0], identities[1][0])
        self.assertNotEqual(identities[0][1], identities[1][1])

    def test_upgrade_keeps_legacy_unit_name_for_existing_run(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("ALTER TABLE runs DROP COLUMN unit_id")
        with managed.database(readonly=True) as db:
            self.assertEqual(managed.run_unit(managed.run_row(db, run_id)), managed.unit(run_id))
        with managed.database() as db:
            row = managed.run_row(db, run_id)
            self.assertIsNone(row["unit_id"])
            self.assertEqual(managed.run_unit(row), managed.unit(run_id))
        with self.assertRaisesRegex(managed.Refused, "invalid managed unit id"):
            managed.run_unit({"id": run_id, "unit_id": ""})

    def manual_start(self, db, selection, key):
        inputs = managed.SelectionInputs({"slot": "daily"}, {"timeout_seconds": 60}, b"", b"", b"")
        with (patch.object(managed.receipts, "writes_enabled", return_value=True),
              patch.object(managed, "check_selection", return_value=inputs)):
            return managed.launch(db, selection=selection, operator="fixture", key=key)

    def test_manual_start_is_refused_while_a_managed_run_is_active(self):
        for origin_phase in ("launching", "running"):
            with self.subTest(phase=origin_phase), managed.database() as db:
                first = self.manual_start(db, "a" * 32, "start-first")
                with managed.write(db):
                    db.execute("UPDATE runs SET phase=? WHERE id=?", (origin_phase, first["id"]))
                spawned = self.spawn.call_count
                with patch.object(managed, "recover") as recover:
                    with self.assertRaises(managed.RunActive) as caught:
                        self.manual_start(db, "b" * 32, "start-second")
                self.assertEqual(caught.exception.run_id, first["id"])
                self.assertNotIsInstance(caught.exception, managed.FleetHeld)
                recover.assert_called_once()  # One settling pass, then the refusal stands.
                self.assertEqual(self.spawn.call_count, spawned)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)
                self.assertIsNone(db.execute("SELECT 1 FROM requests WHERE target=?",
                                             ("b" * 32,)).fetchone())
                with managed.write(db):
                    db.execute("DELETE FROM runs")
                    db.execute("DELETE FROM requests")

    def test_replay_of_a_start_key_still_returns_its_receipt_while_the_run_is_active(self):
        with managed.database() as db:
            first = self.manual_start(db, "a" * 32, "start-first")
            with managed.write(db):
                db.execute("UPDATE runs SET phase='running' WHERE id=?", (first["id"],))
            self.assertEqual(self.manual_start(db, "a" * 32, "start-first")["id"], first["id"])
            with self.assertRaisesRegex(managed.Refused, "key-conflict"):
                self.manual_start(db, "b" * 32, "start-first")

    def test_dead_run_that_still_reads_running_does_not_block_a_start(self):
        with managed.database() as db:
            first = self.manual_start(db, "a" * 32, "start-first")
            with managed.write(db):
                db.execute("""UPDATE runs SET phase='running', invocation='inv', cgroup='/c',
                              hierarchy=?, exit_code=11 WHERE id=?""",
                           (managed.cgroup_hierarchy(), first["id"]))
            gone = {"LoadState": "loaded", "InvocationID": "inv", "ActiveState": "failed",
                    "MainPID": "0", "Job": ""}
            with (patch.object(managed, "show_unit", return_value=gone),
                  patch.object(managed, "empty", return_value=True),
                  patch.object(managed, "retire_failed_units")):
                second = self.manual_start(db, "b" * 32, "start-second")
            self.assertEqual(managed.run_row(db, first["id"])["phase"], "finished")
            self.assertNotEqual(second["id"], first["id"])

    def test_active_run_blocks_neither_scheduled_starts_nor_the_runner_gate(self):
        with managed.database() as db:
            first = self.manual_start(db, "a" * 32, "start-first")
            self.assertEqual(managed.active_run(db), first["id"])
            managed.require_admission(db)
            self.assertNotEqual(managed.launch(db, slot="weekly")["id"], first["id"])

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


    def test_snapshot_write_failure_records_exit_without_starting_runner(self):
        nonce = b"fixture-nonce"
        selection = "a" * 32
        invocation = "b" * 32
        info = {"InvocationID": invocation, "MainPID": str(os.getpid()), "ControlGroup": "/fixture"}
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET selection=?, launch_hash=? WHERE id=?",
                           (selection, hashlib.sha256(nonce).hexdigest(), run_id))
            self.spawn.reset_mock()
            credential_dir = self.state / "credentials"
            credential_dir.mkdir()
            (credential_dir / "adopt").write_bytes(nonce)
            cgroup = self.state / "fixture-cgroup"
            cgroup.mkdir()
            (cgroup / "cgroup.controllers").touch()
            original_read_text = Path.read_text

            def read_text(path, *args, **kwargs):
                if path == Path("/proc/self/cgroup"):
                    return "0::/fixture\n"
                return original_read_text(path, *args, **kwargs)

            inputs = managed.SelectionInputs({"repo": "alpha", "task": "review"}, {}, b"", b"", b"")
            with (patch.dict(os.environ, {"INVOCATION_ID": invocation, "CREDENTIALS_DIRECTORY": str(credential_dir)}),
                  patch.object(managed, "CGROUP", cgroup),
                  patch.object(Path, "read_text", read_text),
                  patch.object(managed, "show_unit", return_value=info),
                  patch.object(managed, "check_selection", return_value=inputs),
                  patch.object(managed.SelectionInputs, "save", side_effect=PermissionError),
                  patch("sys.stderr")):
                self.assertEqual(managed.worker(db, run_id), 70)
            self.spawn.assert_not_called()
            self.assertEqual(managed.run_row(db, run_id)["exit_code"], 70)

    def test_start_does_not_release_work_without_independent_recovery(self):
        self.recovery_worker.side_effect = managed.subprocess.SubprocessError()
        with managed.database() as db:
            result = managed.launch(db, slot="daily")
            self.assertEqual(result["phase"], "finished")
            self.assertEqual(result["exit_code"], 75)
            self.assertEqual(result["reason"], "independent recovery could not start")
            self.assertIsNone(managed.run_row(db, result["id"])["launch_hash"])
        self.recovery_worker.assert_called_once_with(result["id"], ANY)
        self.spawn.assert_not_called()

    def test_crash_while_arranging_watcher_rolls_back_run_and_request(self):
        selection = "a" * 32
        inputs = managed.SelectionInputs({"slot": "daily"}, {"timeout_seconds": 60}, b"", b"", b"")
        with (managed.database() as db,
              patch.object(managed.receipts, "writes_enabled", return_value=True),
              patch.object(managed, "check_selection", return_value=inputs)):
            args = {"selection": selection, "key": "manual-start"}
            self.recovery_worker.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                managed.launch(db, **args)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)
            self.assertEqual(managed.list_runs(db)["runs"], [])
            self.spawn.assert_not_called()
            abandoned = self.recovery_worker.call_args.args[1]
            self.recovery_worker.side_effect = None
            launched = managed.launch(db, **args)
            row = managed.run_row(db, launched["id"])
            self.assertNotEqual(row["recovery_id"], abandoned)
            with patch.object(managed, "recover") as recover:
                managed.watch_run(db, row["id"], abandoned)
                recover.assert_not_called()

    def test_legacy_pending_retry_attaches_watcher_without_submitting_workload(self):
        with managed.database() as db:
            first = managed.launch(db, slot="daily")
            with managed.write(db):
                db.execute("UPDATE runs SET recovery_id=NULL WHERE id=?", (first["id"],))
            self.spawn.reset_mock()
            self.recovery_worker.reset_mock()
            self.assertEqual(managed.launch(db, slot="daily"), first)
            self.assertEqual(managed.launch(db, slot="daily"), first)
            self.recovery_worker.assert_called_once_with(first["id"], ANY)
            self.spawn.assert_not_called()

    def test_watcher_for_rolled_back_run_exits_without_recovery(self):
        with managed.database() as db, patch.object(managed, "recover") as recover:
            managed.watch_run(db, "a" * 32, "b" * 32)
            recover.assert_not_called()

    def test_recovery_worker_watches_only_its_run_through_scratch_cleanup(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            passes = []

            def settle(connection, *, only):
                self.assertIs(connection, db)
                self.assertEqual(only, run_id)
                passes.append(only)
                with managed.write(db):
                    db.execute("UPDATE runs SET phase='finished', scratch_pending=? WHERE id=?",
                               (int(len(passes) == 1), run_id))

            with (patch.object(managed, "recover", side_effect=settle),
                  patch.object(managed.time, "sleep") as sleep):
                managed.watch_run(db, run_id, managed.run_row(db, run_id)["recovery_id"])
            self.assertEqual(passes, [run_id, run_id])
            sleep.assert_called_once()

    def test_per_run_recovery_does_not_settle_another_run(self):
        with managed.database() as db:
            first = managed.launch(db, slot="daily")["id"]
            second = managed.launch(db, slot="weekly")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET boot='another-boot'")
            managed.recover(db, only=first)
            self.assertEqual(managed.run_row(db, first)["phase"], "unconfirmed")
            self.assertEqual(managed.run_row(db, second)["phase"], "launching")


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

    def test_reconciled_unconfirmed_runs_are_ordinary_history(self):
        record = '{"operator": "op", "evidence": "cgroup-drained", "observed_at": 1}'
        with managed.database() as db:
            for index in range(700):
                self.seed(db, "unconfirmed", 1000 + index, f"{index + 1:032x}", reconciliation=record)
            self.seed(db, "unconfirmed", 5, "e" * 32)             # old, still holding
            self.seed(db, "unconfirmed", 6, "f" * 32, reconciliation="damaged")  # invalid record holds
            self.seed(db, "running", 1, "a" * 32)                 # old, live
            result = managed.list_runs(db, 50)
        ids = [run["id"] for run in result["runs"]]
        self.assertEqual(len(ids), 53)
        self.assertLess(len(json.dumps(result)), 100_000)
        self.assertTrue({"a" * 32, "e" * 32, "f" * 32} <= set(ids))
        self.assertTrue(result["truncated"])
        reconciled = [run for run in result["runs"] if run["reconciliation"]]
        self.assertEqual(len(reconciled), 50)
        self.assertEqual(reconciled[0]["created"], 1699)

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


class SystemdFloorTests(unittest.TestCase):
    def test_version_parsing(self):
        for text, version in (("systemd 252 (252.31-1~deb12u1)\n+PAM", 252),
                              ("systemd 254\n", 254), ("systemd 259 (259.9-0ubuntu0.1)", 259),
                              ("", None), ("not systemd 255", None), ("systemd x", None)):
            self.assertEqual(managed.parse_systemd_version(text), version, text)

    def run_cli(self, version, *argv):
        with (patch.object(managed, "systemd_version", return_value=version),
              patch.object(sys, "argv", ["managed_runs.py", *argv]),
              patch.object(sys, "stderr", new=io.StringIO()) as err,
              patch.object(sys, "stdout", new=io.StringIO()) as out):
            code = managed.main()
        return code, out.getvalue(), err.getvalue()

    def test_old_systemd_is_refused_before_any_launch(self):
        with patch.object(managed, "launch") as launch, patch.object(managed, "database") as database:
            for argv in (("start", "a" * 32, "--key", "start-example"), ("scheduled", "daily")):
                code, _, err = self.run_cli(252, *argv)
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(err), {"error": "systemd too old for managed runs",
                                                   "found": 252, "minimum": 254})
            launch.assert_not_called()
            database.assert_not_called()

    def test_floor_is_inclusive_and_unknown_version_does_not_refuse(self):
        for version in (254, 255, None):
            with patch.object(managed, "systemd_version", return_value=version):
                managed.require_systemd()
        with patch.object(managed, "systemd_version", return_value=253):
            with self.assertRaises(managed.SystemdTooOld) as caught:
                managed.require_systemd()
        self.assertEqual(caught.exception.version, 253)

    def test_check_action_reports_version_and_exit_status(self):
        self.assertEqual(self.run_cli(252, "systemd-check")[0], 1)
        code, out, _ = self.run_cli(255, "systemd-check")
        self.assertEqual((code, json.loads(out)), (0, {"ok": True, "version": 255, "minimum": 254}))
        self.assertEqual(self.run_cli(None, "systemd-check")[0], 0)

    def test_systemd_version_reads_systemctl_and_survives_failure(self):
        done = subprocess.CompletedProcess([], 0, stdout="systemd 252 (252.1)\n")
        with patch.object(managed.subprocess, "run", return_value=done):
            self.assertEqual(managed.systemd_version(), 252)
        with patch.object(managed.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(managed.systemd_version())


class RetireFailedUnitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(managed, "STATE", Path(temp.name) / "state"))
        self.enterContext(patch.object(managed.subprocess, "run"))
        self.reset = self.enterContext(patch.object(managed, "reset_failed"))
        self.proof = {"job": "/job/1", "result": "done", "invocation": "inv", "cgroup_empty": True}

    def stopped_run(self, db):
        run_id = managed.launch(db, slot="daily")["id"]
        with managed.write(db):
            db.execute("""UPDATE runs SET phase='stopping', invocation='inv', cgroup='/c',
                          hierarchy=? WHERE id=?""", (managed.cgroup_hierarchy(), run_id))
        with patch.object(managed, "stop_unit", return_value=self.proof):
            managed.recover_locked(db)
        return run_id

    def info(self, **fields):
        return {"LoadState": "loaded", "InvocationID": "inv", "ActiveState": "failed",
                "MainPID": "0", "Job": "", **fields}

    def pending(self, db, run_id):
        return managed.run_row(db, run_id)["retire_pending"]

    def test_failed_unit_is_reset_by_exact_name_after_the_proof_is_durable(self):
        with managed.database() as db:
            run_id = self.stopped_run(db)
            row = managed.run_row(db, run_id)
            self.assertEqual((row["phase"], row["retire_pending"]), ("stopped", 1))
            with patch.object(managed, "show_unit", return_value=self.info()):
                managed.retire_failed_units(db)
            self.reset.assert_called_once_with(f"meute-managed-{run_id}-{row['unit_id']}.service")
            self.assertEqual(self.pending(db, run_id), 0)
            self.assertEqual(managed.run_row(db, run_id)["phase"], "stopped")

    def test_inactive_unit_is_reset_too(self):
        with managed.database() as db:
            run_id = self.stopped_run(db)
            with patch.object(managed, "show_unit", return_value=self.info(ActiveState="inactive")):
                managed.retire_failed_units(db)
            self.reset.assert_called_once()

    def test_wrong_invocation_is_final_and_never_reset(self):
        with managed.database() as db:
            run_id = self.stopped_run(db)
            with patch.object(managed, "show_unit", return_value=self.info(InvocationID="other")):
                managed.retire_failed_units(db)
            self.reset.assert_not_called()
            self.assertEqual(self.pending(db, run_id), 0)

    def test_proof_without_matching_invocation_is_final_and_never_reset(self):
        with managed.database() as db:
            run_id = self.stopped_run(db)
            with managed.write(db):
                db.execute("UPDATE runs SET proof=? WHERE id=?",
                           ('{"invocation": "different"}', run_id))
            with patch.object(managed, "show_unit") as show:
                managed.retire_failed_units(db)
            show.assert_not_called()
            self.reset.assert_not_called()
            self.assertEqual(self.pending(db, run_id), 0)

    def test_active_unit_is_never_reset_but_stays_pending_with_bounded_retries(self):
        for fields in ({"ActiveState": "active"}, {"ActiveState": "deactivating"},
                       {"MainPID": "42"}, {"Job": "7"}):
            with self.subTest(fields=fields), managed.database() as db:
                run_id = self.stopped_run(db)
                with patch.object(managed, "show_unit", return_value=self.info(**fields)):
                    managed.retire_failed_units(db)
                    self.assertEqual(self.pending(db, run_id), 1)
                    self.assertTrue(managed.view(managed.run_row(db, run_id))["retire_pending"])
                    for _ in range(managed.MAX_RETIRE_ATTEMPTS - 1):
                        managed.retire_failed_units(db)
                self.reset.assert_not_called()
                self.assertEqual(self.pending(db, run_id), 0)  # gave up, logged
                self.assertEqual(managed.run_row(db, run_id)["retire_attempts"],
                                 managed.MAX_RETIRE_ATTEMPTS)
                self.assertFalse(managed.view(managed.run_row(db, run_id))["retire_pending"])
                with managed.write(db):
                    db.execute("DELETE FROM runs WHERE id=?", (run_id,))

    def test_unit_that_becomes_idle_is_retired_on_a_later_pass(self):
        with managed.database() as db:
            run_id = self.stopped_run(db)
            with patch.object(managed, "show_unit", return_value=self.info(ActiveState="active")):
                managed.retire_failed_units(db)
            self.reset.assert_not_called()
            with patch.object(managed, "show_unit", return_value=self.info()):
                managed.retire_failed_units(db)
            self.reset.assert_called_once()
            self.assertEqual(self.pending(db, run_id), 0)

    def test_reset_error_keeps_outcome_and_retries_from_recover(self):
        with managed.database() as db:
            run_id = self.stopped_run(db)
            self.reset.side_effect = OSError("bus gone")
            with patch.object(managed, "show_unit", return_value=self.info()):
                managed.recover(db)
            row = managed.run_row(db, run_id)
            self.assertEqual((row["phase"], row["retire_pending"], row["retire_attempts"]),
                             ("stopped", 1, 1))
            self.assertEqual(json.loads(row["proof"]), self.proof)
            self.reset.side_effect = None
            with patch.object(managed, "show_unit", return_value=self.info()):
                managed.recover(db)
            self.assertEqual(self.pending(db, run_id), 0)
            self.assertEqual(self.reset.call_count, 2)

    def test_unit_already_gone_clears_the_obligation_without_a_reset(self):
        with managed.database() as db:
            run_id = self.stopped_run(db)
            gone = {"LoadState": "not-found", "InvocationID": "", "ActiveState": "inactive",
                    "MainPID": "0", "Job": ""}
            with patch.object(managed, "show_unit", return_value=gone):
                managed.retire_failed_units(db)
            self.reset.assert_not_called()
            self.assertEqual(self.pending(db, run_id), 0)

    def running_run(self, db, exit_code=None):
        run_id = managed.launch(db, slot="daily")["id"]
        with managed.write(db):
            db.execute("""UPDATE runs SET phase='running', invocation='inv', cgroup='/c',
                          hierarchy=?, exit_code=? WHERE id=?""",
                       (managed.cgroup_hierarchy(), exit_code, run_id))
        return run_id

    def recover_dead(self, db, **fields):
        with (patch.object(managed, "show_unit", return_value=self.info(**fields)),
              patch.object(managed, "empty", return_value=True)):
            managed.recover_locked(db)

    def test_finished_with_a_failure_exit_creates_the_obligation_and_is_retired(self):
        with managed.database() as db:
            run_id = self.running_run(db, exit_code=11)
            self.recover_dead(db)
            row = managed.run_row(db, run_id)
            self.assertEqual((row["phase"], row["retire_pending"]), ("finished", 1))
            with patch.object(managed, "show_unit", return_value=self.info()):
                managed.retire_failed_units(db)
            self.reset.assert_called_once_with(f"meute-managed-{run_id}-{row['unit_id']}.service")
            self.assertEqual(self.pending(db, run_id), 0)
            self.assertEqual(managed.run_row(db, run_id)["exit_code"], 11)

    def test_clean_finish_and_never_admitted_run_have_no_obligation(self):
        with managed.database() as db:
            run_id = self.running_run(db, exit_code=0)
            self.recover_dead(db, ActiveState="inactive")
            self.assertEqual(self.pending(db, run_id), 0)
            self.assertEqual(managed.run_row(db, run_id)["phase"], "finished")
            retired = managed.launch(db, slot="weekly")["id"]
            with managed.write(db):
                db.execute("""UPDATE runs SET phase='finished', exit_code=75, reason='x'
                              WHERE id=?""", (retired,))
            self.assertEqual(self.pending(db, retired), 0)

    def test_killed_run_is_retired_only_after_reconcile(self):
        with managed.database() as db:
            run_id = self.running_run(db)  # No runner outcome: it was killed out of band.
            self.recover_dead(db)
            row = managed.run_row(db, run_id)
            self.assertEqual((row["phase"], row["retire_pending"]), ("unconfirmed", 0))
            with patch.object(managed, "show_unit", return_value=self.info()):
                managed.retire_failed_units(db)
            self.reset.assert_not_called()
            with managed.write(db):  # Even a forced flag cannot reset a held run's unit.
                db.execute("UPDATE runs SET retire_pending=1 WHERE id=?", (run_id,))
            with patch.object(managed, "show_unit", return_value=self.info()) as show:
                managed.retire_failed_units(db)
            show.assert_not_called()
            self.reset.assert_not_called()
            with managed.write(db):
                db.execute("UPDATE runs SET retire_pending=0 WHERE id=?", (run_id,))
            with (patch.object(managed, "show_unit", return_value=self.info(ControlGroup="")),
                  patch.object(managed, "empty", return_value=True)):
                managed.reconcile(db, run_id, "operator", "reconcile-example")
                self.assertEqual(self.pending(db, run_id), 1)
                managed.retire_failed_units(db)
            self.reset.assert_called_once()
            self.assertEqual(self.pending(db, run_id), 0)
            self.assertEqual(managed.run_row(db, run_id)["phase"], "unconfirmed")

    def test_reconciled_run_that_never_had_a_unit_has_no_obligation(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET phase='unconfirmed' WHERE id=?", (run_id,))
            managed.reconcile(db, run_id, "operator", "reconcile-example")
            self.assertEqual(self.pending(db, run_id), 0)

    def test_running_run_is_never_reset_even_if_flagged(self):
        with managed.database() as db:
            run_id = self.running_run(db)
            with managed.write(db):
                db.execute("UPDATE runs SET retire_pending=1 WHERE id=?", (run_id,))
            with patch.object(managed, "show_unit", return_value=self.info()) as show:
                managed.retire_failed_units(db)
            show.assert_not_called()
            self.reset.assert_not_called()
            self.assertEqual(managed.retire_unit(managed.run_row(db, run_id)), "unit-active")

    def test_finished_run_keeps_every_unit_safety_check(self):
        for fields, resets, pending in (({"InvocationID": "other"}, 0, 0), ({"ActiveState": "active"}, 0, 1),
                                        ({"MainPID": "9"}, 0, 1), ({"Job": "3"}, 0, 1),
                                        ({"LoadState": "not-found", "InvocationID": ""}, 0, 0)):
            with self.subTest(fields=fields), managed.database() as db:
                run_id = self.running_run(db, exit_code=1)
                self.recover_dead(db)
                with patch.object(managed, "show_unit", return_value=self.info(**fields)):
                    managed.retire_failed_units(db)
                self.assertEqual(self.reset.call_count, resets)
                self.assertEqual(self.pending(db, run_id), pending)
                with managed.write(db):
                    db.execute("DELETE FROM runs WHERE id=?", (run_id,))

    def test_stopped_run_without_proof_is_never_retired(self):
        with managed.database() as db:
            run_id = managed.launch(db, slot="daily")["id"]
            with managed.write(db):
                db.execute("UPDATE runs SET phase='stopped', retire_pending=1, proof=NULL")
            managed.retire_failed_units(db)
            self.reset.assert_not_called()

    def test_reset_failed_calls_only_the_exact_name_over_dbus(self):
        import types
        manager = unittest.mock.Mock()
        bus = unittest.mock.Mock()
        fake = types.SimpleNamespace(SessionBus=lambda private: bus,
                                     Interface=lambda obj, name: manager)
        with patch.dict(sys.modules, {"dbus": fake}):
            REAL_RESET_FAILED("meute-managed-" + "a" * 32 + ".service")
        manager.ResetFailedUnit.assert_called_once_with("meute-managed-" + "a" * 32 + ".service", timeout=4)
        bus.close.assert_called_once()

    def test_old_database_is_migrated_in_place(self):
        import sqlite3
        directory = managed.STATE / "managed-runs"
        directory.mkdir(parents=True)
        old = sqlite3.connect(directory / "runs.sqlite3")
        old.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, origin TEXT NOT NULL, slot TEXT NOT NULL, "
                    "operator TEXT NOT NULL, selection TEXT UNIQUE, boot TEXT NOT NULL, phase TEXT NOT NULL, "
                    "created INTEGER NOT NULL, manifest TEXT NOT NULL, policy TEXT NOT NULL, launch_hash TEXT, "
                    "invocation TEXT, cgroup TEXT, hierarchy TEXT, exit_code INTEGER, proof TEXT, reason TEXT)")
        old.execute("CREATE TABLE requests (id TEXT PRIMARY KEY, target TEXT NOT NULL, run_id TEXT NOT NULL)")
        old.execute("INSERT INTO runs VALUES ('a', 'manual', 'daily', 'o', NULL, 'b', 'stopped', 1, 'm', 'p', "
                    "NULL, NULL, NULL, NULL, NULL, NULL, NULL)")
        old.commit()
        old.close()
        with managed.database() as db:
            columns = {c["name"] for c in db.execute("PRAGMA table_info(runs)")}
            self.assertLessEqual({"scratch_pending", "retire_pending", "machine", "reconciliation"}, columns)
            self.assertEqual(db.execute("SELECT retire_pending FROM runs").fetchone()[0], 0)


class SelectionDispatchTests(unittest.TestCase):
    def test_real_runner_uses_captured_manifest_policy_entry_and_template(self):
        fixture = Fixture(self)
        for folder in ("bin", "lib"):
            (fixture.root / folder).unlink()
            shutil.copytree(managed.ROOT / folder, fixture.root / folder,
                            ignore=shutil.ignore_patterns("__pycache__"))
        self.enterContext(patch.object(managed, "ROOT", fixture.root))
        self.enterContext(patch.object(managed, "STATE", fixture.state))
        repo = fixture.repo_path
        repo.mkdir()
        subprocess.run(["git", "init", "-qb", "main", repo], check=True)
        (repo / "fixture.txt").write_text("Synthetic fixture")
        subprocess.run(["git", "-C", repo, "add", "--", "fixture.txt"], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.email=fixture@localhost",
                        "-c", "user.name=Fixture", "commit", "-qm", "Fixture"], check=True)
        config = manifest_doc(repo)
        config["defaults"] = {"engine": "claude"}
        config["policy"] = {"max_load_per_cpu": 0, "min_free_mb": 0}
        fixture.write_manifest(config)
        policy = fixture.state / "policy-override"
        policy.write_text(f"quota_floor_percent\t20\t{int(time.time()) + 300}\tfixture\n")
        code, selected = fixture.stage(now=int(time.time()))
        self.assertEqual(code, 0, selected)
        approved = managed.check_selection(selected["selection"]["selection_id"], "alice",
                                           str(fixture.manifest), str(policy), for_dispatch=True)

        # These changes land after the worker's check, just before runner dispatch.
        (fixture.root / "tmpl/review.md").write_text("UNAPPROVED REPLACEMENT")
        with self.assertRaisesRegex(managed.Refused, "selection configuration changed"):
            managed.check_selection(selected["selection"]["selection_id"], "alice",
                                    str(fixture.manifest), str(policy), for_dispatch=True)
        config["repos"][0]["path"] = str(fixture.root / "wrong-repo")
        fixture.write_manifest(config)
        policy.write_text(f"quota_floor_percent\t95\t{int(time.time()) + 300}\tfixture\n")
        run_id = selected["run_id"]
        with managed.database():
            pass
        temp_parent = fixture.state / "managed-runs" / "tmp" / run_id
        approved.save(temp_parent / "selection")
        stub_dir = fixture.root / "stub"
        stub_dir.mkdir()
        engine = stub_dir / "claude"
        engine.write_text("""#!/bin/bash
if [[ "$1" == auth ]]; then
  printf '{"loggedIn":true,"subscriptionType":"max","authMethod":"stub"}\n'
  exit 0
fi
if [[ " $* " == *" -p "* ]]; then
  cat > "$(dirname "$0")/prompt"
  jq -n '{is_error:false,result:"## Summary\nFixture",total_cost_usd:0,num_turns:1}'
  exit 0
fi
exit 1
""")
        engine.chmod(0o700)
        env = {name: value for name, value in os.environ.items() if not name.startswith("MEUTE_")}
        env.update(PATH=f"{stub_dir}:{os.environ['PATH']}", MEUTE_MANAGED_SELECTION="1",
                   MEUTE_MANAGED_RUN_ID=run_id, MEUTE_TMPDIR=str(temp_parent),
                   MEUTE_MANIFEST=str(fixture.manifest), POLICY_OVERRIDE_FILE=str(policy),
                   MEUTE_CLAUDE_QUOTA_CMD="printf 50")
        result = subprocess.run(
            [fixture.root / "bin/run.sh", "daily", "--runtime", "host", "--source", "manifest",
             "--repo", "alpha", "--task", "review", "--record-evidence", "--strict-exit"],
            cwd=fixture.root, env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((stub_dir / "prompt").read_text(), "Review alpha\n")
        log = (fixture.state / "log").read_text()
        self.assertIn("quota=50:", log)
        self.assertIn("policy=override", log)
