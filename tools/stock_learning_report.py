"""Prints the stock page's learning report from a database file, read-only.

    python tools/stock_learning_report.py PATH_TO_DB

PATH_TO_DB is a copy of the website's database (for example one restored from the nightly backup). The file is opened
read-only and nothing in it is changed. The same report is on the site at /admin/stock_mgmt/learning_report."""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import stock_learning  # noqa: E402

NEEDED = ("stock_advice_log", "stock_action_log", "restock_orders", "sales_lines")


def main(argv):
    if len(argv) != 2 or argv[1] in ("-h", "--help"):
        print(__doc__.strip())
        return 2
    path = os.path.abspath(argv[1])
    if not os.path.isfile(path):
        print("No such file: " + path)
        return 2
    conn = sqlite3.connect("file:" + path.replace("\\", "/") + "?mode=ro", uri=True)
    try:
        have = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        missing = [name for name in NEEDED if name not in have]
        if missing:
            print("This database has no " + ", ".join(missing) + ". Run it from a copy made after the learning log was added.")
            return 1
        print(stock_learning.format_report(stock_learning.build_report(conn)))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
