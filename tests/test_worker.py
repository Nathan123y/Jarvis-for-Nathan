import json
import plistlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from worker import jobs as J, launchd
from worker.jobs import JobDB, backoff
from worker.runtime import (Deferred, Fatal, NeedsSetup, Worker, KeepAwake, keep_awake_allowed, parse_power,
                            default_handlers)

REPO = Path(__file__).resolve().parents[1]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "worker"
        self.db = JobDB(self.dir / "jobs.db")

    def tearDown(self):
        self.tmp.cleanup()


class QueueTests(Base):
    def test_claim_order_and_states(self):
        a = self.db.enqueue("x", priority=5, now=100)
        b = self.db.enqueue("x", priority=1, now=100)
        job = self.db.claim("w", now=101)
        self.assertEqual((job["id"], job["state"], job["attempts"]), (b, "running", 1))
        self.assertEqual(self.db.claim("w", now=101)["id"], a)
        self.assertIsNone(self.db.claim("w", now=101))

    def test_run_after_is_respected(self):
        self.db.enqueue("x", run_after=500, now=100)
        self.assertIsNone(self.db.claim("w", now=100))
        self.assertIsNotNone(self.db.claim("w", now=500))

    def test_unique_key_dedupes(self):
        a = self.db.enqueue("x", unique_key="k")
        self.assertEqual(self.db.enqueue("x", unique_key="k"), a)
        self.assertEqual(len(self.db.list()), 1)

    def test_retry_backoff_then_fail(self):
        self.db.enqueue("x", max_attempts=2, now=0)
        j = self.db.claim("w", now=0)
        self.assertEqual(self.db.fail(j["id"], "boom", now=10), "queued")
        self.assertEqual(self.db.get(j["id"])["run_after"], 10 + backoff(1))
        self.assertIsNone(self.db.claim("w", now=11))
        j = self.db.claim("w", now=10 + backoff(1))
        self.assertEqual(self.db.fail(j["id"], "boom", now=100), "failed")
        self.assertEqual(self.db.get(j["id"])["state"], "failed")

    def test_backoff_is_bounded(self):
        self.assertEqual(backoff(1), 30)
        self.assertEqual(backoff(50), J.BACKOFF_CAP)

    def test_crash_recovery_requeues_then_fails(self):
        self.db.enqueue("x", max_attempts=2, timeout_s=10, now=0)
        j = self.db.claim("w", now=0)                       # lease until 0+10+30
        self.assertEqual(self.db.recover(now=39), [])
        (r,) = self.db.recover(now=41)
        self.assertEqual(r["state"], "queued")
        j = self.db.claim("w", now=41 + backoff(1))
        (r,) = self.db.recover(now=10_000)
        self.assertEqual(r["state"], "failed")

    def test_cancel_queued_and_running(self):
        q = self.db.enqueue("x", now=0)
        self.assertEqual(self.db.request_cancel(q), "cancelled")
        r = self.db.enqueue("x", now=0)
        self.db.claim("w", now=0)
        self.assertEqual(self.db.request_cancel(r), "cancelling")
        self.assertTrue(self.db.cancel_requested(r))
        self.assertEqual(self.db.fail(r, "stopped", now=1), "cancelled")      # no retry after a cancel

    def test_defer_does_not_use_an_attempt(self):
        self.db.enqueue("x", max_attempts=1, now=0)
        j = self.db.claim("w", now=0)
        self.db.defer(j["id"], 500, "quota", now=1)
        got = self.db.claim("w", now=500)
        self.assertEqual((got["id"], got["attempts"]), (j["id"], 1))

    def test_exclusive_kinds_run_one_at_a_time(self):
        a = self.db.enqueue("generate_site", now=0)
        b = self.db.enqueue("generate_site", now=0)
        c = self.db.enqueue("collect", now=0)
        first = self.db.claim("w", now=1, exclusive_kinds=("generate_site",))
        second = self.db.claim("w", now=1, exclusive_kinds=("generate_site",))
        self.assertEqual((first["id"], second["id"]), (a, c))              # the second generation job waits
        self.db.complete(a, now=2)
        self.assertEqual(self.db.claim("w", now=3, exclusive_kinds=("generate_site",))["id"], b)

    def test_pause_and_resume(self):
        j = self.db.enqueue("x", now=0)
        self.db.claim("w", now=0)
        self.db.pause(j, "needs setup", now=1)
        self.assertEqual(self.db.get(j)["state"], "paused")
        self.assertIsNone(self.db.claim("w", now=2))
        self.assertTrue(self.db.resume(j, now=3))
        self.assertIsNotNone(self.db.claim("w", now=3))

    def test_checkpoint_survives(self):
        j = self.db.enqueue("x", now=0)
        self.db.claim("w", now=0)
        self.db.checkpoint(j, {"step": 3}, now=1)
        self.assertEqual(self.db.get(j)["checkpoint"], {"step": 3})


class ScheduleTests(Base):
    def test_due_schedule_enqueues_once_per_slot(self):
        self.db.schedule("collect", "collect", 900, now=0, start_at=0)
        self.assertEqual(len(self.db.tick_schedules(now=1)["enqueued"]), 1)
        self.assertEqual(self.db.tick_schedules(now=2)["enqueued"], [])
        self.db.complete(self.db.claim("w", now=3)["id"], now=4)
        self.assertEqual(len(self.db.tick_schedules(now=901)["enqueued"]), 1)

    def test_slots_do_not_pile_up_behind_a_run_that_is_still_waiting(self):
        self.db.schedule("campaign_replies", "campaign_replies", 600, now=0, start_at=0)
        self.db.schedule("collect", "collect", 600, now=0, start_at=0)
        self.assertEqual(len(self.db.tick_schedules(now=1)["enqueued"]), 2)
        self.db.complete(next(j for j in [self.db.claim("w", now=2)] if j)["id"], now=3)
        made = self.db.tick_schedules(now=601)["enqueued"]                 # one of the two is still waiting
        self.assertEqual(len(made), 1)
        for t in (1201, 1801, 2401):
            self.db.tick_schedules(now=t)
        self.assertIsNotNone(self.db.claim("w", now=2500))
        self.assertIsNotNone(self.db.claim("w", now=2500))
        self.assertIsNone(self.db.claim("w", now=2500))                    # only one waiting run each, not one per slot

    def test_downtime_fires_once_not_once_per_missed_slot(self):
        self.db.schedule("collect", "collect", 900, now=0, start_at=0)
        res = self.db.tick_schedules(now=900 * 50 + 5)               # 50 slots missed
        self.assertEqual(len(res["enqueued"]), 1)
        self.assertGreater(self.db.schedules()[0]["next_run"], 900 * 50 + 5)

    def test_expired_outreach_slot_is_dropped_not_replayed(self):
        self.db.schedule("outreach", "send_batch", 3600, catchup="skip_expired", max_lateness_s=600, now=0, start_at=0)
        res = self.db.tick_schedules(now=7200 + 1000)                 # latest slot is 1000s late > 600
        self.assertEqual((res["enqueued"], res["skipped"]), ([], ["outreach"]))
        self.assertGreater(self.db.schedules()[0]["next_run"], 7200)
        self.db.schedule("outreach", "send_batch", 3600, catchup="skip_expired", max_lateness_s=600)
        res = self.db.tick_schedules(now=self.db.schedules()[0]["next_run"] + 100)    # only 100s late: still fine
        self.assertEqual(len(res["enqueued"]), 1)

    def test_bad_catchup_policy_rejected(self):
        with self.assertRaises(ValueError):
            self.db.schedule("x", "x", 10, catchup="replay_all")


class OutboxTests(Base):
    def test_idempotency_key_prevents_duplicates(self):
        a, new = self.db.outbox_add("camp:biz1", {"to": "x"}, campaign_id="c")
        b, again = self.db.outbox_add("camp:biz1", {"to": "x"}, campaign_id="c")
        self.assertEqual((a, new, b, again), (a, True, a, False))

    def test_claim_marks_sending_before_the_provider_is_called(self):
        self.db.outbox_add("k", {"to": "x"})
        row = self.db.outbox_claim()
        self.assertEqual(self.db.outbox_list(["sending"])[0]["id"], row["id"])
        self.assertIsNone(self.db.outbox_claim())                   # nobody else can take it
        self.db.outbox_sent(row["id"], "msg1", "thr1")
        got = self.db.outbox_list(["sent"])[0]
        self.assertEqual((got["provider_message_id"], got["provider_thread_id"]), ("msg1", "thr1"))

    def test_crash_during_send_becomes_uncertain_never_requeued(self):
        self.db.outbox_add("k", {"to": "x"})
        self.db.outbox_claim()
        self.assertEqual(self.db.outbox_recover(), 1)
        self.assertEqual(self.db.outbox_list(["uncertain"])[0]["idem_key"], "k")
        self.assertIsNone(self.db.outbox_claim())

    def test_reconcile_found_notfound_and_unknown(self):
        for k in "abc":
            self.db.outbox_add(k, {"to": k})
            self.db.outbox_claim()
        self.db.outbox_recover()
        ids = {r["idem_key"]: r["id"] for r in self.db.outbox_list()}
        self.assertEqual(self.db.reconcile(ids["a"], lambda r: {"found": True, "message_id": "m", "thread_id": "t"}), "sent")
        self.assertEqual(self.db.reconcile(ids["b"], lambda r: {"found": False, "authoritative": True}), "queued")
        self.assertEqual(self.db.reconcile(ids["c"], lambda r: {"found": False}), "held")       # can't prove: held
        self.db.outbox_add("d", {}); self.db.outbox_claim(); self.db.outbox_recover()
        did = [r["id"] for r in self.db.outbox_list(["uncertain"])][0]
        def boom(r): raise TimeoutError()
        self.assertEqual(self.db.reconcile(did, boom), "held")

    def test_daily_cap_counts_possible_sends(self):
        for k in "abc":
            self.db.outbox_add(k, {})
        r = self.db.outbox_claim(); self.db.outbox_sent(r["id"], "m")
        self.db.outbox_claim()                                          # stays 'sending'
        self.assertEqual(self.db.outbox_count_sent_since(0), 2)


class ReviewFixTests(Base):
    def test_queued_expiring_job_is_cancelled_not_run_late(self):
        j = self.db.enqueue("x", expires_at=100, run_after=0, now=0)
        self.assertIsNone(self.db.claim("w", now=101))
        self.assertEqual(self.db.get(j)["state"], "cancelled")

    def test_expiring_job_is_not_retried_past_its_expiry(self):
        soon = self.db.enqueue("x", expires_at=20, now=0)
        later = self.db.enqueue("x", expires_at=500, now=0)
        self.db.claim("w", now=1); self.db.claim("w", now=1)
        self.assertEqual(self.db.fail(soon, "boom", now=2), "failed")        # the 30s backoff would land after 20
        self.assertEqual(self.db.fail(later, "boom", now=2), "queued")

    def test_lateness_is_measured_from_the_latest_slot(self):
        self.db.schedule("daily", "x", 86400, catchup="skip_expired", max_lateness_s=300, start_at=0, now=0)
        res = self.db.tick_schedules(now=2 * 86400 + 10)                    # 2 days down, today's slot only 10s late
        self.assertEqual(len(res["enqueued"]), 1)
        self.assertEqual(res["skipped"], [])

    def test_skip_expired_requires_a_lateness_window(self):
        with self.assertRaises(ValueError):
            self.db.schedule("x", "x", 10, catchup="skip_expired")

    def test_old_attempt_is_fenced_out(self):
        j = self.db.enqueue("x", max_attempts=3, timeout_s=1, now=0)
        first = self.db.claim("w", now=0)
        self.db.recover(now=1000)                                             # attempt 1 timed out
        second = self.db.claim("w", now=2000)
        self.assertEqual(second["attempts"], 2)
        self.assertFalse(self.db.checkpoint(j, {"old": 1}, attempt=first["attempts"]))
        self.assertFalse(self.db.complete(j, {"old": 1}, attempt=first["attempts"]))
        self.assertEqual(self.db.fail(j, "late", attempt=first["attempts"]), "stale")
        self.assertEqual(self.db.get(j)["state"], "running")
        self.assertTrue(self.db.complete(j, {"new": 1}, attempt=second["attempts"]))

    def test_outbox_sent_needs_provider_id_and_a_sending_row(self):
        self.db.outbox_add("k", {})
        with self.assertRaises(ValueError):
            self.db.outbox_sent(1, "")
        self.assertFalse(self.db.outbox_sent(1, "m1"))                         # still queued: not sent
        row = self.db.outbox_claim()
        self.assertTrue(self.db.outbox_hold(row["id"], "look"))
        self.assertFalse(self.db.outbox_sent(row["id"], "m1"))                 # held rows are not auto-completed
        self.assertFalse(self.db.outbox_claim())

    def test_reconcile_found_without_id_is_held(self):
        self.db.outbox_add("k", {}); self.db.outbox_claim(); self.db.outbox_recover()
        self.assertEqual(self.db.reconcile(1, lambda r: {"found": True}), "held")

    def test_outbox_claim_respects_kill_check(self):
        self.db.outbox_add("k", {})
        self.assertIsNone(self.db.outbox_claim(allow=lambda: False))
        self.assertIsNotNone(self.db.outbox_claim(allow=lambda: True))

    def test_daily_cap_counts_held_and_uses_attempt_time(self):
        self.db.outbox_add("a", {}, now=0); row = self.db.outbox_claim(now=100)
        self.db.outbox_recover(now=200); self.db.outbox_hold(row["id"], "x", now=300)
        self.assertEqual(self.db.outbox_count_sent_since(50), 1)
        self.assertEqual(self.db.outbox_count_sent_since(150), 0)

    def test_cancel_survives_defer_and_pause(self):
        a = self.db.enqueue("x", now=0); self.db.claim("w", now=0); self.db.request_cancel(a)
        self.assertEqual(self.db.defer(a, 5, "later"), "cancelled")
        b = self.db.enqueue("x", now=0); self.db.claim("w", now=0); self.db.request_cancel(b)
        self.assertEqual(self.db.pause(b, "setup"), "cancelled")

    def test_ready_work_is_not_starved_by_blocked_kinds(self):
        for _ in range(60):
            self.db.enqueue("generate_site", priority=1, now=0)
        self.db.claim("w", now=1, exclusive_kinds=("generate_site",))
        c = self.db.enqueue("collect", now=0)
        got = self.db.claim("w", now=2, exclusive_kinds=("generate_site",), only_kinds=("generate_site", "collect"))
        self.assertEqual(got["id"], c)

    def test_disabled_schedule_stays_disabled_after_reseed(self):
        self.db.schedule("collect", "collect", 60, now=0)
        self.db.set_schedule_enabled("collect", False)
        self.db.schedule("collect", "collect", 60, now=100)
        self.assertEqual(self.db.schedules()[0]["enabled"], 0)
        self.assertEqual(self.db.tick_schedules(now=1000)["enqueued"], [])


class LockTests(Base):
    def test_one_executor_per_campaign(self):
        self.assertTrue(self.db.acquire_lock("camp", "A", 60, now=0))
        self.assertFalse(self.db.acquire_lock("camp", "B", 60, now=10))
        self.assertTrue(self.db.acquire_lock("camp", "A", 60, now=10))   # renew
        self.assertTrue(self.db.acquire_lock("camp", "B", 60, now=100))  # A's lease ran out
        self.db.release_lock("camp", "A")                                # not A's any more: no effect
        self.assertFalse(self.db.acquire_lock("camp", "A", 60, now=110))


class RuntimeTests(Base):
    def make(self, handlers, clock=None):
        w = Worker(self.dir, handlers=handlers, tick=0.01, **({"clock": clock} if clock else {}))
        self.addCleanup(w.keep_awake.stop)
        return w

    def test_runs_job_and_heartbeat(self):
        seen = []
        w = self.make({"x": lambda ctx, job: seen.append(job["payload"]) or {"ok": 1}})
        jid = w.db.enqueue("x", {"a": 1})
        w.run_once()
        self.assertEqual(seen, [{"a": 1}])
        self.assertEqual(w.db.get(jid)["state"], "done")
        self.assertIsInstance(w.events.get("worker_heartbeat"), float)
        self.assertEqual(w.events.sync_state("worker")["state"], "ok")

    def test_kill_switch_blocks_new_jobs_and_external_actions(self):
        ran = []
        w = self.make({"x": lambda ctx, job: ran.append(ctx.external_allowed())})
        w.db.enqueue("x")
        w.kill_path.parent.mkdir(parents=True, exist_ok=True)
        w.kill_path.write_text("1")
        w.run_once()
        self.assertEqual(ran, [])
        self.assertEqual(w.db.counts(), {"queued": 1})
        w.kill_path.unlink()
        w.run_once()
        self.assertEqual(ran, [True])

    def test_kill_switch_flipped_mid_job_is_seen(self):
        def handler(ctx, job):
            ctx.worker.kill_path.write_text("1")
            return {"stopped": ctx.should_stop(), "external": ctx.external_allowed()}
        w = self.make({"x": handler})
        jid = w.db.enqueue("x")
        w.run_once()
        self.assertEqual(w.db.get(jid)["result"], {"stopped": True, "external": False})

    def test_failure_retries_then_records_event(self):
        w = self.make({"x": lambda c, j: (_ for _ in ()).throw(RuntimeError("nope"))})
        jid = w.db.enqueue("x", max_attempts=1)
        w.run_once()
        self.assertEqual(w.db.get(jid)["state"], "failed")
        (e,) = w.events.events(kinds=("job_failed",))
        self.assertEqual(e["status"], "open")

    def test_needs_setup_pauses_and_reports(self):
        w = self.make({"x": lambda c, j: (_ for _ in ()).throw(NeedsSetup("Gmail spam account isn't connected"))})
        jid = w.db.enqueue("x")
        w.run_once()
        self.assertEqual(w.db.get(jid)["state"], "paused")
        (e,) = w.events.events(kinds=("connection_missing",))
        self.assertIn("Gmail", e["title"])

    def test_fatal_does_not_retry(self):
        w = self.make({"x": lambda c, j: (_ for _ in ()).throw(Fatal("policy"))})
        jid = w.db.enqueue("x", max_attempts=5)
        w.run_once()
        self.assertEqual(w.db.get(jid)["state"], "failed")

    def test_deferred_requeues_without_losing_an_attempt(self):
        w = self.make({"x": lambda c, j: (_ for _ in ()).throw(Deferred(time.time() + 3600, "daily cap reached"))})
        jid = w.db.enqueue("x", max_attempts=1)
        w.run_once()
        job = w.db.get(jid)
        self.assertEqual((job["state"], job["attempts"]), ("queued", 0))
        self.assertGreater(job["run_after"], time.time() + 3000)

    def test_stopped_handler_is_requeued_not_marked_done(self):
        def handler(ctx, job):
            ctx.worker.kill_path.write_text("1")
            return ctx.partial({"did": 1}) if ctx.should_stop() else {"did": 2}
        w = self.make({"x": handler})
        jid = w.db.enqueue("x")
        w.run_once()
        self.assertEqual((w.db.get(jid)["state"], w.db.get(jid)["attempts"]), ("queued", 0))

    def test_abandoned_handler_cannot_checkpoint_or_send(self):
        seen = {}
        release = threading.Event()
        def slow(ctx, job):
            release.wait(5)
            seen["external"] = ctx.external_allowed()
            try:
                ctx.checkpoint({"late": 1})
            except Exception as exc:
                seen["checkpoint"] = type(exc).__name__
        w = self.make({"x": slow})
        w.db.enqueue("x", timeout_s=0.05, max_attempts=1)
        w.run_once()
        release.set(); time.sleep(0.2)
        self.assertEqual(seen, {"external": False, "checkpoint": "Abandoned"})

    def test_zombie_blocks_new_generation_jobs_but_not_others(self):
        release = threading.Event()
        w = self.make({"generate_site": lambda c, j: release.wait(5), "collect": lambda c, j: {"ok": 1}})
        w.db.enqueue("generate_site", timeout_s=0.05, max_attempts=3)
        w.run_once()                                                        # times out; thread still alive
        g = w.db.enqueue("generate_site", priority=1)
        c = w.db.enqueue("collect", priority=9)
        w.db.recover(time.time() + 10_000)
        w.run_once(); w.run_once()
        release.set()
        self.assertEqual(w.db.get(c)["state"], "done")
        self.assertEqual(w.db.get(g)["state"], "queued")

    def test_worker_outbox_claim_is_gated_by_kill_switch(self):
        w = self.make({})
        w.db.outbox_add("k", {})
        w.kill_path.parent.mkdir(parents=True, exist_ok=True)
        w.kill_path.write_text("1")
        self.assertIsNone(w.outbox_claim())
        w.kill_path.unlink()
        self.assertIsNotNone(w.outbox_claim())

    def test_timeout_abandons_job_and_ignores_late_result(self):
        release = threading.Event()
        def slow(ctx, job):
            release.wait(5)
            return {"late": True}
        w = self.make({"x": slow})
        jid = w.db.enqueue("x", timeout_s=0.1, max_attempts=1)
        w.run_once()
        release.set()
        time.sleep(0.1)
        self.assertEqual(w.db.get(jid)["state"], "failed")
        self.assertEqual(w.db.get(jid)["result"], {})

    def test_restart_recovers_interrupted_job_and_send(self):
        w = self.make({"x": lambda c, j: {"ok": 1}})
        jid = w.db.enqueue("x", timeout_s=1, now=0)
        w.db.claim("dead-worker", now=0)                                # a worker died holding it
        w.db.outbox_add("k", {})
        w.db.outbox_claim()
        w.startup_recovery()                                            # new worker took the lock: old one is gone
        self.assertEqual(w.db.get(jid)["state"], "queued")              # recovered at once, attempt kept
        self.assertEqual(w.db.get(jid)["attempts"], 1)
        w.run_once()
        self.assertEqual(w.db.get(jid)["state"], "done")
        self.assertEqual(w.db.outbox_list(["uncertain"])[0]["idem_key"], "k")

    def test_sleep_gap_does_not_replay_expired_outreach(self):
        now = [1000.0]
        w = self.make({}, clock=lambda: now[0])
        w.db.schedule("outreach", "send_batch", 3600, catchup="skip_expired", max_lateness_s=600, now=1000, start_at=1000)
        now[0] = 1000 + 8 * 3600 + 1000                                  # Mac slept ~8 hours, woke 1000s after a slot
        w.run_once()
        self.assertEqual(w.db.list(), [])
        self.assertTrue(w.events.events(kinds=("worker_started",)))     # the resume was recorded

    def test_selftest_and_collect_handlers(self):
        w = self.make(default_handlers())
        a = w.db.enqueue("selftest", {"echo": "hi"})
        w.run_once()
        self.assertEqual(w.db.get(a)["result"], {"ok": True, "echo": "hi"})
        self.assertEqual(w.db.get(a)["checkpoint"], {"step": 1})

    def test_only_one_worker_process_per_mac(self):
        w1, w2 = self.make({}), self.make({})
        self.assertTrue(w1.acquire_process_lock())
        self.assertFalse(w2.acquire_process_lock())


class PowerTests(unittest.TestCase):
    def test_parse_power(self):
        ac = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t83%; charging; 1:00 remaining"
        bat = "Now drawing from 'Battery Power'\n -InternalBattery-0\t35%; discharging"
        self.assertEqual(parse_power(ac), {"ac": True, "percent": 83})
        self.assertEqual(parse_power(bat), {"ac": False, "percent": 35})
        self.assertEqual(parse_power(""), {"ac": None, "percent": None})

    def test_keep_awake_limits(self):
        self.assertTrue(keep_awake_allowed({"ac": True, "percent": 10}, 40))
        self.assertTrue(keep_awake_allowed({"ac": False, "percent": 60}, 40))
        self.assertFalse(keep_awake_allowed({"ac": False, "percent": 30}, 40))
        self.assertFalse(keep_awake_allowed({"ac": None, "percent": None}, 40))

    def test_keep_awake_is_opt_in_and_released(self):
        procs = []
        class P:
            def __init__(self, cmd): procs.append(cmd); self.dead = False
            def poll(self): return 1 if self.dead else None
            def terminate(self): self.dead = True
        ka = KeepAwake(popen=P)
        self.assertFalse(ka.update(False, {"ac": True, "percent": 100}, 40))
        self.assertEqual(procs, [])                                      # off by default
        self.assertTrue(ka.update(True, {"ac": True, "percent": 100}, 40, pid=42))
        self.assertEqual(procs[0], ["/usr/bin/caffeinate", "-i", "-w", "42"])   # never touches pmset settings
        self.assertFalse(ka.update(True, {"ac": False, "percent": 10}, 40))     # unplugged and low: let go


class LaunchdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.calls = []
        self.rc = 0

    def tearDown(self):
        self.tmp.cleanup()

    def lc(self, args):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, self.rc, "", "denied" if self.rc else "")

    def test_plist_uses_absolute_paths_and_restarts_only_on_crash(self):
        p = launchd.build_plist(python="/usr/bin/python3", repo=Path("/r"), log=Path("/r/w.log"))
        self.assertEqual(p["ProgramArguments"], ["/usr/bin/python3", "-u", "-m", "worker", "run"])
        self.assertEqual((p["WorkingDirectory"], p["RunAtLoad"]), ("/r", True))
        self.assertEqual(p["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual((p["ProcessType"], p["Nice"]), ("Standard", 10))       # launchd's "Background" can't be lifted

    def test_install_writes_loads_and_explains_limits(self):
        lines = launchd.install(python="/py", repo=Path("/r"), log=self.home / "logs" / "w.log", home=self.home, uid=501, launchctl=self.lc)
        data = plistlib.loads(launchd.plist_path(self.home).read_bytes())
        self.assertEqual(data["Label"], launchd.LABEL)
        self.assertIn(["bootstrap", "gui/501", str(launchd.plist_path(self.home))], self.calls)
        self.assertTrue(any("sleeps" in l for l in lines))
        self.assertFalse(launchd.backup_path(self.home).exists())

    def test_reinstall_keeps_backup_and_rollback_restores_it(self):
        launchd.install(python="/old", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc)
        launchd.install(python="/new", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc)
        self.assertEqual(plistlib.loads(launchd.plist_path(self.home).read_bytes())["ProgramArguments"][0], "/new")
        launchd.rollback(home=self.home, uid=1, launchctl=self.lc)
        self.assertEqual(plistlib.loads(launchd.plist_path(self.home).read_bytes())["ProgramArguments"][0], "/old")

    def test_rollback_without_backup_removes_the_job(self):
        launchd.install(python="/p", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc)
        out = launchd.rollback(home=self.home, uid=1, launchctl=self.lc)
        self.assertFalse(launchd.plist_path(self.home).exists())
        self.assertTrue(any("no earlier version" in l for l in out))

    def test_reinstalling_the_same_job_does_not_destroy_the_backup(self):
        launchd.install(python="/old", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc, sleep=lambda s: None)
        launchd.install(python="/new", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc, sleep=lambda s: None)
        launchd.install(python="/new", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc, sleep=lambda s: None)
        launchd.rollback(home=self.home, uid=1, launchctl=self.lc, sleep=lambda s: None)
        self.assertEqual(plistlib.loads(launchd.plist_path(self.home).read_bytes())["ProgramArguments"][0], "/old")

    def test_failed_load_restores_previous_and_retries(self):
        slept = []
        launchd.install(python="/old", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc, sleep=slept.append)
        self.rc = 5
        with self.assertRaises(RuntimeError):
            launchd.install(python="/new", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc, sleep=slept.append)
        self.assertEqual(plistlib.loads(launchd.plist_path(self.home).read_bytes())["ProgramArguments"][0], "/old")
        self.assertTrue(slept)                                              # it retried bootstrap
        fresh = self.home / "fresh"
        with self.assertRaises(RuntimeError):
            launchd.install(python="/p", repo=Path("/r"), log=Path("/l"), home=fresh, uid=1, launchctl=self.lc, sleep=lambda s: None)
        self.assertFalse(launchd.plist_path(fresh).exists())                # nothing half-installed left behind

    def test_uninstall_and_restart_and_failures(self):
        launchd.install(python="/p", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc)
        launchd.uninstall(home=self.home, uid=1, launchctl=self.lc)
        self.assertFalse(launchd.plist_path(self.home).exists())
        launchd.restart(uid=1, launchctl=self.lc)
        self.assertEqual(self.calls[-1], ["kickstart", "-k", f"gui/1/{launchd.LABEL}"])
        self.rc = 1
        with self.assertRaises(RuntimeError):
            launchd.restart(uid=1, launchctl=self.lc)
        with self.assertRaises(RuntimeError):
            launchd.install(python="/p", repo=Path("/r"), log=Path("/l"), home=self.home, uid=1, launchctl=self.lc,
                            sleep=lambda s: None)


class CliTests(unittest.TestCase):
    def test_missing_campaign_module_is_tolerated_but_other_errors_are_not(self):
        from worker import __main__ as cli
        with mock.patch("importlib.import_module", side_effect=ModuleNotFoundError("x", name="worker.campaign")):
            self.assertIsNone(cli._campaign())
        with mock.patch("importlib.import_module", side_effect=ModuleNotFoundError("x", name="somelib")):
            with self.assertRaises(ModuleNotFoundError):
                cli._campaign()
        self.assertIn("selftest", cli._handlers())

    def test_lock_holder_is_the_process_lock_not_a_pid_file(self):
        from worker.__main__ import _lock_holder
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "worker.lock").write_text("12345")                          # stale pid left by a crash
            self.assertIsNone(_lock_holder(d))
            w = Worker(d, handlers={})
            self.assertTrue(w.acquire_process_lock())
            self.assertEqual(_lock_holder(d), __import__("os").getpid())


class HeadlessTests(unittest.TestCase):
    def test_worker_never_imports_audio_ui_or_wake_code(self):
        code = (
            f"import sys; sys.path.insert(0, {str(REPO)!r})\n"
            "import worker, worker.jobs, worker.runtime, worker.launchd\n"
            "from worker.runtime import default_handlers\n"
            "bad = [m for m in sys.modules if m.split('.')[0] in ('PyQt6','PyQt5','PySide6','sounddevice','pyaudio',"
            "'openwakeword','ui','main','cv2') or m in ('core.wake_word','core.audio_devices','core.hotkey','core.live_session')]\n"
            "print('BAD', bad)\n")
        out = subprocess.run([sys.executable, "-I", "-c", code], cwd=REPO, capture_output=True, text=True,
                             env={"PYTHONPATH": str(REPO), "PATH": "/usr/bin:/bin"}).stdout
        self.assertIn("BAD []", out)

    def test_collect_handler_stays_headless(self):
        code = (
            f"import sys; sys.path.insert(0, {str(REPO)!r})\n"
            "import tempfile\nfrom pathlib import Path\nfrom core.events import Store\nfrom core import away\n"
            "away.ingest_trading(Store(Path(tempfile.mkdtemp())/'e.db'), lambda: {'running': False})\n"
            "bad = [m for m in sys.modules if m.split('.')[0] in ('PyQt6','sounddevice','pyaudio','openwakeword','ui','main')]\n"
            "print('BAD', bad)\n")
        out = subprocess.run([sys.executable, "-I", "-c", code], cwd=REPO, capture_output=True, text=True,
                             env={"PYTHONPATH": str(REPO), "PATH": "/usr/bin:/bin"}).stdout
        self.assertIn("BAD []", out)


if __name__ == "__main__":
    unittest.main()
