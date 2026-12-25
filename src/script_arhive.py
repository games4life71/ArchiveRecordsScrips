"""Command-line entry point for archive search and IDX downloads.

Implementation modules:
  archive_common: shared records, URLs, HTTP and HTML helpers.
  archive_search: server text search.
  archive_fond: fond hierarchy traversal and title filters.
  archive_files: attachments, cache, downloads and CSV output.

Run `py script_arhive.py --help` for usage. Output paths remain relative
to this script. Public helpers used by search_idx remain importable here.
"""

import argparse
import sys
from pathlib import Path

from archive_common import Result, preview_url
from archive_files import (
    CACHE_FILE,
    DEFAULT_CHECK_WORKERS,
    download_file as download_file,
    download_idx,
    has_idx,
    is_idx as is_idx,
    load_cache,
    load_files as load_files,
    only_with_files,
    safe_filename as safe_filename,
    save_cache,
    write_csv,
)
from archive_fond import fond_search
from archive_search import SearchFailed, search


HELP_DESCRIPTION = """\
Search descopera.arhivelenationale.ro (eANR) for a text and keep only the
results that have attached files (scanned registers, PDFs).

For each search, the script:
  1. walks through all result pages;
  2. opens each result's page and checks whether it has files;
  3. prints the PDF preview links of the results with files and saves them to a CSV;
  4. optionally (--idx), downloads the _IDX.pdf files (the register index).

The search ignores diacritics ("Marasesti" = "Mărășești").
Text containing spaces must be wrapped in quotes.

Search operators (sent as-is to the server):
  word1 word2      OR: results containing either word
  +word            the word is required  ("+word1 +word2" = AND)
  word1 AND word2  AND, same as "+word1 +word2"
  -word            exclude results containing the word
  "a phrase"       exact phrase (inside the quoted query: '"a phrase" word')
Write the whole query inside one pair of quotes, e.g. "+VN-F-00021 +Marasesti";
otherwise each part is run as a separate search."""

HELP_EPILOG = """\
examples:
  %(prog)s "PLACE NAME"
      search a text and save the results to Archive_Results.csv

  %(prog)s "PLACE NAME1" "PLACE NAME2" -o Family_Results
      several searches in one run, saved to Family_Results.csv

  %(prog)s "+VN-F-00021 +Marasesti"
      only records matching both the fond code and the place (AND)

  %(prog)s "Marasesti -VN-F-00021"
      records about the place, excluding fond VN-F-00021

  %(prog)s --fond-bulk VN-F-00021 --idx --idx-dir IDX_VN-F-00021
      walk every record of the fond, save those with files and download their indexes;
      then search names in them with: search_idx.py NAME --idx-dir IDX_VN-F-00021

  %(prog)s --fond-bulk VN-F-00021 Marasesti Focsani
      only the records of the fond whose title contains Marasesti or Focsani

  %(prog)s --fond-bulk VN-F-00021 --list-only
      only list the records, without opening each one to read its files (much faster)

  %(prog)s "PLACE NAME" --idx
      also download the _IDX.pdf files into the IDX/ folder

  %(prog)s "PLACE NAME" --idx --idx-dir IDX_Family
      download the _IDX.pdf files into a folder of your choice

CSV columns:
  query, title, reference_code, level, dates, files, file_count, has_idx, record_url, previews
  (files = direct download links to the PDFs, without the _IDX index file;
   has_idx = "no" for records without a name index, which must be read page by page;
   previews = links that open the PDF viewer)

notes:
  - the CSV file, the IDX folder and records_cache.json are created next to the script;
  - IDX files that were already downloaded are skipped on later runs;
  - records checked in an earlier run are remembered in records_cache.json and not
    opened again; use --refresh to check them all again (e.g. to find newly scanned files);
  - the first search with thousands of results can take tens of minutes, because
    every result has to be checked individually;
  - a "+place" term can also match records where the place appears only in the
    description (e.g. people from Mărășești in Focșani registers);
  - codes are split at hyphens by the server, so "+VN-F-00021-3" is not an exact
    prefix match and may return more results than "+VN-F-00021";
  - the text search also reads the text of attached IDX files, but only some of them,
    so "+FOND +NAME" can miss records; use --fond-bulk then search_idx.py on downloaded indexes;
  - with --fond-bulk, TEXT is not a server search: it is matched against the record titles
    (ignoring case and diacritics), and the search operators above do not apply."""


def main() -> None:
    parser = argparse.ArgumentParser(
        description=HELP_DESCRIPTION,
        epilog=HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("queries", nargs="*", metavar="TEXT", help="one or more texts to search for")
    parser.add_argument(
        "-o", "--output", default="Archive_Results", metavar="NAME",
        help="CSV file name, without extension (default: %(default)s)",
    )
    parser.add_argument("--idx", action="store_true", help="download the _IDX.pdf file of each result")
    parser.add_argument(
        "--idx-dir", default="IDX", metavar="FOLDER",
        help="folder for the IDX files (default: %(default)s)",
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="ignore records_cache.json and check every record page again",
    )
    parser.add_argument(
        "--cache-file", metavar="FILE",
        help=f"file that remembers checked records (default: {CACHE_FILE} next to the script)",
    )
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_CHECK_WORKERS, metavar="N",
        help="how many record pages to check at the same time (default: %(default)s)",
    )
    parser.add_argument(
        "--list-only", action="store_true",
        help="only list the records, without opening each one to read its files; records already in "
             "the cache keep their files, the others get empty file columns (no --idx)",
    )
    parser.add_argument(
        "--fond-bulk", metavar="CODE",
        help=(
            "list every record of a fond (e.g. VN-F-00021, or the numeric cid from the record URL) "
            "by walking its hierarchy instead of using the text search; TEXT then optionally keeps "
            "only records whose title contains it"
        ),
    )
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.fond_bulk is not None and not args.fond_bulk.strip():
        parser.error("--fond-bulk must not be empty")
    if args.list_only and args.idx:
        parser.error("--idx needs the files of each record, so it cannot be used with --list-only")

    queries = [q.strip() for q in args.queries if q.strip()]
    if not queries and not args.fond_bulk:
        parser.print_help()
        sys.exit(1)

    cache_path = Path(__file__).resolve().parent / (args.cache_file or CACHE_FILE)
    results: list[Result] = []
    seen: set[tuple[str, str]] = set()
    failures: list[str] = []
    if args.fond_bulk:
        found_in_fond, fond_failures = fond_search(
            args.fond_bulk.strip(), queries, args.workers,
            units_cache=cache_path.parent / "fond_units_cache.json", refresh=args.refresh,
        )
        failures.extend(fond_failures)
        queries = []
        for r in found_in_fond:
            if (r.query, r.cid) not in seen:
                seen.add((r.query, r.cid))
                results.append(r)
    for query in queries:
        try:
            found = search(query)
        except SearchFailed as error:
            print(f"⚠️  {error} — continuing with {len(error.results)} results collected so far")
            failures.append(str(error))
            found = error.results
        for r in found:
            if (query, r.cid) not in seen:
                seen.add((query, r.cid))
                results.append(r)

    cache = {} if args.refresh else load_cache(cache_path)
    if args.list_only:
        unchecked = frozenset(r.cid for r in results if r.cid not in cache)
        for r in results:
            if r.cid in cache:
                r.files = [(url, name) for url, name in cache[r.cid]["files"]]
        csv_path = (Path(__file__).resolve().parent / args.output).with_suffix(".csv")
        write_csv(results, csv_path, unchecked)
        print(f"\n🎉 {len(results)} records listed ({len(results) - len(unchecked)} with files from the cache, "
              f"{len(unchecked)} not opened). Saved to:\n   -> {csv_path}")
        if failures:
            print(f"\n⚠️  {len(failures)} problem(s) during this run (results above may be incomplete):")
            for failure in failures:
                print(f"   - {failure}")
            sys.exit(1)
        return
    try:
        with_files, failed_records = only_with_files(results, cache, args.workers)
    finally:
        save_cache(cache, cache_path)
    failures.extend(f"record {r.url} could not be checked: {error}" for r, error in failed_records)

    print()
    for r in with_files:
        print(f"\n{r.title} | {r.dates} | {r.reference_code}")
        for url, name in r.files:
            print(f"   {name}: {preview_url(url)}")

    csv_path = (Path(__file__).resolve().parent / args.output).with_suffix(".csv")
    write_csv(with_files, csv_path)
    print(f"\n🎉 {len(with_files)} of {len(results)} results have files. Saved to:\n   -> {csv_path}")
    without_idx = sum(1 for r in with_files if not has_idx(r))
    if without_idx:
        print(f"📝 {without_idx} of them have no _IDX index (has_idx = no in the CSV) and must be checked by hand.")

    if args.idx:
        print()
        download_idx(with_files, Path(__file__).resolve().parent / args.idx_dir)

    if failures:
        print(f"\n⚠️  {len(failures)} problem(s) during this run (results above may be incomplete):")
        for failure in failures:
            print(f"   - {failure}")
        sys.exit(1)


if __name__ == "__main__":
    main()
