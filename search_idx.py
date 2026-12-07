"""Search the tables in downloaded _IDX.pdf files for a name and save the matching rows to CSV."""

import argparse
import csv
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

NAME_COLUMN = "Nume"
# Cells start slightly to the left of their header text.
COLUMN_MARGIN = 5.0
# Wrapped lines inside one cell are separated by a few points; table rows by much more.
WRAP_GAP = 5.0
ROW_TOLERANCE = 3.0


@dataclass
class TextLine:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


def normalize_for_search(text: str) -> str:
    """Normalize case, diacritics, and whitespace for matching."""
    normalized: list[str] = []
    for character in text:
        for item in unicodedata.normalize("NFKD", character).casefold():
            if unicodedata.category(item) == "Mn":
                continue
            if item.isspace():
                if normalized and normalized[-1] != " ":
                    normalized.append(" ")
            else:
                normalized.append(item)
    return "".join(normalized).strip()


def page_lines(page) -> list[TextLine]:
    lines: list[TextLine] = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            text = "".join(span["text"] for span in line["spans"])
            if text.strip():
                lines.append(TextLine(text, *line["bbox"]))
    return lines


def page_words(page) -> list[TextLine]:
    return [TextLine(text, x0, y0, x1, y1) for x0, y0, x1, y1, text, *_ in page.get_text("words")]


def merge_words(words: list[TextLine]) -> list[TextLine]:
    """Join words that sit on the same visual line into one line."""
    lines: list[TextLine] = []
    for word in sorted(words, key=lambda word: (word.y0, word.x0)):
        current = lines[-1] if lines else None
        if current is not None and abs(word.y0 - current.y0) <= ROW_TOLERANCE:
            current.text += " " + word.text
            current.x1 = max(current.x1, word.x1)
            current.y1 = max(current.y1, word.y1)
        else:
            lines.append(TextLine(word.text, word.x0, word.y0, word.x1, word.y1))
    return lines


def join_cell(parts: list[str]) -> str:
    text = ""
    for part in parts:
        part = re.sub(r"\s+", " ", part).strip()
        if not text:
            text = part
        elif text.endswith("-"):
            text += part
        else:
            text += " " + part
    return text


def extract_rows(page) -> tuple[list[str], list[dict[str, str]]]:
    """Rebuild the table rows on a page, using the header line positions as columns."""
    lines = page_lines(page)
    name_header = next((line for line in lines if line.text.strip() == NAME_COLUMN), None)
    if name_header is None:
        return [], []

    header_lines = sorted(
        (line for line in lines if abs(line.y0 - name_header.y0) <= ROW_TOLERANCE),
        key=lambda line: line.x0,
    )
    columns = [line.text.strip() for line in header_lines]
    starts = [line.x0 - COLUMN_MARGIN for line in header_lines]
    header_bottom = max(line.y1 for line in header_lines)

    def column_of(line: TextLine) -> int:
        index = 0
        for i, start in enumerate(starts):
            if line.x0 >= start:
                index = i
        return index

    body = sorted(
        (word for word in page_words(page) if word.y0 > header_bottom),
        key=lambda word: (word.y0, word.x0),
    )

    # A word starts a new row unless it is on the same visual line as, or wraps from,
    # the previous word in its column.
    row_starts: list[float] = []
    last_in_column: dict[int, TextLine] = {}
    for word in body:
        column = column_of(word)
        previous = last_in_column.get(column)
        continues = previous is not None and (
            abs(word.y0 - previous.y0) <= ROW_TOLERANCE or word.y0 - previous.y1 <= WRAP_GAP
        )
        if not continues and (not row_starts or word.y0 - row_starts[-1] > ROW_TOLERANCE):
            row_starts.append(word.y0)
        last_in_column[column] = word

    cells: list[dict[int, list[TextLine]]] = [{} for _ in row_starts]
    for word in body:
        row = max(
            (i for i, start in enumerate(row_starts) if start <= word.y0 + ROW_TOLERANCE),
            default=0,
        )
        cells[row].setdefault(column_of(word), []).append(word)

    rows = []
    for row_cells in cells:
        row = {column: "" for column in columns}
        for index, cell_words in row_cells.items():
            row[columns[index]] = join_cell([line.text for line in merge_words(cell_words)])
        rows.append(row)
    return columns, rows


def search_pdfs(
    folder: Path, queries: list[str], pdf_module: ModuleType
) -> tuple[list[str], dict[str, list[dict[str, str]]], int]:
    """Return (column names, matching rows per query, number of PDFs that could not be read)."""
    matches: dict[str, list[dict[str, str]]] = {query: [] for query in queries}
    pdfs = sorted(
        path for path in folder.iterdir()
        if path.is_file() and path.name.lower().endswith("_idx.pdf")
    )
    if not pdfs:
        print(f"No _IDX.pdf files found in: {folder}")
        return [], matches, 0

    normalized_queries = [(query, normalize_for_search(query)) for query in queries]
    all_columns: list[str] = []
    failed = 0

    for done, pdf_path in enumerate(pdfs, start=1):
        print(f"\rSearching {done}/{len(pdfs)} IDX file(s)...", end="", flush=True)
        try:
            with pdf_module.open(pdf_path) as document:
                for page_number, page in enumerate(document, start=1):
                    columns, rows = extract_rows(page)
                    for column in columns:
                        if column not in all_columns:
                            all_columns.append(column)
                    for row in rows:
                        name = normalize_for_search(row.get(NAME_COLUMN, ""))
                        for query, normalized_query in normalized_queries:
                            if normalized_query in name:
                                matches[query].append(
                                    {"pdf_file": pdf_path.name, "pdf_page": str(page_number), **row}
                                )
        except (OSError, RuntimeError) as error:
            failed += 1
            print(f"\nCould not read {pdf_path.name}: {error}", file=sys.stderr)
    print()

    for query, rows in matches.items():
        print(f"\n[{query}] {len(rows)} matching row(s)")
        for row in rows:
            values = [value for key, value in row.items() if key not in ("pdf_file", "pdf_page")]
            print(f"  {row['pdf_file']} page {row['pdf_page']}: " + " | ".join(values))

    if failed:
        print(f"{failed} PDF file(s) could not be searched.", file=sys.stderr)
    return all_columns, matches, failed


def write_csv(path: Path, columns: list[str], matches: dict[str, list[dict[str, str]]]) -> None:
    """Write rows grouped by query, in the order the queries were given."""
    fieldnames = ["query", "pdf_file", "pdf_page", *columns]
    with path.open("w", newline="", encoding="utf-8-sig") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames, restval="")
        writer.writeheader()
        for query, rows in matches.items():
            for row in rows:
                writer.writerow({"query": query, **row})


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Search the 'Nume' column of the tables in downloaded _IDX.pdf files and save "
            "every matching table row (all columns) to a CSV file. Case and diacritics are "
            "ignored. PDFs must contain a searchable text layer."
        )
    )
    parser.add_argument(
        "names", nargs="+", metavar="NAME",
        help="one or more names to search for (quote names with spaces)",
    )
    parser.add_argument(
        "--idx-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "IDX",
        help="folder containing _IDX.pdf files (default: %(default)s)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "IDX_Search_Results.csv",
        help="CSV file for matches (default: %(default)s)",
    )
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")

    queries: list[str] = []
    seen: set[str] = set()
    for name in args.names:
        query = name.strip()
        normalized = normalize_for_search(query)
        if normalized and normalized not in seen:
            seen.add(normalized)
            queries.append(query)
    if not queries:
        parser.error("at least one non-empty name is required")
    if not args.idx_dir.is_dir():
        parser.error(f"IDX folder does not exist: {args.idx_dir}")

    try:
        import pymupdf
    except ImportError:
        parser.error("PyMuPDF is required; install it with: python -m pip install -r requirements.txt")

    columns, matches, failed = search_pdfs(args.idx_dir, queries, pymupdf)
    write_csv(args.output, columns, matches)
    total = sum(len(rows) for rows in matches.values())
    print(f"\nSaved {total} row(s) for {len(queries)} search(es) to: {args.output.resolve()}")

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
