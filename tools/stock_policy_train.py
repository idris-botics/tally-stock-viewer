"""Learns the three weights of stock_policy.py again from a COPY of the site's database, and says honestly how good they are.

    python tools/stock_policy_train.py PATH_TO_DB_COPY

Read-only, no extra packages, nothing leaves the computer. It never changes stock_policy.py: it prints the weights, and a person
decides. For every week in the books it rebuilds what was in stock (today's stock, less what was bought since, plus what was
sold since) and asks which designs sold in the 30 days after. The weights are learned only from designs that were in stock, since
an empty shelf hides demand. Each test period is scored with weights learned only from the weeks before it."""
import math
import os
import sqlite3
import sys
from bisect import bisect_left
from collections import defaultdict
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import stock_policy as policy  # noqa: E402

AHEAD = 30


class Book:
    """One design's days and running totals."""

    def __init__(self, days):
        self.days = sorted(days)
        self.units = [days[d] for d in self.days]
        self.total = [0]
        for n in self.units:
            self.total.append(self.total[-1] + n)

    def between(self, start, end):
        return self.total[bisect_left(self.days, end)] - self.total[bisect_left(self.days, start)]

    def count(self, start, end):
        return bisect_left(self.days, end) - bisect_left(self.days, start)

    def recent(self, today):
        first, last = bisect_left(self.days, today - 90), bisect_left(self.days, today)
        return sum(policy.recent_weight(self.units[i], today - self.days[i]) for i in range(first, last))


def read_books(conn):
    sold, bought, net = (defaultdict(lambda: defaultdict(int)) for _ in range(3))
    for table, plus, sign in (("sales_lines", "sale", -1), ("purchase_lines", "purchase", 1)):
        for key, day, kind, qty in conn.execute("SELECT item_key, day, kind, qty FROM " + table):
            when = date.fromisoformat(day).toordinal()
            net[key][when] += sign * (qty if kind == plus else -qty)
            if kind == plus:
                (sold if plus == "sale" else bought)[key][when] += qty
    stock = dict(conn.execute("SELECT item_key, qty FROM stock_state").fetchall())
    empty = Book({})
    return {key: (Book(sold[key]), Book(bought[key]) if key in bought else empty, Book(net[key]), stock.get(key, 0)) for key in list(sold)}


def cases_of(books, first, last):
    """(day, in stock, features, sold after, bought after, on the plain list) for every design and week."""
    found = []
    for today in range(last - AHEAD + 1, first + 150, -7):
        for sold, bought, net, stock in books.values():
            days = sold.count(today - 365, today)
            if not days:
                continue
            held = stock - (net.total[-1] - net.total[bisect_left(net.days, today)])
            x = policy.features(sold.recent(today), days, bought.count(today - 365, today))
            plain = sold.between(today - 90, today) >= 3 and sold.count(today - 90, today) >= 2
            found.append((today, held, x, sold.between(today, today + AHEAD) > 0, bought.count(today, today + AHEAD) > 0, plain))
    return found


def learn(cases, rounds=12, ridge=1.0):
    """Logistic regression by Newton's method: four numbers, so plain Python is enough."""
    w = [0.0] * 4
    for _ in range(rounds):
        grad, hess = [0.0] * 4, [[0.0] * 4 for _ in range(4)]
        for case in cases:
            x = (1.0,) + case[2]
            p = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, sum(a * b for a, b in zip(w, x))))))
            for i in range(4):
                grad[i] += (case[3] - p) * x[i]
                for j in range(4):
                    hess[i][j] += p * (1 - p) * x[i] * x[j]
        for i in range(1, 4):
            grad[i] -= ridge * w[i]
            hess[i][i] += ridge
        m = [row[:] + [g] for row, g in zip(hess, grad)]                # solve hess * step = grad
        for i in range(4):
            pivot = max(range(i, 4), key=lambda r: abs(m[r][i]))
            m[i], m[pivot] = m[pivot], m[i]
            m[i] = [v / m[i][i] for v in m[i]]
            for r in range(4):
                if r != i:
                    m[r] = [a - m[r][i] * b for a, b in zip(m[r], m[i])]
        w = [a + row[4] for a, row in zip(w, m)]
    return dict(zip(("base", "recent", "days", "buys"), w))


def score(case, weights):
    x = case[2]
    return 1.0 / (1.0 + math.exp(-(weights["base"] + weights["recent"] * x[0] + weights["days"] * x[1] + weights["buys"] * x[2])))


def percent(cases, index):
    return "%3.0f%%" % (100.0 * sum(c[index] for c in cases) / len(cases)) if cases else " n/a"


def main(path):
    conn = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path).replace("\\", "/"), uri=True)
    books = read_books(conn)
    first, last = (date.fromisoformat(d).toordinal() for d in conn.execute(
        "SELECT MAX(s, p), MIN(t, u) FROM (SELECT (SELECT MIN(day) FROM sales_lines) s, (SELECT MIN(day) FROM purchase_lines) p, "
        "(SELECT MAX(day) FROM sales_lines) t, (SELECT MAX(day) FROM purchase_lines) u)").fetchone())
    cases = cases_of(books, first, last)
    weeks = sorted({c[0] for c in cases})
    if len(weeks) < 30:
        print("Only %d usable weeks: too few to learn from." % len(weeks))
        return 1
    held = [c for c in cases if c[1] >= 1]
    print("%d weeks, %d cases, %d of them in stock\n" % (len(weeks), len(cases), len(held)))
    print("TESTED ON LATER WEEKS (weights learned only from the weeks before; designs with 1 or none left)")
    tested, shelf, step = [], [], max(1, (len(weeks) - 15) // 5)
    for start in range(15, len(weeks) - step + 1, step):
        a, b = weeks[start], weeks[min(start + step, len(weeks) - 1)]
        w = learn([c for c in held if c[0] + AHEAD <= a])
        test = [c for c in cases if a <= c[0] < b]
        tested += [(score(c, w), c) for c in test if c[1] <= 1]
        shelf += [(score(c, w), c) for c in test if c[1] >= 2]
        by_plain = by_chance = plain_n = 0
        for week in {c[0] for c in test}:
            now = [(score(c, w), c) for c in test if c[0] == week and c[1] <= 1]
            size = sum(c[5] for _p, c in now)
            plain_n += size
            by_plain += sum(c[4] for _p, c in now if c[5])
            by_chance += sum(c[4] for _p, c in sorted(now, key=lambda pair: -pair[0])[:size])
        print("  from %s: of a list of the same length, bought again within 30 days: 3-sold rule %.0f%%, by chance %.0f%%   weights %s" % (
            date.fromordinal(a), 100.0 * by_plain / max(1, plain_n), 100.0 * by_chance / max(1, plain_n), {k: round(v, 2) for k, v in w.items()}))
    print("\nBY VERDICT (list = 3 or more sold in 90 days, or a chance of %d%% and more)" % (100 * policy.ADD_FROM))
    listed = [(p, c) for p, c in tested if c[5] or p >= policy.ADD_FROM]
    count = max(1, len({c[0] for _p, c in tested}))
    for name in policy.VERDICTS:
        group = [c for p, c in listed if policy.verdict(p) == name]
        print("  %-6s %5.1f a week, sold in 30 days %s, bought again %s" % (name, len(group) / float(count), percent(group, 3), percent(group, 4)))
    print("\nWHAT IT SAID AND WHAT HAPPENED (designs with 2 or more in stock)")
    for low in range(0, 10):
        group = [(p, c) for p, c in shelf if low <= p * 10 < low + 1]
        if group:
            print("  said %2.0f%%, sold %s   (%d cases)" % (100 * sum(p for p, _c in group) / len(group), percent([c for _p, c in group], 3), len(group)))
    print("\nWEIGHTS FROM EVERYTHING: %s\nin use now (%s):       %s" % ({k: round(v, 3) for k, v in learn(held).items()}, policy.VERSION, policy.WEIGHTS))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or not os.path.isfile(sys.argv[1]):
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
