"""List all fonds of a county (județ) on descopera.arhivelenationale.ro and save them to CSV.

Run `python3 list_fonds.py --help` for instructions.
"""

import argparse
import csv
import json
import re
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from archive_common import API_URL, Result, get
from archive_files import is_idx, load_files
from archive_fond import find_fond, node_children, normalize_code
from archive_search import PAGE_SIZE, ROW_RE, parse_row

# Field ids of the website's field search ("Căutare pe câmpuri").
REFERENCE_CODE_FIELD = "2"
# Levels whose records carry the scans themselves; the other levels (fond, subfond,
# collection, ...) usually only have inventory files and are checked on their own page.
ITEM_LEVELS = {"niv.dosar", "niv.document", "dosar", "document"}
SCAN_FILE_RE = re.compile(r"-FD-", re.IGNORECASE)
# The archive's root node ("ARHIVELE NATIONALE"); its children are the counties.
ROOT_CID = "1"

HELP_EPILOG = """\
examples:
  %(prog)s 8070533
      list the fonds of VRANCEA and save them to Fonds_VRANCEA.csv

  %(prog)s 8070533 -o Vrancea
      save them to Vrancea.csv instead

  %(prog)s 8070533 --scan-only-media
      also count, for every fond, the records that have scanned files

  %(prog)s 8070533 --scan-only-media --scans-cache fonds_scans_cache.json
      keep the counts in a cache file; later runs only count the fonds not in it
      (add --refresh-scans to count every fond again). With --scans-cache but without
      --scan-only-media, the scanned_records column is still filled in from the cache.

  %(prog)s 8070533 --from-csv Fonds_VRANCEA.csv --scan-only-media --scans-cache fonds_scans_cache.json
      count the scans for a list saved earlier, without listing the fonds again

finding a county cid:
  open the county in "Navigare" on the website; the number after cid= in the address
  (e.g. .../cautare-navigare/?cid=8070533) is the county cid.

CSV columns:
  county, county_cid, reference_code, title, dates, level, cid, url
  with --scan-only-media also: scanned_records (records of the fond with scanned files;
  inventory files (-ID-) and name indexes (_IDX.pdf) are not counted as scans)
  (use a reference_code with: script_arhive.py --fond-bulk CODE)

notes:
  - --scan-only-media makes about one request per 100 records with files, so a county with
    a few large digitized fonds takes a few minutes;
  - records of fond, subfond or collection level are opened to see whether their
    files are scans (-FD-) or only inventories, so they are counted correctly."""


def code_sort_key(record: Result) -> list[int | str]:
    """Sort "VN-F-00021" before "VN-F-00100" and put records without a code last."""
    parts = re.split(r"(\d+)", record.reference_code or "~")
    return [int(part) if part.isdigit() else part for part in parts]


def list_counties() -> list[tuple[str, str]]:
    """(name, cid) of every county (județ) on the website, in the website's order."""
    return [(record.reference_code or record.title or record.cid, record.cid)
            for record, _ in node_children(ROOT_CID, "")]


def list_fonds(county_cid: str, workers: int = 1) -> tuple[Result, list[Result]]:
    county = find_fond(county_cid)
    if county is None:
        raise SystemExit(f"❌ No record found for cid {county_cid}. Check the number after cid= in the URL.")
    name = county.reference_code or county.title or county_cid
    print(f"🗺️  {name} | {county.url}")
    print("⏳ Listing its fonds...", flush=True)
    fonds = sorted((record for record, _ in node_children(county_cid, name, workers)), key=code_sort_key)
    return county, fonds


def read_fonds_csv(path: Path) -> tuple[str, list[Result]]:
    """(county name, fonds) from a CSV written by write_csv."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    county_name = rows[0].get("county", "") if rows else ""
    fonds = [
        Result(query=county_name, cid=row["cid"], title=row.get("title", ""),
               reference_code=row.get("reference_code", ""), level=row.get("level", ""),
               dates=row.get("dates", ""))
        for row in rows if row.get("cid")
    ]
    return county_name, fonds


def records_with_files(code: str) -> list[Result]:
    """Every record whose reference code starts with `code` and that has attached files.

    Uses the website's field search with "only records with images or files" (sm=1).
    """
    wanted = normalize_code(code)
    records: list[Result] = []
    page = 1
    while True:
        params = [
            ("action", "get_advanced_search"),
            ("searchParams[ts][0][FieldId]", REFERENCE_CODE_FIELD),
            ("searchParams[ts][0][Negate]", "false"),
            ("searchParams[ts][0][Operator]", "StartsWith"),
            ("searchParams[ts][0][Value]", code),
            ("searchParams[so]", "AND"),
            ("searchParams[sm]", "1"),
            ("searchParams[pg]", str(page)),
            ("searchParams[pgs]", str(PAGE_SIZE)),
            ("searchParams[srt]", "0"),
            ("searchParams[sro]", "1"),
        ]
        response = json.loads(get(f"{API_URL}?{urllib.parse.urlencode(params)}", ajax=True))
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            raise ValueError(f"invalid field search response for {code}, page {page}")
        html = data.get("htmlResult") or ""
        rows = [] if "empty_results" in html else list(ROW_RE.finditer(html))
        for i, row in enumerate(rows):
            end = rows[i + 1].start() if i + 1 < len(rows) else len(html)
            record = parse_row(html[row.end():end], row.group(1), code)
            found = normalize_code(record.reference_code)
            # StartsWith would also accept e.g. VN-F-000210 for VN-F-00021.
            if found == wanted or found.startswith(wanted + "-"):
                records.append(record)
        if len(rows) < PAGE_SIZE:
            return records
        page += 1


def has_scans(record: Result) -> bool:
    return any(SCAN_FILE_RE.search(name) and not is_idx(name) for _, name in record.files)


def count_scanned_records(code: str) -> int:
    count = 0
    for record in records_with_files(code):
        if record.level.strip().lower() in ITEM_LEVELS:
            count += 1
        elif has_scans(load_files(record)):
            count += 1
    return count


def count_scans(
    fonds: list[Result], workers: int, counts: dict[str, int] | None = None
) -> tuple[dict[str, int], list[str]]:
    """Return (scanned records per fond cid, problems).

    Fonds already in `counts` are not checked again. `counts` is filled in as fonds are
    checked, so whatever was counted before an interruption can still be saved.
    """
    counts = {} if counts is None else counts
    problems: list[str] = []

    def job(fond: Result) -> tuple[Result, int | Exception]:
        try:
            return fond, count_scanned_records(fond.reference_code)
        except (OSError, ValueError) as error:
            return fond, error

    with_code = [fond for fond in fonds if fond.reference_code]
    to_check = [fond for fond in with_code if fond.cid not in counts]
    if len(to_check) < len(with_code):
        print(f"💾 {len(with_code) - len(to_check)} fonds already counted (cache), "
              f"{len(to_check)} to check", flush=True)
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        for done, (fond, outcome) in enumerate(pool.map(job, to_check), 1):
            if isinstance(outcome, Exception):
                problems.append(f"{fond.reference_code}: scans could not be counted: {outcome}")
            else:
                counts[fond.cid] = outcome
                if outcome:
                    # Overwrites the progress line and stays in the log.
                    print(f"\r✅ {fond.reference_code}: {outcome} scanned  {fond.title}", flush=True)
            with_scans = sum(1 for checked in with_code if counts.get(checked.cid))
            print(f"\r🖼️  Checked {done}/{len(to_check)} fonds, {with_scans} with scans", end="", flush=True)
    finally:
        # On Ctrl+C, don't wait for the fonds that were not started yet.
        pool.shutdown(wait=False, cancel_futures=True)
    print()
    return counts, problems


def load_scans_cache(path: Path) -> dict[str, int]:
    """Scanned records per fond cid, from a cache file written by save_scans_cache."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    return {str(cid): count for cid, count in saved.items() if isinstance(count, int)}


def save_scans_cache(path: Path, counts: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(counts, indent=0, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def write_csv(
    county_name: str, fonds: list[Result], path: Path, scans: dict[str, int] | None = None,
    county_cid: str = "",
) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        header = ["county", "county_cid", "reference_code", "title", "dates", "level", "cid", "url"]
        writer.writerow(header + (["scanned_records"] if scans is not None else []))
        for fond in fonds:
            row = [county_name, county_cid, fond.reference_code, fond.title, fond.dates, fond.level,
                   fond.cid, fond.url]
            if scans is not None:
                row.append(scans.get(fond.cid, ""))
            writer.writerow(row)


def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("_") or "county"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="List every fond of a county (județ) and save them to a CSV file.",
        epilog=HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("cid", help="the county cid, e.g. 8070533 for VRANCEA")
    parser.add_argument(
        "-o", "--output", metavar="NAME",
        help="CSV file name, without extension (default: Fonds_<COUNTY>)",
    )
    parser.add_argument(
        "--out-dir", metavar="FOLDER",
        help="folder for the CSV file (default: next to the script)",
    )
    parser.add_argument(
        "--from-csv", metavar="FILE",
        help="take the fonds from a CSV saved earlier instead of listing them on the website",
    )
    parser.add_argument(
        "--scan-only-media", action="store_true",
        help="count, for every fond, the records with scanned files (inventories and _IDX indexes excluded)",
    )
    parser.add_argument(
        "--scans-cache", metavar="FILE",
        help="cache file for the scan counts: fonds already in it are not counted again, "
             "and the counts are used for the CSV even without --scan-only-media",
    )
    parser.add_argument(
        "--refresh-scans", action="store_true",
        help="with --scans-cache: count every fond again and update the cache",
    )
    parser.add_argument(
        "--workers", type=int, default=4, metavar="N",
        help="how many requests to make at the same time (default: %(default)s)",
    )
    args = parser.parse_args()
    cid = args.cid.strip()
    if not cid.isdigit():
        parser.error("the county cid must be a number, e.g. 8070533")
    if args.workers < 1:
        parser.error("--workers must be at least 1")

    try:
        if args.from_csv:
            county_name, fonds = read_fonds_csv(Path(args.from_csv))
            county_name = county_name or cid
            print(f"📄 {len(fonds)} fonds of {county_name} from {args.from_csv}", flush=True)
        else:
            county, fonds = list_fonds(cid, args.workers)
            county_name = county.reference_code or county.title or cid
    except (OSError, ValueError) as error:
        sys.exit(f"❌ Could not list the fonds: {error}")

    cache_path = Path(args.scans_cache) if args.scans_cache else None
    cache = load_scans_cache(cache_path) if cache_path else {}
    cached = {f.cid: cache[f.cid] for f in fonds if f.cid in cache}
    scans: dict[str, int] | None = cached or None
    problems: list[str] = []
    if args.scan_only_media:
        counts = {} if args.refresh_scans else cached
        try:
            scans, problems = count_scans(fonds, args.workers, counts)
        finally:
            if cache_path:
                cache.update(counts)
                save_scans_cache(cache_path, cache)
    elif scans is not None:
        print(f"💾 Scan counts for {len(scans)}/{len(fonds)} fonds taken from the cache", flush=True)

    for fond in fonds:
        if scans is None:
            print(f"{fond.reference_code:14} {fond.dates:13} {fond.title}")
        elif scans.get(fond.cid):
            print(f"{fond.reference_code:14} {scans[fond.cid]:6} scanned  {fond.dates:13} {fond.title}")

    output = args.output or f"Fonds_{safe_name(county_name)}"
    out_dir = Path(args.out_dir) if args.out_dir else Path(__file__).resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = (out_dir / output).with_suffix(".csv")
    write_csv(county_name, fonds, csv_path, scans, county_cid=cid)
    summary = f"{len(fonds)} fonds in {county_name}"
    if scans is not None:
        with_scans = sum(1 for n in scans.values() if n)
        summary += f", {with_scans} with scans ({sum(scans.values())} scanned records)"
    print(f"\n🎉 {summary}. Saved to:\n   -> {csv_path}")

    if problems:
        print(f"\n⚠️  {len(problems)} fond(s) could not be checked (scanned_records left empty):")
        for problem in problems:
            print(f"   - {problem}")
        sys.exit(1)


if __name__ == "__main__":
    main()
