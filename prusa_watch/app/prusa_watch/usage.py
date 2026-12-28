"""Persistent token and cost counter: per print, per month and in total (survives restarts and updates)."""
import json
import logging
import os
from datetime import datetime
from typing import Optional

log = logging.getLogger(__name__)

TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens")
MAX_JOBS = 100        # newest prints kept in the file


def new_bucket() -> dict:
    return {"checks": 0, "confirmations": 0, **{k: 0 for k in TOKEN_KEYS}, "cost_usd": 0.0, "unpriced_calls": 0}


def tokens(bucket: dict) -> int:
    """All tokens of a bucket: uncached input, cache writes, cache reads and output."""
    return sum(bucket.get(k, 0) for k in TOKEN_KEYS)


class UsageLog:
    """Counts what the API reports as used. `path` empty = in memory only."""

    def __init__(self, path: str = ""):
        self.path = path
        self._warned = False
        self.data = self._load()

    def _load(self) -> dict:
        fresh = {"since": datetime.now().isoformat(timespec="seconds"), "total": new_bucket(), "months": {}, "jobs": []}
        if not self.path or not os.path.isfile(self.path):
            return fresh
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            return {"since": str(raw["since"]), "total": {**new_bucket(), **raw["total"]},
                    "months": {k: {**new_bucket(), **v} for k, v in raw["months"].items()},
                    "jobs": [{**new_bucket(), **j} for j in raw["jobs"]]}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.warning("Usage counter %s is unreadable, starting at zero (old file kept as .bad): %s", self.path, e)
            try:
                os.replace(self.path, self.path + ".bad")
            except OSError:
                pass
            return fresh

    def _save(self) -> None:
        if not self.path:
            return
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)
            self._warned = False
        except OSError as e:
            if not self._warned:
                log.warning("Could not save the usage counter: %s", e)
                self._warned = True

    def add(self, usage: dict, now: float, job_id=None, confirmation: bool = False) -> None:
        month = datetime.fromtimestamp(now).strftime("%Y-%m")
        buckets = [self.data["total"], self.data["months"].setdefault(month, new_bucket())]
        if job_id is not None:
            jobs = self.data["jobs"]
            if not jobs or jobs[-1].get("job_id") != job_id:
                jobs.append({"job_id": job_id, "start": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                             **new_bucket()})
                del jobs[:-MAX_JOBS]
            buckets.append(jobs[-1])
        cost = usage.get("cost_usd")
        for b in buckets:
            b["confirmations" if confirmation else "checks"] += 1
            for k in TOKEN_KEYS:
                b[k] += usage.get(k, 0) or 0
            if cost is None:
                b["unpriced_calls"] += 1          # model without a known price: tokens count, cost does not
            else:
                b["cost_usd"] = round(b["cost_usd"] + cost, 6)
        self._save()

    @property
    def total(self) -> dict:
        return self.data["total"]

    def month(self, now: float) -> dict:
        return self.data["months"].get(datetime.fromtimestamp(now).strftime("%Y-%m")) or new_bucket()

    def last_job(self, job_id=None) -> Optional[dict]:
        """Newest print; with job_id only if it is that print."""
        jobs = self.data["jobs"]
        if not jobs or (job_id is not None and jobs[-1].get("job_id") != job_id):
            return None
        return jobs[-1]
