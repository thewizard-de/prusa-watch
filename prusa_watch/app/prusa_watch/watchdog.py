"""Decision logic: turns a stream of verdicts into alerts and (optionally) pause/stop actions."""
from dataclasses import dataclass
from typing import Optional

from .vision import Verdict


@dataclass
class Decision:
    alert: bool = False
    action: Optional[str] = None   # "pause" | "stop" | None
    reason: Optional[str] = None   # "failures" | "warnings" when alerting


class Watchdog:
    def __init__(self, failure_threshold: int, min_confidence: float, cooldown_s: float,
                 auto_action: str = "none", auto_action_threshold: int = 0, warning_threshold: int = 0,
                 action_issues: Optional[set] = None, instant_confidence: float = 0.0, ok_to_clear: int = 1):
        self.failure_threshold = failure_threshold
        self.min_confidence = min_confidence
        self.cooldown_s = cooldown_s
        self.auto_action = auto_action
        self.auto_action_threshold = auto_action_threshold
        self.warning_threshold = warning_threshold      # 0 = warnings never alert
        self.action_issues = set(action_issues or ())    # empty = every issue may pause/stop
        self.instant_confidence = instant_confidence    # a confirmed failure this sure alerts at once; 0 = off
        self.ok_to_clear = max(1, ok_to_clear)          # "ok" verdicts in a row that clear the failure streak
        self.job_id = None
        self.reset()

    def reset(self) -> None:
        self.streak = 0
        self.warn_streak = 0
        self.ok_streak = 0
        self.last_issue: Optional[str] = None           # issue of the newest counted failure
        self.last_alert: Optional[float] = None
        self.failure_alerted = False
        self.action_taken = False

    def new_job(self, job_id) -> None:
        self.job_id = job_id
        self.reset()

    @property
    def wants_recheck(self) -> bool:
        """A failure is suspected and more checks can still lead to an alert or to a pause/stop."""
        if not self.streak:
            return False
        can_act = (self.auto_action != "none" and not self.action_taken
                   and (not self.action_issues or self.last_issue in self.action_issues))
        return can_act or not self.failure_alerted

    def observe(self, verdict: Verdict, now: float, confirmed: bool = False) -> Decision:
        """confirmed: a second look (stronger model or second frame) agreed with this verdict."""
        if verdict.pending:
            return Decision()
        self.ok_streak = self.ok_streak + 1 if verdict.status == "ok" else 0
        if verdict.is_failure and verdict.confidence >= self.min_confidence:
            self.streak += 1
            self.last_issue = verdict.issue
        elif self.ok_streak >= self.ok_to_clear:
            self.streak = 0
        # "warning", low-confidence failures and camera problems neither build nor clear the streak.
        # Separately, consecutive suspicious verdicts (warnings and failures of any confidence) build the
        # warning streak; only "ok" clears it. It alerts but never pauses/stops the printer.
        if verdict.status in ("warning", "failure"):
            self.warn_streak += 1
        elif verdict.status == "ok":
            self.warn_streak = 0

        decision = Decision()
        can_alert = self.last_alert is None or now - self.last_alert >= self.cooldown_s
        instant = (self.instant_confidence > 0 and confirmed and verdict.is_failure
                   and verdict.confidence >= self.instant_confidence)
        if instant and (can_alert or not self.failure_alerted):   # an earlier "suspicious" push must not mute it
            decision.alert, decision.reason = True, "failures"
        elif self.streak >= self.failure_threshold and can_alert:
            decision.alert, decision.reason = True, "failures"
        elif self.warning_threshold and self.warn_streak >= self.warning_threshold and can_alert:
            decision.alert, decision.reason = True, "warnings"

        if (self.auto_action != "none" and not self.action_taken
                and self.streak >= self.auto_action_threshold
                and (not self.action_issues or verdict.issue in self.action_issues)):
            decision.action = self.auto_action
            decision.alert, decision.reason = True, "failures"     # always tell the user what we did
            self.action_taken = True

        if decision.alert:
            self.last_alert = now
            self.failure_alerted = self.failure_alerted or decision.reason == "failures"
        return decision
