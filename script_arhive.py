"""Search eANR (descopera.arhivelenationale.ro) and list the results that have attached files.

Run `python3 script_arhive.py --help` for instructions.
"""

import argparse
import csv
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html import unescape
from pathlib import Path

BASE_URL = "https://descopera.arhivelenationale.ro"
API_URL = f"{BASE_URL}/wp-admin/admin-ajax.php"
PDF_VIEWER_URL = f"{BASE_URL}/wp-content/themes/anr-theme/libs/pdfjs/web/viewer.html"
PAGE_SIZE = 100
MAX_WORKERS = 4

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": f"{BASE_URL}/cautare-text/",
}

ROW_RE = re.compile(r"<div[^>]*data-idx=['\"](\d+)['\"][^>]*class=['\"][^'\"]*\btblRow\b", re.IGNORECASE)
FILE_RE = re.compile(
    r"<div class='file_item'><a href='([^']+)'.*?data-title='([^']*)'",
    re.DOTALL,
)


@dataclass
class Result:
    query: str
    cid: str
    title: str = ""
    reference_code: str = ""
    level: str = ""
    dates: str = ""
    files: list[tuple[str, str]] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"{BASE_URL}/cota/?cid={self.cid}"


def preview_url(file_url: str) -> str:
    """Link that opens the file directly in the site's PDF viewer (pdf.js)."""
    return f"{PDF_VIEWER_URL}?{urllib.parse.urlencode({'file': file_url})}"


def clean_html(raw_html: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", raw_html, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def extract(pattern: str, html: str) -> str:
    match = re.search(pattern, html, re.DOTALL | re.IGNORECASE)
    return clean_html(match.group(1)) if match else ""


def get(url: str, ajax: bool = False) -> str:
    headers = HEADERS if ajax else {"User-Agent": HEADERS["User-Agent"]}
    request = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read().decode("utf-8", errors="replace")
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def parse_row(row_html: str, cid: str, query: str) -> Result:
    return Result(
        query=query,
        cid=cid,
        title=extract(r"tblCol_title[^>]*>\s*<a[^>]*>(.*?)</a>", row_html),
        reference_code=extract(r"Cota UD:</b>(.*?)</div>", row_html),
        level=extract(r"tblCol_nivel[^>]*>(.*?)</div>", row_html),
        dates=extract(r"tblCol_date_extreme[^>]*>(.*?)</div>", row_html),
    )


class SearchFailed(Exception):
    """A search request failed; `results` holds whatever was collected before the failure."""

    def __init__(self, query: str, page: int, cause: Exception, results: list[Result]) -> None:
        super().__init__(f'search "{query}" failed on page {page}: {cause}')
        self.results = results


def search(query: str) -> list[Result]:
    """Return every search result (with or without files), walking through all pages."""
    results: list[Result] = []
    total: int | None = None
    page = 1

    while True:
        params = {
            "action": "get_text_search",
            "searchParams[ts]": query,
            "searchParams[pg]": str(page),
            "searchParams[pgs]": str(PAGE_SIZE),
            "searchParams[cs]": "1",
            "searchParams[srt]": "0",
            "searchParams[sro]": "1",
            "searchParams[tabletype]": "list",
        }
        if total is not None:
            params["searchParams[count]"] = str(total)

        try:
            data = json.loads(get(f"{API_URL}?{urllib.parse.urlencode(params)}", ajax=True))
        except (OSError, ValueError) as error:
            raise SearchFailed(query, page, error, results) from error
        
        html = (data.get("data") or {}).get("htmlResult", "")
        if not html or "empty_results" in html:
            break

        if total is None:
            count_match = re.search(r"data-count=['\"](\d+)['\"]", html)
            total = int(count_match.group(1)) if count_match else None
            print(f"🔎 [{query}] {total if total is not None else '?'} results in total")

        rows = list(ROW_RE.finditer(html))
        for i, row in enumerate(rows):
            end = rows[i + 1].start() if i + 1 < len(rows) else len(html)
            results.append(parse_row(html[row.end():end], row.group(1), query))

        print(f"   page {page}: {len(results)}/{total or '?'}")
        if not rows or len(rows) < PAGE_SIZE or (total is not None and len(results) >= total):
            break
        page += 1
        time.sleep(0.5)

    return results


def load_files(result: Result) -> Result:
    html = get(result.url)
    media = html.find("id='mediaFiles'")
    if media != -1:
        result.files = [(unescape(url), unescape(name)) for url, name in FILE_RE.findall(html, media)]
    return result


def try_load_files(result: Result) -> tuple[Result, Exception | None]:
    try:
        return load_files(result), None
    except OSError as error:
        return result, error


def only_with_files(results: list[Result]) -> tuple[list[Result], list[tuple[Result, Exception]]]:
    """Return (results with files, records whose page could not be loaded)."""
    total = len(results)
    with_files: list[Result] = []
    failed: list[tuple[Result, Exception]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for done, (result, error) in enumerate(pool.map(try_load_files, results), 1):
            if error is not None:
                failed.append((result, error))
            elif result.files:
                with_files.append(result)
            print(
                f"\r📂 Checked {done}/{total} records, {len(with_files)} with files, {len(failed)} failed",
                end="", flush=True,
            )
    print()
    return with_files, failed


def is_idx(filename: str) -> bool:
    return re.search(r"_IDX\.pdf$", filename, re.IGNORECASE) is not None


def safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip() or "file.pdf"


def download_file(url: str, path: Path) -> bool:
    """Download the file; return False if it already exists."""
    if path.exists():
        return False
    temp_path = path.with_name(path.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": HEADERS["User-Agent"]})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=120) as response, temp_path.open("wb") as f:
                while chunk := response.read(1 << 16):
                    f.write(chunk)
            temp_path.replace(path)
            return True
        except OSError:
            temp_path.unlink(missing_ok=True)
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def download_idx(results: list[Result], folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    jobs: dict[Path, str] = {}
    for r in results:
        for url, name in r.files:
            if is_idx(name):
                jobs.setdefault(folder / safe_filename(name), url)

    if not jobs:
        print("ℹ️  No _IDX files found.")
        return

    downloaded = skipped = failed = 0

    def job(item: tuple[Path, str]) -> tuple[Path, bool | Exception]:
        path, url = item
        try:
            return path, download_file(url, path)
        except OSError as error:
            return path, error

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for done, (path, outcome) in enumerate(pool.map(job, jobs.items()), 1):
            if isinstance(outcome, Exception):
                failed += 1
                print(f"\n⚠️  Error downloading {path.name}: {outcome}")
            elif outcome:
                downloaded += 1
            else:
                skipped += 1
            print(f"\r⬇️  IDX {done}/{len(jobs)} (new: {downloaded}, existing: {skipped}, errors: {failed})", end="", flush=True)
    print(f"\n📁 IDX files saved in: {folder}")


def write_csv(results: list[Result], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow([
            "query", "title", "reference_code", "level", "dates", "files", "file_count", "record_url", "previews",
        ])
        for r in results:
            writer.writerow([
                r.query, r.title, r.reference_code, r.level, r.dates,
                " | ".join(url for url, name in r.files if not is_idx(name)),
                len(r.files),
                r.url,
                " | ".join(preview_url(url) for url, _ in r.files),
            ])


HELP_DESCRIPTION = """\
Search descopera.arhivelenationale.ro (eANR) for a text and keep only the
results that have attached files (scanned registers, PDFs).

For each search, the script:
  1. walks through all result pages;
  2. opens each result's page and checks whether it has files;
  3. prints the PDF preview links of the results with files and saves them to a CSV;
  4. optionally (--idx), downloads the _IDX.pdf files (the register index).

The search ignores diacritics ("Marasesti" = "Mărășești").
Text containing spaces must be wrapped in quotes."""

HELP_EPILOG = """\
examples:
  %(prog)s "PLACE NAME"
      search a text and save the results to Archive_Results.csv

  %(prog)s "PLACE NAME1" "PLACE NAME2" -o Family_Results
      several searches in one run, saved to Family_Results.csv

  %(prog)s "PLACE NAME" --idx
      also download the _IDX.pdf files into the IDX/ folder

  %(prog)s "PLACE NAME" --idx --idx-dir IDX_Family
      download the _IDX.pdf files into a folder of your choice

CSV columns:
  query, title, reference_code, level, dates, files, file_count, record_url, previews
  (files = direct download links to the PDFs, without the _IDX index file;
   previews = links that open the PDF viewer)

notes:
  - the CSV file and the IDX folder are created next to the script;
  - IDX files that were already downloaded are skipped on later runs;
  - searches with thousands of results can take tens of minutes, because
    every result has to be checked individually."""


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
    args = parser.parse_args()

    queries = [q.strip() for q in args.queries if q.strip()]
    if not queries:
        parser.print_help()
        sys.exit(1)

    results: list[Result] = []
    seen: set[tuple[str, str]] = set()
    failures: list[str] = []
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

    with_files, failed_records = only_with_files(results)
    failures.extend(f"record {r.url} could not be checked: {error}" for r, error in failed_records)

    print()
    for r in with_files:
        print(f"\n{r.title} | {r.dates} | {r.reference_code}")
        for url, name in r.files:
            print(f"   {name}: {preview_url(url)}")

    csv_path = (Path(__file__).resolve().parent / args.output).with_suffix(".csv")
    write_csv(with_files, csv_path)
    print(f"\n🎉 {len(with_files)} of {len(results)} results have files. Saved to:\n   -> {csv_path}")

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
