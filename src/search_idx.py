"""Search the tables in downloaded _IDX.pdf files for a name and save the matching rows to CSV."""

import argparse
import csv
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

NAME_COLUMN = "Nume"
# The scan an index row points to, e.g. "VN-FD-00021-3-1917-022(inv.606)_0004.TIFF" -> scan 4.
IMAGE_COLUMN = "Imagine PDF"
DATE_COLUMN = "Data eveniment"
PLACE_COLUMN = "Localitate (adresa)"
IMAGE_RE = re.compile(r"_(\d+)\.tiff?\b", re.IGNORECASE)
# How many search results to check when looking up the record an IDX file belongs to.
LOOKUP_CANDIDATES = 20
RECORDS_FILE = "records.json"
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


def write_csv(
    path: Path, columns: list[str], matches: dict[str, list[dict[str, str]]], page_files: bool = False
) -> None:
    """Write rows grouped by query, in the order the queries were given."""
    fieldnames = ["query", "pdf_file", "pdf_page", *(["page_file"] if page_files else []), *columns]
    with path.open("w", newline="", encoding="utf-8-sig") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames, restval="", extrasaction="ignore")
        writer.writeheader()
        for query, rows in matches.items():
            for row in rows:
                writer.writerow({"query": query, **row})


def short_place(place: str) -> str:
    """"Comuna Crucea de Jos (Județul Putna)" -> "Crucea de Jos"."""
    place = re.sub(r"\(.*?\)", "", place)
    place = re.sub(r"^\s*(comuna|comună|orașul|oraşul|oraș|oraş|satul|sat)\s+", "", place, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", place).strip(" ,")


def page_file_name(row: dict[str, str], idx_name: str, scan: int) -> str:
    """e.g. "Elena Constantin Botescu - 1917-07-17 - Crucea de Jos - VN-FD-00021-3-1917-022 - scan 0236.pdf"."""
    register = re.sub(r"\(.*?\)", "", idx_name[: -len("_IDX.pdf")]).strip()
    parts = [
        row.get(NAME_COLUMN, "").strip() or "unknown name",
        row.get(DATE_COLUMN, "").strip(),
        short_place(row.get(PLACE_COLUMN, "")),
    ]
    # Keep the name under the 255-byte file name limit, even for long index entries.
    label = " - ".join(part for part in parts if part)[:150].strip()
    return f"{label} - {register} - scan {scan:04d}.pdf"


def scan_number(row: dict[str, str]) -> int | None:
    match = IMAGE_RE.search(row.get(IMAGE_COLUMN, ""))
    return int(match.group(1)) if match else None


def find_record_parts(idx_name: str, records: dict[str, Any], archive: ModuleType) -> list[tuple[str, str]]:
    """Return the (url, name) of the scan PDFs of the record that owns `idx_name`, in order (_01, _02, ...).

    The website is searched for the IDX file name; a result only counts as a match if its
    file list contains exactly that IDX file. Lookups are remembered in `records`.
    """
    if idx_name in records:
        return [(url, name) for url, name in records[idx_name]["parts"]]

    stem = idx_name[: -len("_IDX.pdf")]
    for result in archive.search(stem, max_pages=1, quiet=True)[:LOOKUP_CANDIDATES]:
        archive.load_files(result)
        if any(archive.safe_filename(name) == idx_name for _, name in result.files):
            parts = sorted(
                ((url, name) for url, name in result.files if not archive.is_idx(name)),
                key=lambda part: part[1].lower(),
            )
            records[idx_name] = {"cid": result.cid, "url": result.url, "parts": [list(part) for part in parts]}
            return parts
    raise LookupError("no record on the website lists this IDX file")


class RecordScans:
    """The scan PDFs of one record (_01, _02, ...), treated as one continuous sequence of scans.

    Parts are downloaded into the cache only when needed, because the page counts of the
    earlier parts are required to know which part holds a given scan.
    """

    def __init__(self, parts: list[tuple[str, str]], cache_dir: Path, pdf_module: ModuleType, archive: ModuleType):
        self.parts = parts
        self.cache_dir = cache_dir
        self.pdf_module = pdf_module
        self.archive = archive
        self.documents: list[Any] = []

    def _document(self, index: int) -> Any:
        while len(self.documents) <= index:
            url, name = self.parts[len(self.documents)]
            path = self.cache_dir / self.archive.safe_filename(name)
            if not path.exists():
                print(f"   downloading {name} (the whole file is needed)...", flush=True)
                self.archive.download_file(url, path)
            self.documents.append(self.pdf_module.open(path))
        return self.documents[index]

    def locate(self, scan: int) -> tuple[Any, int] | None:
        """Return (document, 0-based page index) for a 1-based scan number, or None if it does not exist."""
        if scan < 1:
            return None
        offset = 0
        for index in range(len(self.parts)):
            document = self._document(index)
            if scan <= offset + document.page_count:
                return document, scan - offset - 1
            offset += document.page_count
        return None

    def close(self) -> None:
        for document in self.documents:
            document.close()


def extract_pages(
    matches: dict[str, list[dict[str, str]]], pages_dir: Path, cache_dir: Path, context: int, pdf_module: ModuleType
) -> list[str]:
    """Save, for every match, a PDF with its scan plus `context` scans before and after. Return the problems.

    Files go to `pages_dir/<search text>/`; each saved (or already existing) file's path is
    stored in the row under "page_file".
    """
    import script_arhive as archive

    pages_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    records_path = cache_dir / RECORDS_FILE
    records: dict[str, Any] = json.loads(records_path.read_text(encoding="utf-8")) if records_path.exists() else {}

    by_idx: dict[str, list[tuple[str, dict[str, str]]]] = {}
    for query, rows in matches.items():
        for row in rows:
            by_idx.setdefault(row["pdf_file"], []).append((query, row))

    problems: list[str] = []
    saved = existing = 0
    for number, (idx_name, entries) in enumerate(by_idx.items(), start=1):
        print(f"\n[{number}/{len(by_idx)}] {idx_name}: {len(entries)} match(es)")
        scans: RecordScans | None = None
        try:
            parts = find_record_parts(idx_name, records, archive)
            records_path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
            if not parts:
                raise LookupError("the record has no scan PDFs besides the IDX file")
            scans = RecordScans(parts, cache_dir, pdf_module, archive)

            for query, row in entries:
                name = row.get(NAME_COLUMN, "")
                scan = scan_number(row)
                if scan is None:
                    problems.append(f"{idx_name}: no scan number for '{name}' ({IMAGE_COLUMN} = '{row.get(IMAGE_COLUMN, '')}')")
                    continue
                folder = pages_dir / archive.safe_filename(query)
                folder.mkdir(parents=True, exist_ok=True)
                output = folder / archive.safe_filename(page_file_name(row, idx_name, scan))
                if output.exists():
                    existing += 1
                    row["page_file"] = str(output)
                    print(f"   already saved: {query}/{output.name}")
                    continue
                if scans.locate(scan) is None:
                    problems.append(f"{idx_name}: scan {scan} for '{name}' is beyond the end of the record")
                    continue

                pages = [page for page in map(scans.locate, range(scan - context, scan + context + 1)) if page]
                result = pdf_module.open()
                for document, index in pages:
                    result.insert_pdf(document, from_page=index, to_page=index)
                temp_path = output.with_name(output.name + ".part")
                result.save(temp_path)
                result.close()
                temp_path.replace(output)
                saved += 1
                row["page_file"] = str(output)
                print(f"   saved: {query}/{output.name} ({len(pages)} page(s))")
        except (OSError, RuntimeError, ValueError, LookupError, archive.SearchFailed) as error:
            problems.append(f"{idx_name}: {error}")
            print(f"   failed: {error}", file=sys.stderr)
        finally:
            if scans is not None:
                scans.close()

    print(f"\nSaved {saved} new page file(s) ({existing} already existed) to: {pages_dir.resolve()}")
    return problems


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
    parser.add_argument(
        "--pages",
        action="store_true",
        help=(
            "after saving the CSV, download from the website the scan each match points to "
            "(plus the scans before and after it) and save them as one small PDF per match"
        ),
    )
    parser.add_argument(
        "--context",
        type=int,
        default=1,
        metavar="N",
        help="with --pages: how many scans to include before and after the matching one (default: %(default)s)",
    )
    parser.add_argument(
        "--pages-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "Pages",
        help="with --pages: folder for the extracted page PDFs, one subfolder per search (default: %(default)s)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "PDF_Cache",
        help=(
            "with --pages: folder where the full scan PDFs (~100 MB each) are kept so later runs "
            "do not download them again; safe to delete (default: %(default)s)"
        ),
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
    if args.context < 0:
        parser.error("--context cannot be negative")

    try:
        import pymupdf
    except ImportError:
        parser.error("PyMuPDF is required; install it with: python -m pip install -r requirements.txt")

    columns, matches, failed = search_pdfs(args.idx_dir, queries, pymupdf)
    write_csv(args.output, columns, matches)
    total = sum(len(rows) for rows in matches.values())
    print(f"\nSaved {total} row(s) for {len(queries)} search(es) to: {args.output.resolve()}")

    problems: list[str] = []
    if args.pages and total:
        problems = extract_pages(matches, args.pages_dir, args.cache_dir, args.context, pymupdf)
        # Make the stored paths relative to the CSV so they keep working if the folder is moved.
        for rows in matches.values():
            for row in rows:
                if row.get("page_file"):
                    row["page_file"] = os.path.relpath(row["page_file"], args.output.resolve().parent)
        write_csv(args.output, columns, matches, page_files=True)
        print(f"Updated {args.output.name} with the page_file column.")
        if problems:
            print(f"\n{len(problems)} match(es) or IDX file(s) could not be processed:", file=sys.stderr)
            for problem in problems:
                print(f"   - {problem}", file=sys.stderr)

    if failed or problems:
        sys.exit(1)


if __name__ == "__main__":
    main()
