"""Record attachments, cache persistence, IDX downloads and CSV export."""

import csv
import json
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from typing import Any

from archive_common import HEADERS, Result, get, preview_url

MAX_WORKERS = 4
# Record pages take ~2.6 s each on the server side; more parallel requests help, but stay polite.
DEFAULT_CHECK_WORKERS = 8
CACHE_FILE = "records_cache.json"

FILE_RE = re.compile(
    r"<div class='file_item'><a href='([^']+)'.*?data-title='([^']*)'",
    re.DOTALL,
)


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


def load_cache(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"⚠️  Ignoring unreadable cache {path.name}: {error}")
        return {}


def save_cache(cache: dict[str, Any], path: Path) -> None:
    temp_path = path.with_name(path.name + ".part")
    temp_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    temp_path.replace(path)


def only_with_files(
    results: list[Result], cache: dict[str, Any] | None = None, workers: int = DEFAULT_CHECK_WORKERS
) -> tuple[list[Result], list[tuple[Result, Exception]]]:
    """Return (results with files, records whose page could not be loaded).

    Records found in `cache` (cid -> file list) are not fetched again; newly checked
    records are added to it.
    """
    cache = {} if cache is None else cache
    to_check: dict[str, Result] = {}
    for result in results:
        if result.cid not in cache:
            to_check.setdefault(result.cid, result)

    cached = len(results) - sum(1 for r in results if r.cid in to_check)
    failed_cids: dict[str, Exception] = {}
    total = len(to_check)
    if cached:
        print(f"📂 {cached} of {len(results)} records already checked before (cache), {total} to check")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for done, (result, error) in enumerate(pool.map(try_load_files, to_check.values()), 1):
            if error is not None:
                failed_cids[result.cid] = error
            else:
                cache[result.cid] = {"files": [list(file) for file in result.files], "checked": time.strftime("%Y-%m-%d")}
            print(f"\r📂 Checked {done}/{total} records, {len(failed_cids)} failed", end="", flush=True)
    if total:
        print()

    with_files: list[Result] = []
    failed: list[tuple[Result, Exception]] = []
    for result in results:
        if result.cid in failed_cids:
            failed.append((result, failed_cids[result.cid]))
            continue
        result.files = [(url, name) for url, name in cache[result.cid]["files"]]
        if result.files:
            with_files.append(result)
    return with_files, failed


def is_idx(filename: str) -> bool:
    return re.search(r"_IDX\.pdf$", filename, re.IGNORECASE) is not None


def has_idx(result: Result) -> bool:
    return any(is_idx(name) for _, name in result.files)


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


def write_csv(results: list[Result], path: Path, unchecked: frozenset[str] = frozenset()) -> None:
    """Write `results`; records whose cid is in `unchecked` were not opened, so their
    file columns are left empty instead of saying they have no files."""
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow([
            "query", "title", "unit", "reference_code", "level", "dates", "files", "file_count", "has_idx", "record_url",
            "previews",
        ])
        for r in results:
            if r.cid in unchecked:
                writer.writerow([r.query, r.title, r.unit, r.reference_code, r.level, r.dates, "", "", "", r.url, ""])
                continue
            writer.writerow([
                r.query, r.title, r.unit, r.reference_code, r.level, r.dates,
                " | ".join(url for url, name in r.files if not is_idx(name)),
                len(r.files),
                "yes" if has_idx(r) else "no",
                r.url,
                " | ".join(preview_url(url) for url, _ in r.files),
            ])
