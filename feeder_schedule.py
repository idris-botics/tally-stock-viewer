"""The feeder's rules for WHEN to read Tally's masters (car list and hierarchy) again, and what counts as a sane answer.

Pure logic: no Tally, no network, no files, no import of app.py. Every clock is passed in, so the tests move time by hand.
feeder.py does the real work (the Tally requests, the saving, the push); this file only decides.

The 26 Dec 2026 incident: Tally was still opening the company and answered the car list and the stock-item master with EMPTY
lists. The feeder kept the empty car list and sent it for ~8 hours; the website refused every push. The rules below:
  * master_is_sane      an empty list, or one under half of the last good list, is not believed;
  * EarlyRetry          after such an answer the feeder asks again in 5, 10, 20, 40, 60 minutes (then every 60) until it is sane;
  * wait_until_ready    at startup it waits (up to 5 minutes) until Tally has a company and stock items;
  * refusal_reason /    a push the website refused because of the lists makes the feeder reload them, never in a tight loop;
    RefusedPushWatch
  * WebsiteRequest      a reload asked for on the website's System page: taken once, one at a time, and its result reported back;
  * RefreshPlan         puts those together with the manual flag and the periodic refresh.
"""
import json
import time

KEEP_PERCENT = 50                                # a list under this share of the last good one is not believed
EARLY_RETRY_MINUTES = (5, 10, 20, 40, 60)        # gaps between early retries; the last one repeats
READY_WAIT_SECONDS = 300
READY_STEP_SECONDS = 15
REFUSAL_WORDS = ("car_master", "hierarchy")      # a refusal that names one of these is about the lists


def master_is_sane(new_count, last_good_count, keep_percent=KEEP_PERCENT):
    """False when Tally's list is empty, or under keep_percent of the last good list. With no last good list (a first install)
    nothing is rejected: there is nothing better to keep."""
    if not last_good_count:
        return True
    return new_count > 0 and new_count * 100 >= last_good_count * keep_percent


def parse_minutes(text, default=EARLY_RETRY_MINUTES):
    """"5,10,20" -> (5.0, 10.0, 20.0). Anything unreadable, empty or not above zero gives the default."""
    try:
        values = tuple(float(part) for part in str(text).split(",") if part.strip())
    except ValueError:
        return default
    return values if values and all(value > 0 for value in values) else default


class _Gaps:
    """The next gap in a list of minutes; the last one repeats."""

    def __init__(self, steps):
        self.steps = tuple(steps)
        self.used = 0

    def next(self):
        minutes = self.steps[min(self.used, len(self.steps) - 1)]
        self.used += 1
        return _clean(minutes)

    def reset(self):
        self.used = 0


def _clean(minutes):
    return int(minutes) if float(minutes).is_integer() else minutes


class EarlyRetry:
    """After lists Tally answered badly: when the next full refresh is due. Good lists end it."""

    def __init__(self, steps=EARLY_RETRY_MINUTES, clock=time.monotonic):
        self.clock = clock
        self._gaps = _Gaps(steps)
        self.due_at = None

    @property
    def pending(self):
        return self.due_at is not None

    def lists_bad(self):
        """Schedules the next retry; returns its gap in minutes."""
        gap = self._gaps.next()
        self.due_at = self.clock() + gap * 60
        return gap

    def lists_good(self):
        self._gaps.reset()
        self.due_at = None

    def due(self):
        return self.due_at is not None and self.clock() >= self.due_at


def wait_until_ready(probe, total_seconds=READY_WAIT_SECONDS, step_seconds=READY_STEP_SECONDS, clock=time.monotonic, sleep=time.sleep):
    """Looks every step_seconds until probe() is true, for at most total_seconds. A probe that raises counts as 'not ready'.
    Returns (ready, seconds waited). total_seconds <= 0 does not look at all and reports ready."""
    if total_seconds <= 0:
        return True, 0
    started = clock()
    while True:
        try:
            ready = bool(probe())
        except Exception:
            ready = False
        waited = clock() - started
        if ready:
            return True, waited
        if waited >= total_seconds:
            return False, waited
        sleep(max(0.0, min(step_seconds, total_seconds - waited)))


def refusal_reason(status, body):
    """The website's reason when it refused a push because of the car or hierarchy lists (HTTP 422 with "refused": true and a
    reason that names car_master or hierarchy), else None."""
    if status != 422 or not isinstance(body, dict) or body.get("refused") is not True:
        return None
    reason = body.get("error")
    if not isinstance(reason, str):
        return None
    lowered = reason.lower()
    return reason[:200] if any(word in lowered for word in REFUSAL_WORDS) else None


class RefusedPushWatch:
    """Lets the feeder reload the lists when the website refused a push, but not again and again: 5, 10, 20, 40, 60 minutes
    apart, back to 5 once a push is accepted."""

    def __init__(self, steps=EARLY_RETRY_MINUTES, clock=time.monotonic):
        self.clock = clock
        self._gaps = _Gaps(steps)
        self.next_ok = None

    def allowed(self):
        return self.next_ok is None or self.clock() >= self.next_ok

    def reload_started(self):
        gap = self._gaps.next()
        self.next_ok = self.clock() + gap * 60
        return gap

    def accepted(self):
        self._gaps.reset()
        self.next_ok = None


WEBSITE_REASON = "requested from website"
REPORT_REASON_MAX = 120


class WebsiteRequest:
    """A reload asked for on the website's System page. The website offers a request id in the answer to a push; offered() says
    whether to start one (never for garbage, for the id already handled, or while another one is still running). When the refresh is over,
    finished() keeps the result and header() gives the text to send with the next push until delivered() says the website has it."""

    def __init__(self):
        self.pending = None          # the id being worked on
        self.last_id = None          # the last id taken: the website offering it again (a lost answer) does not start it again
        self._report = None

    def offered(self, value):
        if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 10 ** 9:
            return False
        if value == self.last_id or self.pending is not None:
            return False
        self.pending = self.last_id = value
        return True

    def finished(self, state, cars=None, items=None, reason=None):
        """state: "done" (with the counts) or "failed" (with a short reason)."""
        if self.pending is None:
            return
        report = {"id": self.pending, "state": state}
        if state == "done":
            report.update(cars=int(cars or 0), items=int(items or 0))
        else:
            clean = "".join(ch for ch in str(reason or "") if ch.isprintable()).strip()
            report["reason"] = clean[:REPORT_REASON_MAX] or "no reason given"
        self._report = report
        self.pending = None

    def header(self):
        return json.dumps(self._report, separators=(",", ":")) if self._report else ""

    def delivered(self):
        self._report = None


class RefreshPlan:
    """Which full refresh is due now, and why. reason() gives the answer (None = none); refreshed() and push_result() feed it.
    Order: startup, the shop's manual flag, a reload asked for on the website, a refused push, an early retry, the periodic refresh."""

    def __init__(self, full_interval_seconds, clock=time.monotonic, steps=EARLY_RETRY_MINUTES):
        self.clock = clock
        self.full_interval = full_interval_seconds
        self.last_done = None               # when the last refresh that counts for the periodic rhythm finished
        self.early = EarlyRetry(steps, clock)
        self.refusals = RefusedPushWatch(steps, clock)
        self.pending = None
        self.website = False

    def website_asked(self):
        self.website = True

    def reason(self, manual_flag):
        if self.last_done is None:
            return "startup"
        if manual_flag:
            return "manual"
        if self.website:
            return WEBSITE_REASON
        if self.pending:
            return self.pending
        if self.early.due():
            return "early retry"
        if self.clock() - self.last_done >= self.full_interval:
            return "timer"
        return None

    def refreshed(self, sane, resets_timer=True, reason=None):
        """A full refresh finished without an error. `sane` is False when a guard kept an old list instead of Tally's answer.
        `reason` is why it ran: only a refresh that was asked for on the website settles that request."""
        if resets_timer:
            self.last_done = self.clock()
        if reason == WEBSITE_REASON:
            self.website = False
        self.pending = None
        if sane:
            self.early.lists_good()
        else:
            self.early.lists_bad()

    def website_failed(self):
        """The refresh asked for on the website could not run (an error): it is not retried in a loop; the report says it failed."""
        self.website = False

    def push_result(self, status, body):
        """The website's answer to a push. Returns the reason when the feeder should reload the lists now (never in a tight loop)."""
        if status == 200:
            self.refusals.accepted()
            return None
        reason = refusal_reason(status, body)
        if reason is None or not self.refusals.allowed():
            return None
        self.refusals.reload_started()
        self.pending = "refused push"
        return reason
