"""A small, safe report from the shop PC to the website: which code it runs, what the remote update agent last did, and the
feeder's latest warning. The feeder sends it as the X-Shop-Status header on its normal stock push; the website shows it in the
Stock Management "Sales data" box. Standard library only, and nothing here ever raises: a status report must never get in the
way of a stock push. It holds no token, no .env content and no customer data.
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone

HEADER = "X-Shop-Status"
AGENT_STATUS_FILE = os.path.join("data", "remote_update_status.json")
MAX_HEADER_CHARS = 1500
# key -> longest text kept. Anything not listed is dropped, on both sides.
TEXT_KEYS = {"commit": 12, "checked": 20, "result": 16, "note": 160, "when": 20, "key": 80, "problem": 200}
RESULTS = ("ok", "failed", "rejected", "waiting")
IST = timezone(timedelta(hours=5, minutes=30))
SILENT_AGENT_SECONDS = 3600           # the agent looks every 10 minutes


def head_commit(base_dir):
    """The short hash of the checked-out commit, read from .git directly (no git program needed). "" when unknown."""
    try:
        git_dir = os.path.join(base_dir, ".git")
        with open(os.path.join(git_dir, "HEAD"), encoding="utf-8") as handle:
            head = handle.read().strip()
        if not head.startswith("ref:"):
            return head[:7]
        ref = head[4:].strip()
        try:
            with open(os.path.join(git_dir, *ref.split("/")), encoding="utf-8") as handle:
                return handle.read().strip()[:7]
        except FileNotFoundError:
            with open(os.path.join(git_dir, "packed-refs"), encoding="utf-8") as handle:
                for line in handle:
                    parts = line.split()
                    if len(parts) == 2 and parts[1] == ref:
                        return parts[0][:7]
    except Exception:
        pass
    return ""


def last_problem(base_dir, tail_bytes=20000):
    """The newest WARNING or ERROR line near the end of logs/feeder.log, or ""."""
    try:
        with open(os.path.join(base_dir, "logs", "feeder.log"), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - tail_bytes))
            lines = handle.read().decode("utf-8", "replace").splitlines()
        for line in reversed(lines):
            if re.search(r"\b(WARNING|ERROR|CRITICAL)\b", line):
                return line.strip()
    except Exception:
        pass
    return ""


def clean(data):
    """Only the known keys, each cut to its limit; "release" only as a small non-negative whole number. None when nothing is left."""
    if not isinstance(data, dict):
        return None
    out = {}
    for key, limit in TEXT_KEYS.items():
        value = data.get(key)
        if isinstance(value, str):
            value = "".join(ch if ch.isprintable() else " " for ch in value).strip()[:limit]
            if value:
                out[key] = value
    release = data.get("release")
    if isinstance(release, int) and not isinstance(release, bool) and 0 <= release < 10 ** 9:
        out["release"] = release
    if out.get("result") not in RESULTS:
        out.pop("result", None)
    return out or None


def header_value(base_dir):
    """The header text the feeder sends: plain ASCII JSON on one line. "" when there is nothing to say or anything goes wrong."""
    try:
        data = {}
        try:
            with open(os.path.join(base_dir, AGENT_STATUS_FILE), encoding="utf-8") as handle:
                agent = json.load(handle)
            if isinstance(agent, dict):
                data.update(agent)
        except (OSError, ValueError):
            pass
        data["commit"] = head_commit(base_dir)
        data["problem"] = last_problem(base_dir)
        report = clean(data)
        if not report:
            return ""
        text = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
        while len(text) > MAX_HEADER_CHARS and report.get("problem"):
            report["problem"] = report["problem"][:len(report["problem"]) // 2]
            text = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
        return text if len(text) <= MAX_HEADER_CHARS else ""
    except Exception:
        return ""


def parse_header(text):
    """The website's side: the cleaned report, or None for anything missing, too long or not understood."""
    try:
        if not text or len(text) > MAX_HEADER_CHARS:
            return None
        return clean(json.loads(text))
    except Exception:
        return None


def _moment(text):
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _ist(moment):
    return moment.astimezone(IST).strftime("%Y-%m-%d %H:%M")


def lines_for_page(report, received_epoch):
    """The sentences shown to the admin, with times in India time. `received_epoch` is when the website got the report."""
    received = datetime.fromtimestamp(received_epoch, timezone.utc)
    lines = ["Shop PC: version %s, as of the push at %s." % (report.get("commit") or "unknown", _ist(received))]
    result, release = report.get("result"), report.get("release")
    if result:
        word = {"ok": "applied OK", "failed": "FAILED", "rejected": "was REJECTED", "waiting": "is waiting"}[result]
        text = "Remote update: " + ("release %d %s" % (release, word) if release else word)
        when = _moment(report.get("when"))
        if when:
            text += " (%s)" % _ist(when)
        if report.get("note"):
            text += ": " + report["note"]
        lines.append(text + ".")
    checked = _moment(report.get("checked"))
    if checked:
        lines.append(("The shop last looked for updates at %s. %s" % (_ist(checked), report.get("key", ""))).strip())
        silent = (received - checked).total_seconds()
        if silent > SILENT_AGENT_SECONDS:
            lines.append("WARNING: the shop has not looked for updates for %d hours. Check the TallyRemoteUpdate task." % (silent // 3600))
    if report.get("problem"):
        lines.append("Latest feeder warning: " + report["problem"])
    return lines
