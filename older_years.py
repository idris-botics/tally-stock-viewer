"""The shop keeps ONE TALLY COMPANY PER YEAR. This protects the website while an older year is open, and sends that year's
sales and purchases as history. Used by feeder.py.

To load an old year, someone selects that company in Tally and leaves it open; nothing else is needed. While it is selected:
  * no stock is sent (an old year's stock must never replace today's on the website);
  * its months are read one a cycle, newest first, and pushed marked "older": the website only accepts them for days
    before the current company's own, so they can never change current figures.
Selecting the current company again resumes everything as before.

Only the SELECTED company is ever read. No request names a company: asking TallyPrime for a company that is not loaded
crashes it (seen on 2 December 2026).

Which is "older"? The feeder remembers the company it normally sees (the home company). Another company counts as older
only if its last entry is well before the home company's, or its books begin earlier and it also ends earlier. Anything
unclear (Tally cannot say, no dates, a new year's company) is treated as current, so the stock keeps flowing as before.
"""
import hashlib
import json
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger("feeder")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOME_PATH = os.path.join(BASE_DIR, "data", "company_home.json")
STALE_DAYS = 45                  # a company whose last entry is this much before the home company's is an older one
MAX_MONTHS = 60                  # five years is all the website keeps
SLOW_READ_SECONDS = 15.0
SKIP_AFTER_SLOW = 5
PAUSE_404_SECONDS = 3600
PAUSE_409_SECONDS = 24 * 3600
LOG_AGAIN_SECONDS = 3600
STREAMS = ("sales", "purchases")


def _load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save(path, data):
    temp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1)
        os.replace(temp, path)
    except OSError:
        logger.warning("Company watch: could not save %s", os.path.basename(path))


def _day(text):
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def base_name(name):
    """A company name without its years: "SUPER SEATINGS 25-26" and "Super Seatings (from 1-Apr-24)" are the same shop."""
    text = re.sub(r"\b(from|to|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|fy)[a-z]*\b", " ", (name or "").lower())
    return re.sub(r"[^a-z]+", "", text)


def is_older(info, home):
    last, home_last = info.get("last_entry"), _day(home.get("last_entry"))
    if last is None or home_last is None:
        return False
    if last < home_last - timedelta(days=STALE_DAYS):
        return True
    books, home_books = info.get("books_from"), _day(home.get("books_from"))
    return bool(books and home_books and books < home_books and last < home_last)


class CompanyWatch:
    """Which company is selected: the home (current) one, or an older year?"""

    def __init__(self, reader=None, path=HOME_PATH):
        self.path = path
        self._reader = reader

    @property
    def reader(self):
        if self._reader is None:
            import tally_sales
            self._reader = tally_sales.default_reader()
        return self._reader

    def check(self):
        """("home" or "older", the selected company's info or None, the home record or None). Never raises, and every
        doubt is "home"."""
        import tally_sales
        try:
            info = self.reader.company_dates()
        except Exception:                      # Tally closed, busy or answering oddly: carry on as before
            return "home", None, None
        if not info or not info.get("name") or info.get("last_entry") is None:
            return "home", None, None
        chash = tally_sales.company_hash(info["name"])
        home = _load(self.path)
        if home and home.get("company") != chash and is_older(info, home):
            return "older", info, home
        record = {"company": chash, "base": base_name(info["name"]), "last_entry": info["last_entry"].isoformat(),
                  "books_from": info["books_from"].isoformat() if info.get("books_from") else None}
        if home and home.get("company") == chash:
            record["last_entry"] = max(record["last_entry"], home.get("last_entry") or "")
        elif home:
            logger.info("Company watch: Tally now has another current company selected; it is treated as the current one")
        if record != home:
            _save(self.path, record)
        return "home", info, record


def months_of(info):
    """["2026-03", "2026-02", ...] from the company's last entry back to the start of its books, newest first."""
    last = info["last_entry"]
    first = info.get("books_from") or (last - timedelta(days=365))
    found, year, month = [], last.year, last.month
    while (year, month) >= (first.year, first.month) and len(found) < MAX_MONTHS:
        found.append(f"{year:04d}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return found


class OlderYearSync:
    """Sends one older company's history, one month of one stream per step. `readers` and `pushers` map "sales" and
    "purchases" to a reader (fetch_month, company_name) and a push function."""

    def __init__(self, info, folder=None, readers=None, pushers=None, first_current_day=None, clock=None):
        import sales_sync
        import tally_sales
        self.info = info
        self.company = tally_sales.company_hash(info["name"])
        self.path = os.path.join(folder or os.path.join(BASE_DIR, "data"), f"older_year_{self.company[:12]}.json")
        saved = _load(self.path) or {}
        done = saved.get("done") if isinstance(saved.get("done"), dict) else {}
        self.done = {stream: [m for m in done.get(stream, []) if isinstance(m, str)] for stream in STREAMS}
        self.first_current_day = _day(first_current_day)
        self.clock = clock or sales_sync.RealClock()
        self._readers, self._pushers = readers, pushers
        self._skip, self._fails, self._paused_until, self._said = 0, 0, None, {}

    def _say(self, key, message, *args, level=logging.INFO):
        now = self.clock.monotonic()
        if key not in self._said or now - self._said[key] >= LOG_AGAIN_SECONDS:
            self._said[key] = now
            logger.log(level, message, *args)

    def reader(self, stream):
        if self._readers is None:
            import tally_sales
            self._readers = {name: tally_sales.default_reader(name) for name in STREAMS}
        return self._readers[stream]

    def pusher(self, stream):
        if self._pushers is None:
            import sales_sync
            self._pushers = {name: sales_sync.make_default_pusher(name) for name in STREAMS}
        return self._pushers[stream]

    def waiting(self):
        """[(stream, "YYYY-MM")] still to send: every month of the sales, then of the purchases."""
        return [(stream, month) for stream in STREAMS for month in months_of(self.info) if month not in self.done[stream]]

    def _finish(self, stream, month):
        self.done[stream].append(month)
        self._fails = 0
        _save(self.path, {"done": self.done})

    def _failed(self):
        self._fails += 1
        self._skip = min(2 ** min(self._fails, 6), 60)

    def step(self):
        """Reads and sends at most one month. Returns (stream, month) when it dealt with one, else None."""
        import sales_sync
        import tally_sales
        waiting = self.waiting()
        if not waiting:
            self._say("complete", "Older year: its history has been sent. Select the current company in Tally again.")
            return None
        if self._skip > 0:
            self._skip -= 1
            return None
        now = self.clock.utc_now()
        if self._paused_until and now < self._paused_until:
            return None
        stream, key = waiting[0]
        year, month = sales_sync.parse_month(key)
        started = self.clock.monotonic()
        try:
            lines, _stats = self.reader(stream).fetch_month(year, month)
            still = self.reader(stream).company_name()
        except tally_sales.TallyReadError:
            self._say("tally", "Older year: Tally could not give %s %s; will try again", stream, key)
            self._failed()
            return None
        seconds = self.clock.monotonic() - started
        if still is None or tally_sales.company_hash(still) != self.company:
            return None                          # somebody selected another company during the read: send nothing
        if seconds > SLOW_READ_SECONDS:
            self._skip = SKIP_AFTER_SLOW
        first_day, last_day = sales_sync.month_bounds(year, month)
        if self.first_current_day:               # days the current company has are its own business
            last_day = min(last_day, self.first_current_day - timedelta(days=1))
        lines = [line for line in lines if first_day <= line["day"] <= last_day]
        if not lines:                            # an empty month is never sent: it could only remove things
            self._finish(stream, key)
            return stream, key
        # two years' companies can share voucher identities: the key carries the company too
        lines = [dict(line, voucher_key=hashlib.sha256(f"{self.company}|{line['voucher_key']}".encode()).hexdigest()[:16]) for line in lines]
        for piece_from, piece_to, piece in sales_sync.split_range(lines, first_day, last_day):
            if not piece:
                continue
            payload = {"company": self.company, "from": piece_from.isoformat(), "to": piece_to.isoformat(), "lines": piece, "older": True}
            try:
                status, text = self.pusher(stream)(payload)
            except Exception as exc:
                self._say("net", "Older year: could not reach the website (%s)", type(exc).__name__)
                self._failed()
                return None
            if status == 200:
                continue
            reason = sales_sync.SalesSync._reason(text)
            if status == 404:
                self._paused_until = now + timedelta(seconds=PAUSE_404_SECONDS)
                self._say("404", "Older year: waiting for the website to be updated")
            elif status == 409 and "before the current company" in reason:
                self._say("overlap " + key, "Older year: %s %s overlaps the current company's data and was left out", stream, key)
                self._finish(stream, key)
                return stream, key
            elif status == 409:
                self._paused_until = now + timedelta(seconds=PAUSE_409_SECONDS)
                self._say("409", "Older year: the website refused it: %s", reason, level=logging.WARNING)
            else:
                self._say("http", "Older year: the website answered HTTP %d: %s", status, reason)
                self._failed()
            return None
        logger.info("Older year: %s %s sent %d lines (read %.1f s); %d months to go", stream, key, len(lines), seconds, len(waiting) - 1)
        self._finish(stream, key)
        return stream, key
