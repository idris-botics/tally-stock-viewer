"""Reads an Excel file of orders made outside the website, for the Ordered tab (Stock Management > Import from Excel).

Pure functions: no database, no web request. The sheet needs a heading row with an item column and a quantity column;
the order date, expected date and note columns are optional. The site's own two Excel downloads can be read back."""
import io
import re
import zipfile
from datetime import date, datetime

MAX_FILE_BYTES = 1500000
MAX_UNPACKED_BYTES = 30000000        # an .xlsx is a zip: refuse one that unpacks far bigger than any order sheet
MAX_ROWS = 5000
MAX_COLUMNS = 30
MAX_ORDERS = 2000
MAX_QTY = 100000
MAX_NAME = 300
MAX_NOTE = 200
MAX_SKIPPED_SHOWN = 50
HEADING_ROWS = 30                    # the heading row must be among the first this many

COLUMNS = {                          # what a heading may be called, best first
    "item": ("item", "item name", "name of item", "design", "design name", "stock item", "particulars", "product", "product name", "description", "name"),
    "qty": ("quantity", "qty", "quantity ordered", "qty ordered", "ordered quantity", "ordered qty", "order quantity", "order qty", "pieces", "pcs", "nos", "qnty"),
    "ordered_on": ("ordered on", "order date", "ordered date", "date ordered", "date of order", "date"),
    "expected": ("expected", "expected date", "expected on", "expected arrival", "delivery date", "due date", "due"),
    "note": ("note", "notes", "remarks", "remark", "comment", "comments"),
}
_QTY_TEXT = re.compile(r"\s*(\d{1,6})\s*(?:pcs?|nos?|pieces?|sets?)?\.?\s*", re.IGNORECASE)
_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y", "%d-%b-%Y", "%d-%b-%y", "%d %b %Y", "%d %B %Y")
_NOT_ITEMS = re.compile(r"(?:grand )?total\b.*|\d+ items?", re.IGNORECASE)


class ImportProblem(Exception):
    """The file cannot be used; the message is safe to show."""


def _heading(value):
    return " ".join(re.sub(r"[^a-z]+", " ", str(value or "").lower()).split())


def _find_columns(row):
    """{field: column index} when the row is a heading row (it names an item and a quantity column), else None."""
    names = [_heading(cell) for cell in row]
    found = {}
    for field, accepted in COLUMNS.items():
        for wanted in accepted:
            if wanted in names and names.index(wanted) not in found.values():
                found[field] = names.index(wanted)
                break
    return found if "item" in found and "qty" in found else None


def _quantity(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str):
        match = _QTY_TEXT.fullmatch(value)
        value = int(match.group(1)) if match else None
    return value if isinstance(value, int) and 1 <= value <= MAX_QTY else None


def parse_date(value):
    """A date from an Excel date cell or from text written day first (31/12/2026, 31-Dec-26) or as 2026-12-31."""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value if value.year >= 2020 else None
    if not isinstance(value, str):
        return None
    for form in _DATE_FORMATS:
        try:
            found = datetime.strptime(value.strip(), form).date()
        except ValueError:
            continue
        return found if found.year >= 2020 else None
    return None


def _open(data):
    if len(data) > MAX_FILE_BYTES:
        raise ImportProblem("The file is too big. An order sheet should be under 1.5 MB.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > MAX_UNPACKED_BYTES:
                raise ImportProblem("The file is too big. Copy just the orders into a new sheet.")
    except zipfile.BadZipFile:
        raise ImportProblem("That is not an .xlsx file. In Excel use Save As and choose Excel Workbook (.xlsx).")
    import openpyxl
    try:
        return openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise ImportProblem("The file could not be read. In Excel use Save As, choose Excel Workbook (.xlsx), and try again.")


def _rows(sheet):
    if hasattr(sheet, "reset_dimensions"):
        sheet.reset_dimensions()             # some programs write a wrong size for the sheet
    return sheet.iter_rows(min_row=1, max_row=MAX_ROWS + 1, max_col=MAX_COLUMNS, values_only=True)


def read_orders(data, today):
    """{"sheet", "columns", "lines": [{"row", "name", "qty", "ordered_on", "expected_date", "note", "warnings"}],
    "skipped": [{"row", "why"}], "skipped_count"} from the first sheet that has the two needed columns."""
    book = _open(data)
    try:
        for sheet in book.worksheets:
            columns, headings, lines, skipped = None, {}, [], []
            for number, row in enumerate(_rows(sheet), start=1):
                if columns is None:
                    columns = _find_columns(row)
                    if columns is not None:
                        headings = {field: str(row[index]).strip() for field, index in columns.items()}
                    elif number >= HEADING_ROWS:
                        break
                    continue

                def cell(field):
                    index = columns.get(field)
                    return row[index] if index is not None and index < len(row) else None

                raw = cell("item")
                name = " ".join(str(raw).split()) if raw is not None else ""
                if not name and cell("qty") in (None, ""):
                    continue                                    # an empty line
                if number > MAX_ROWS:
                    raise ImportProblem(f"The sheet has more than {MAX_ROWS} rows. Split it into smaller files.")
                if not name:
                    skipped.append({"row": number, "why": "no item name"})
                    continue
                if _NOT_ITEMS.fullmatch(name):
                    continue                                    # a totals line
                qty = _quantity(cell("qty"))
                if len(name) > MAX_NAME or qty is None:
                    skipped.append({"row": number, "why": "the name is too long" if len(name) > MAX_NAME else f"no usable quantity for {name[:60]}"})
                    continue
                warnings, dates = [], {}
                for field, label in (("ordered_on", "order date"), ("expected", "expected date")):
                    value = cell(field)
                    found = parse_date(value)
                    if found is None and value not in (None, ""):
                        warnings.append(f"the {label} could not be read and was left out")
                    dates[field] = found
                if dates["ordered_on"] and dates["ordered_on"] > today:
                    warnings.append("the order date is in the future, so today is used")
                    dates["ordered_on"] = None
                note = " ".join(str(cell("note") or "").split())
                if len(note) > MAX_NOTE:
                    note = note[:MAX_NOTE]
                    warnings.append("the note was shortened")
                lines.append({"row": number, "name": name, "qty": qty,
                              "ordered_on": (dates["ordered_on"] or today).isoformat(),
                              "expected_date": dates["expected"].isoformat() if dates["expected"] else None,
                              "note": note, "warnings": warnings})
                if len(lines) > MAX_ORDERS:
                    raise ImportProblem(f"The sheet has more than {MAX_ORDERS} order lines. Split it into smaller files.")
            if columns is not None:
                lines = _add_together(lines)
                if not lines and not skipped:
                    raise ImportProblem("The sheet has headings but no orders under them.")
                return {"sheet": sheet.title, "columns": headings, "lines": lines, "skipped": skipped[:MAX_SKIPPED_SHOWN],
                        "skipped_count": len(skipped)}
        plain = _read_plain(book.worksheets[0], today) if book.worksheets else None
        if plain is not None:
            return plain
        raise ImportProblem("Could not find the headings. The sheet needs one column headed Item and one headed Quantity.")
    finally:
        book.close()


def _read_plain(sheet, today):
    """The shop's usual order sheet, without headings: the order date alone on a row, then one row per design with its
    name and how many, and the total at the bottom with no name. A date row applies to the rows under it. None when any
    row does not fit this shape, so a sheet that is something else is never half read."""
    lines, skipped, ordered_on = [], [], None
    for number, row in enumerate(_rows(sheet), start=1):
        cells = [value for value in row if value not in (None, "") and not (isinstance(value, str) and not value.strip())]
        if not cells:
            continue
        if number > MAX_ROWS:
            raise ImportProblem(f"The sheet has more than {MAX_ROWS} rows. Split it into smaller files.")
        if len(cells) > 2:
            return None
        first = cells[0]
        if len(cells) == 1 and parse_date(first) is not None:
            ordered_on = parse_date(first)
            continue
        if len(cells) == 1 and not isinstance(first, str) and _quantity(first) is not None:
            continue                                                   # the total, with no name
        if not isinstance(first, str) or parse_date(first) is not None:
            return None
        name = " ".join(first.split())
        if _NOT_ITEMS.fullmatch(name):
            continue
        qty = _quantity(cells[1]) if len(cells) == 2 else None
        if qty is None and len(cells) == 2 and isinstance(cells[1], str) and _QTY_TEXT.fullmatch(cells[1]) is None:
            return None                                                # two words side by side: headings we do not know
        if len(name) > MAX_NAME or qty is None:
            skipped.append({"row": number, "why": "the name is too long" if len(name) > MAX_NAME else f"no usable quantity for {name[:60]}"})
            continue
        warnings, day = [], ordered_on
        if day and day > today:
            warnings.append("the order date is in the future, so today is used")
            day = None
        lines.append({"row": number, "name": name, "qty": qty, "ordered_on": (day or today).isoformat(), "expected_date": None,
                      "note": "", "warnings": warnings})
        if len(lines) > MAX_ORDERS:
            raise ImportProblem(f"The sheet has more than {MAX_ORDERS} order lines. Split it into smaller files.")
    if not lines:
        return None
    return {"sheet": sheet.title, "columns": {}, "lines": _add_together(lines), "skipped": skipped[:MAX_SKIPPED_SHOWN],
            "skipped_count": len(skipped)}


def _add_together(lines):
    """The same item written twice with the same dates is one order of the two quantities."""
    merged, found = [], {}
    for line in lines:
        slot = (line["name"].upper(), line["ordered_on"], line["expected_date"])
        first = found.get(slot)
        if first is None or first["qty"] + line["qty"] > MAX_QTY:
            found[slot] = line
            merged.append(line)
            continue
        first["qty"] += line["qty"]
        first["note"] = "; ".join(part for part in dict.fromkeys((first["note"], line["note"])) if part)[:MAX_NOTE]
        first["warnings"].append(f"row {line['row']} was the same item, so the quantities were added together")
    return merged


# ------------------------------------------------------------------------------------------------ matching names
def loose_key(key):
    """A name without spaces or punctuation: I-20 (2020) and I20 2020 become the same."""
    return re.sub(r"[^A-Z0-9]+", "", key.upper())


def _words(key):
    return set(re.findall(r"[A-Z]+|\d+", key.upper()))


class NameFinder:
    """Finds the website's design for a name typed in a sheet. Only an exact name, or one that differs in spaces and
    punctuation alone (and fits just one design), is linked by itself. Everything else is only SUGGESTED: designs here
    often differ by a single colour code, so guessing would link orders to the wrong design."""

    def __init__(self, names):
        """`names` = {item_key: display name}"""
        self.names = names
        self.loose = {}
        for key in names:
            self.loose.setdefault(loose_key(key), []).append(key)
        self._index = None

    def find(self, key):
        """(item_key or None, "exact" | "close" | "none")"""
        if key in self.names:
            return key, "exact"
        same = self.loose.get(loose_key(key), [])
        if len(same) == 1 and loose_key(key):
            return same[0], "close"
        return None, "none"

    def suggest(self, key, limit=3):
        """Up to `limit` design keys that share the most telling words with `key`, best first."""
        if self._index is None:
            self._index, self._sizes = {}, {}
            for other in self.names:
                words = _words(other)
                self._sizes[other] = words
                for word in words:
                    self._index.setdefault(word, []).append(other)
        wanted = _words(key)
        if not wanted:
            return []
        weight = lambda word: 1.0 / (1 + len(self._index.get(word, ()))) ** 0.5      # a rare word says more than "BLACK"
        candidates = set()
        for word in sorted(wanted, key=lambda w: len(self._index.get(w, ())) or 10 ** 9)[:4]:
            candidates.update(self._index.get(word, ())[:400])
        scored = []
        for other in candidates:
            words = self._sizes[other]
            shared = sum(weight(w) for w in wanted & words)
            score = shared / max(1e-9, sum(weight(w) for w in wanted | words))
            if score >= 0.35:
                scored.append((-score, other))
        return [other for _score, other in sorted(scored)[:limit]]
