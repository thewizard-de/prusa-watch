"""0.12.0: instant alert, fast re-checks, stall rule fix, usage counter, fewer escalations, bed levelling skipped."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "prusa_watch", "app"))

from prusa_watch import notify, vision  # noqa: E402
from prusa_watch.dataset import Dataset  # noqa: E402
from prusa_watch.prusalink import PrinterStatus  # noqa: E402
from prusa_watch.usage import UsageLog, tokens  # noqa: E402
from prusa_watch.vision import Verdict  # noqa: E402
from prusa_watch.watchdog import Watchdog  # noqa: E402
from test_agent import agent_mod, make_agent  # noqa: E402
from test_v011 import TOOL_BLOCK, fake_response  # noqa: E402

agent_mod.EXTRA_FRAME_DELAY_S = 0
OK = Verdict("ok", "none", 0.8, "all fine", part_visible="partly")
VAGUE = Verdict("warning", "other", 0.4, "something odd", part_visible="partly")
FAIL = Verdict("failure", "spaghetti", 0.85, "tangle", part_visible="partly")
WEAK = Verdict("failure", "detached_part", 0.65, "maybe moved", part_visible="partly")
PRINTING = PrinterStatus("PRINTING", job_id=3, axis_z=2.0, progress=10)


def two_model_agent(**over):
    a = make_agent(confirm_with_stronger_model=True, **over)
    a.confirm_judge = mock.Mock(model_id="claude-sonnet-5-5", last_usage={"input_tokens": 5000, "cost_usd": 0.01})
    a.printer.status.return_value = PRINTING
    return a


def subjects(a):
    return [c.args[0] for c in a.notifier.send.call_args_list]


class WatchdogTest(unittest.TestCase):
    def dog(self, **kw):
        return Watchdog(3, 0.6, 1800, "pause", 5, 3, {"spaghetti", "detached_part"},
                        **{"instant_confidence": 0.8, "ok_to_clear": 2, **kw})

    def test_confirmed_sure_failure_alerts_at_once(self):
        d = self.dog().observe(FAIL, 0, confirmed=True)
        self.assertEqual((d.alert, d.reason, d.action), (True, "failures", None))

    def test_unconfirmed_or_unsure_failure_waits(self):
        self.assertFalse(self.dog().observe(FAIL, 0).alert)
        self.assertFalse(self.dog().observe(WEAK, 0, confirmed=True).alert)
        self.assertFalse(self.dog(instant_confidence=0).observe(FAIL, 0, confirmed=True).alert)

    def test_instant_alert_not_muted_by_earlier_suspicious_push(self):
        w = self.dog()
        self.assertEqual([w.observe(VAGUE, t).alert for t in range(3)], [False, False, True])
        self.assertTrue(w.observe(FAIL, 60, confirmed=True).alert)
        self.assertFalse(w.observe(FAIL, 120, confirmed=True).alert)       # cooldown after a failure alert

    def test_single_ok_keeps_the_streak_two_clear_it(self):
        w = self.dog()
        w.observe(WEAK, 0)
        w.observe(OK, 1)
        self.assertEqual(w.streak, 1)
        w.observe(WEAK, 2)
        w.observe(OK, 3)
        self.assertEqual(w.streak, 2)
        w.observe(OK, 4)
        self.assertEqual(w.streak, 0)

    def test_print_of_24_december(self):
        """Recorded verdicts of job 249: the push came with the 8th check, now it comes with the first."""
        strings = Verdict("warning", "stringing", 0.55, "tangle")
        rec = [FAIL, strings, OK, OK, OK, FAIL, FAIL, WEAK, FAIL, FAIL]
        old = Watchdog(3, 0.6, 1800, "pause", 5, 3, {"spaghetti", "detached_part"})
        first_old = [old.observe(v, i * 60, confirmed=True).alert for i, v in enumerate(rec)].index(True)
        new = self.dog()
        decisions = [new.observe(v, i * 60, confirmed=True) for i, v in enumerate(rec)]
        self.assertEqual(first_old, 7)
        self.assertTrue(decisions[0].alert)
        self.assertEqual(decisions[-1].action, "pause")

    def test_wants_recheck(self):
        w = self.dog()
        self.assertFalse(w.wants_recheck)
        w.observe(FAIL, 0, confirmed=True)
        self.assertTrue(w.wants_recheck)                                   # alerted, but the pause is still open
        off = self.dog()
        off.auto_action = "none"
        off.observe(FAIL, 0, confirmed=True)
        self.assertFalse(off.wants_recheck)                                # alerted and nothing else to do


@mock.patch.object(agent_mod.camera, "thumbnail", return_value=b"\x10" * 64)
@mock.patch.object(agent_mod.camera, "grab_jpeg", return_value=b"JPEG")
class RecheckTest(unittest.TestCase):
    def test_failure_alerts_at_once_then_pauses_after_fast_checks(self, _g, _t):
        a = two_model_agent(auto_action="pause", auto_action_threshold=5)
        a.watchdog.failure_threshold = 3
        a.judge.assess.return_value = FAIL
        a.confirm_judge.assess.return_value = FAIL
        self.assertEqual(a.next_interval(), 60)
        a.tick()
        self.assertEqual(len(subjects(a)), 1)
        self.assertEqual(a.next_interval(), 15)
        for _ in range(4):
            a.tick()
        a.printer.pause.assert_called_once_with(3)
        self.assertEqual(a.judge.assess.call_count, 1)                     # re-checks go straight to the stronger model
        self.assertEqual(a.confirm_judge.assess.call_count, 5)
        self.assertEqual(a.last_verdict.checked_by, "claude-sonnet-5-5")
        self.assertEqual(a.next_interval(), 60)

    def test_two_ok_end_the_suspicion(self, _g, _t):
        a = two_model_agent(auto_action="pause")
        a.judge.assess.return_value = WEAK
        a.confirm_judge.assess.side_effect = [WEAK, OK, OK]
        a.tick()
        a.tick()
        self.assertEqual(a.next_interval(), 15)
        a.tick()
        self.assertEqual((a.watchdog.streak, a.next_interval()), (0, 60))
        a.notifier.send.assert_not_called()

    def test_fast_checks_are_limited_per_print(self, _g, _t):
        a = two_model_agent(auto_action="none")
        a.watchdog.failure_threshold = 1000
        a.judge.assess.return_value = WEAK
        a.confirm_judge.assess.return_value = WEAK
        for _ in range(agent_mod.RECHECK_MAX + 5):
            a.tick()
        self.assertEqual(a.rechecks, agent_mod.RECHECK_MAX)
        self.assertEqual(a.next_interval(), 60)

    def test_recheck_off(self, _g, _t):
        a = two_model_agent(auto_action="pause", recheck_interval_s=0)
        a.judge.assess.return_value = WEAK
        a.confirm_judge.assess.return_value = WEAK
        a.tick()
        self.assertEqual(a.next_interval(), 60)

    def test_paused_printer_ends_fast_mode(self, _g, _t):
        a = two_model_agent(auto_action="pause")
        a.judge.assess.return_value = FAIL
        a.confirm_judge.assess.return_value = FAIL
        a.tick()
        a.printer.status.return_value = PrinterStatus("PAUSED", job_id=3)
        a.tick()
        self.assertEqual(a.next_interval(), 60)


@mock.patch.object(agent_mod.camera, "thumbnail", return_value=b"\x10" * 64)
@mock.patch.object(agent_mod.camera, "grab_jpeg", return_value=b"JPEG")
class VagueWarningTest(unittest.TestCase):
    def test_single_vague_warning_is_not_escalated(self, _g, _t):
        a = two_model_agent()
        a.judge.assess.side_effect = [VAGUE, OK]
        a.tick()
        self.assertTrue(a.last_verdict.pending)
        self.assertEqual((a.watchdog.warn_streak, a.next_interval()), (0, 15))
        a.tick()
        a.confirm_judge.assess.assert_not_called()
        self.assertEqual(a.next_interval(), 60)

    def test_second_vague_warning_is_escalated(self, _g, _t):
        a = two_model_agent()
        a.judge.assess.return_value = VAGUE
        a.confirm_judge.assess.return_value = VAGUE
        a.tick()
        a.tick()
        a.confirm_judge.assess.assert_called_once()
        self.assertEqual((a.last_verdict.pending, a.watchdog.warn_streak), (False, 1))
        a.tick()                                                           # now a real suspicion: no more waiting
        self.assertEqual(a.confirm_judge.assess.call_count, 2)

    def test_concrete_warning_is_escalated_at_once(self, _g, _t):
        a = two_model_agent()
        a.judge.assess.return_value = Verdict("warning", "detached_part", 0.5, "moved?")
        a.confirm_judge.assess.return_value = OK
        a.tick()
        a.confirm_judge.assess.assert_called_once()

    def test_pending_warning_is_no_flagged_sample(self, _g, _t):
        with tempfile.TemporaryDirectory() as d:
            ds = Dataset(d, ok_every=1)
            pending = {**VAGUE.as_dict(), "pending": True}
            ds.save(1000.0, 1, b"J", None, "ctx", FAIL.as_dict(), "m")
            ds.save(2000.0, 1, b"J", None, "ctx", pending, "m")
            self.assertEqual(ds.latest(flagged_only=True)["verdict"]["status"], "failure")
            self.assertEqual(ds.stats()["flagged"], 1)


@mock.patch.object(agent_mod.camera, "thumbnail", return_value=b"\x10" * 64)
@mock.patch.object(agent_mod.camera, "grab_jpeg", return_value=b"JPEG")
class PrinterPhaseTest(unittest.TestCase):
    def test_waiting_for_the_user_is_not_a_stall(self, _g, _t):
        a = make_agent(stall_minutes=20)
        a.judge.assess.return_value = OK
        with mock.patch.object(agent_mod.time, "time") as clock:
            for minute, state in ((0, "PRINTING"), (4, "ATTENTION"), (60, "ATTENTION"), (113, "PRINTING"),
                                  (114, "PRINTING")):
                clock.return_value = 1000.0 + minute * 60
                a.printer.status.return_value = PrinterStatus(state, job_id=4, axis_z=3.0, progress=14)
                a.tick()
            self.assertNotIn("[Prusa Watch] Print progress stalled", subjects(a))
            clock.return_value = 1000.0 + 134 * 60                          # really stuck: still reported
            a.tick()
        self.assertIn("[Prusa Watch] Print progress stalled", subjects(a))

    def test_no_ai_check_while_levelling(self, _g, _t):
        a = make_agent()
        a.judge.assess.return_value = OK
        level = dict(job_id=5, progress=0, axis_z=0.2, temp_nozzle=170, temp_bed=60, target_bed=60)
        a.printer.status.return_value = PrinterStatus("PRINTING", target_nozzle=170, **level)
        a.tick()
        a.judge.assess.assert_not_called()
        self.assertIsNone(a.layout)                                         # an empty bed is no layout reference
        a.printer.status.return_value = PrinterStatus("PRINTING", target_nozzle=230, **{**level, "temp_nozzle": 229})
        a.tick()
        a.judge.assess.assert_called_once()


class UsageTest(unittest.TestCase):
    U = {"input_tokens": 2500, "output_tokens": 360, "cache_write_tokens": 0, "cache_read_tokens": 3700,
         "cost_usd": 0.0005, "latency_ms": 900}

    def test_counts_and_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "usage.json")
            u = UsageLog(path)
            dec, jan = 1798000000.0, 1798000000.0 + 20 * 86400
            u.add(self.U, dec, job_id=7)
            u.add(self.U, dec, job_id=7, confirmation=True)
            u = UsageLog(path)                                              # add-on restarted in the middle of job 7
            u.add(self.U, dec, job_id=7)
            u.add(self.U, jan, job_id=8)
            self.assertEqual((u.total["checks"], u.total["confirmations"]), (3, 1))
            self.assertEqual(tokens(u.total), 4 * 6560)
            self.assertAlmostEqual(u.total["cost_usd"], 0.002)
            self.assertEqual([j["job_id"] for j in u.data["jobs"]], [7, 8])
            self.assertEqual(u.month(jan)["checks"], 1)
            self.assertIsNone(u.last_job(7))
            self.assertEqual(u.last_job(8)["checks"], 1)

    def test_sonnet_5_6_request_and_schema_retry(self):
        j = vision.VisionJudge("claude-sonnet-5-6", api_key="test", effort="medium", caching=True)
        j.client = mock.Mock()
        j.client.beta.messages.create.side_effect = [
            fake_response([TOOL_BLOCK], stop="schema_enforcement_failed"), fake_response([TOOL_BLOCK], cache_read=1000)]
        v = j.assess(b"C", None, "ctx")
        kw = j.client.beta.messages.create.call_args.kwargs
        self.assertEqual((kw["model"], kw["tool_choice"], kw["fallbacks"]),
                         ("claude-sonnet-5-6", {"type": "auto"}, "default"))
        self.assertNotIn("thinking", kw)                                   # always on, can't be configured off
        self.assertEqual(j.client.beta.messages.create.call_count, 2)      # the first reply is discarded
        self.assertEqual(v.status, "ok")
        self.assertAlmostEqual(j.last_usage["cost_usd"], (2000 * 2 + 1000 * 0.1 + 200 * 10) / 1e6)

    def test_unknown_price_and_broken_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "usage.json")
            with open(path, "w") as f:
                f.write("{broken")
            u = UsageLog(path)
            self.assertTrue(os.path.isfile(path + ".bad"))
            u.add({"input_tokens": 10}, 1000.0)
            self.assertEqual((u.total["unpriced_calls"], u.total["cost_usd"]), (1, 0.0))
            with open(path) as f:
                self.assertEqual(json.load(f)["total"]["input_tokens"], 10)

    def test_sonnet_cache_reads_are_cheaper(self):
        self.assertAlmostEqual(vision.cost_usd("claude-sonnet-5-5", 0, 0, 0, 1_000_000), 0.10)
        self.assertAlmostEqual(vision.cost_usd("claude-haiku-5-5", 0, 0, 0, 1_000_000), 0.01)

    @mock.patch.object(agent_mod.camera, "thumbnail", return_value=b"\x10" * 64)
    @mock.patch.object(agent_mod.camera, "grab_jpeg", return_value=b"JPEG")
    def test_agent_counts_both_models_and_reports(self, _g, _t):
        a = two_model_agent(notify_language="de")
        a.ha = mock.Mock()
        a.judge.last_usage = dict(self.U)
        a.judge.assess.return_value = WEAK
        a.confirm_judge.assess.return_value = OK
        a.tick()
        self.assertEqual((a.usage.total["checks"], a.usage.total["confirmations"]), (1, 1))
        sent = {c.args[0]: (c.args[1], c.kwargs) for c in a.ha.publish_extra.call_args_list}
        self.assertEqual(set(sent), {"cost_print", "cost_month", "cost_total"})
        self.assertEqual(sent["cost_total"][0], 0.0105)
        self.assertEqual(sent["cost_total"][1]["tokens"], 6560 + 5000)
        self.assertEqual(sent["cost_total"][1]["friendly_name"], "Prusa Watch KI-Kosten gesamt")
        a.printer.status.return_value = PrinterStatus("FINISHED")
        a.tick()
        self.assertIn("AI checks  : 1 (+1 by the stronger model), 0.01 M tokens, $0.01", a.notifier.send.call_args.args[1])

    def test_sensor_url(self):
        with mock.patch.dict(os.environ, {"SUPERVISOR_TOKEN": "tok"}), mock.patch.object(notify.requests, "post") as post:
            self.assertTrue(notify.HASensor(True).publish_extra("cost_total", 1.5, tokens=3))
        self.assertTrue(post.call_args.args[0].endswith("/states/sensor.prusa_watch_cost_total"))
        self.assertEqual(post.call_args.kwargs["json"], {"state": 1.5, "attributes": {"tokens": 3}})


if __name__ == "__main__":
    unittest.main()
