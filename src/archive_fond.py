"""Fond resolution, hierarchy traversal and local title filtering."""

import json
import re
import unicodedata
import urllib.parse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from html import unescape
from pathlib import Path

from archive_common import API_URL, BASE_URL, Result, clean_html, extract, get
from archive_search import PAGE_SIZE, ROW_RE, parse_row, search

NODE_RE = re.compile(r"<div id='node_(\d+)'[^>]*class='treeNode([^']*)'", re.IGNORECASE)
# Field ids of the website's field search ("Căutare pe câmpuri").
REFERENCE_CODE_FIELD = "2"
# The hierarchy endpoint silently falls back to 10 rows per page above 100.
TREE_PAGE_SIZE = 100


def normalize_code(code: str) -> str:
    return re.sub(r"\s+", "", code).upper()


def normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text).casefold()
    return re.sub(r"\s+", " ", "".join(c for c in decomposed if unicodedata.category(c) != "Mn")).strip()


def parse_node(node_html: str, cid: str, query: str) -> Result:
    # Tree nodes have an icon link before the title link, unlike the search rows.
    cell = re.search(r"tblCol_title[^>]*>(.*?)(?:<br>|</div>)", node_html, re.DOTALL | re.IGNORECASE)
    title_cell = cell.group(1) if cell else ""
    links = re.findall(r"<a[^>]*>(.*?)</a>", title_cell, re.DOTALL)
    return Result(
        query=query,
        cid=cid,
        title=clean_html(links[-1]) if links else clean_html(title_cell),
        reference_code=extract(r"Cota UD:</b>(.*?)</div>", node_html),
        level=extract(r"tblCol_nivel[^>]*>(.*?)</div>", node_html),
        dates=extract(r"tblCol_date_extreme[^>]*>(.*?)</div>", node_html),
    )


def node_children(pid: str, query: str, workers: int = 1) -> list[tuple[Result, bool]]:
    """Return every direct child of a tree node as (record, has_children).

    The first page gives the total count; with `workers` > 1 the other pages are
    fetched at the same time.
    """
    def fetch(page: int, count: int) -> tuple[list[tuple[Result, bool]], int]:
        params = {
            "action": "get_node_children",
            "searchParams[pid]": pid,
            "searchParams[pg]": str(page),
            "searchParams[pgs]": str(TREE_PAGE_SIZE),
            "searchParams[count]": str(count),
            "searchParams[sort]": "TITLE",
        }
        response = json.loads(get(f"{API_URL}?{urllib.parse.urlencode(params)}", ajax=True))
        if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
            raise ValueError(f"Invalid hierarchy response for {pid}, page {page}")
        data = response["data"]
        if not isinstance(data.get("params"), dict) or "count" not in data["params"]:
            raise ValueError(f"Missing hierarchy count for {pid}, page {page}")
        html = data.get("nodeChildren") or ""
        nodes = list(NODE_RE.finditer(html))
        found = []
        for i, node in enumerate(nodes):
            end = nodes[i + 1].start() if i + 1 < len(nodes) else len(html)
            found.append((parse_node(html[node.end():end], node.group(1), query), "hasChildren" in node.group(2)))
        return found, int(data["params"]["count"])

    children, count = fetch(1, 0)
    pages = range(2, -(-count // TREE_PAGE_SIZE) + 1)
    if children and len(children) < count and pages:
        def job(page: int) -> list[tuple[Result, bool]]:
            return fetch(page, count)[0]

        if workers > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(pages))) as pool:
                results = list(pool.map(job, pages))
        else:
            results = map(job, pages)
        for page, found in zip(pages, results):
            if not found:
                raise ValueError(f"Incomplete hierarchy for {pid}, page {page}: {len(children)}/{count}")
            children.extend(found)
    if len(children) < count:
        raise ValueError(f"Incomplete hierarchy for {pid}: {len(children)}/{count}")
    return children


def find_fond(code: str) -> Result | None:
    """Find the record of a fond (or any unit) by its exact reference code, or by numeric cid."""
    if code.isdigit():
        html = get(f"{BASE_URL}/cota/?cid={code}")
        ref = re.search(r"cotaUD='([^']*)'", html)
        if not ref:
            return None
        level = re.search(r"cotaNiv='([^']*)'", html)
        return Result(
            query=code, cid=code,
            reference_code=unescape(ref.group(1)),
            title=extract(r"<h3 class='info_title'[^>]*>(.*?)</h3>", html),
            level=unescape(level.group(1)) if level else "",
        )
    wanted = normalize_code(code)
    for result in search(code, max_pages=3, quiet=True):
        if normalize_code(result.reference_code) == wanted:
            return result
    return None


def fond_records(fond: Result, query: str, workers: int) -> tuple[list[Result], list[str]]:
    """Walk the whole hierarchy below `fond` and return (all records including the fond, failures).

    A node's children are requested as soon as the node is found, so one slow branch
    does not hold up the others.
    """
    records = [fond]
    seen = {fond.cid}
    failures: list[str] = []

    def job(pid: str) -> list[tuple[Result, bool]] | Exception:
        try:
            return node_children(pid, query)
        except (OSError, ValueError) as error:
            return error

    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        pending = {pool.submit(job, fond.cid): fond.cid}
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                pid = pending.pop(future)
                outcome = future.result()
                if isinstance(outcome, Exception):
                    failures.append(f"children of {BASE_URL}/cota/?cid={pid} could not be listed: {outcome}")
                    continue
                for record, has_children in outcome:
                    if record.cid in seen:
                        continue
                    seen.add(record.cid)
                    records.append(record)
                    if has_children:
                        pending[pool.submit(job, record.cid)] = record.cid
            print(f"\r🌳 {len(records)} records found in the fond so far, "
                  f"{len(pending)} branches still loading", end="", flush=True)
    finally:
        # On Ctrl+C, don't wait for the branches that were not started yet.
        pool.shutdown(wait=False, cancel_futures=True)
    print()
    return records, failures


def records_with_files(code: str, progress: bool = False, workers: int = 1) -> list[Result]:
    """Every record whose reference code starts with `code` and that has attached files.

    Uses the website's field search with "only records with images or files" (sm=1).
    The first page gives the total, so with `workers` > 1 the other pages are fetched
    at the same time (each request is slow, whatever its size).
    """
    wanted = normalize_code(code)

    def fetch(page: int, total: int | None) -> tuple[list[Result], int, int | None]:
        """(matching records, rows on the page, total count if the page shows it)."""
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
        if total is not None:
            params.append(("searchParams[count]", str(total)))
        response = json.loads(get(f"{API_URL}?{urllib.parse.urlencode(params)}", ajax=True))
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            raise ValueError(f"invalid field search response for {code}, page {page}")
        html = data.get("htmlResult") or ""
        rows = [] if "empty_results" in html else list(ROW_RE.finditer(html))
        found: list[Result] = []
        for i, row in enumerate(rows):
            end = rows[i + 1].start() if i + 1 < len(rows) else len(html)
            record = parse_row(html[row.end():end], row.group(1), code)
            record_code = normalize_code(record.reference_code)
            # StartsWith would also accept e.g. VN-F-000210 for VN-F-00021.
            if record_code == wanted or record_code.startswith(wanted + "-"):
                found.append(record)
        count = re.search(r"data-count=['\"](\d+)['\"]", html)
        return found, len(rows), int(count.group(1)) if count else None

    def report(found: int, total: int | None) -> None:
        if progress:
            print(f"\r📄 {found}{f'/{total}' if total else ''} records with files found in the fond so far",
                  end="", flush=True)

    records, rows, total = fetch(1, None)
    report(len(records), total)
    if rows >= PAGE_SIZE and total is not None and workers > 1:
        pages = range(2, -(-total // PAGE_SIZE) + 1)
        pool = ThreadPoolExecutor(max_workers=min(workers, len(pages)))
        try:
            futures = {page: pool.submit(fetch, page, total) for page in pages}
            for page in pages:
                found, page_rows, _ = futures[page].result()
                if not page_rows:
                    raise ValueError(f"field search for {code} stopped at page {page}")
                records.extend(found)
                report(len(records), total)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    else:
        page = 1
        while rows >= PAGE_SIZE:
            page += 1
            found, rows, _ = fetch(page, total)
            records.extend(found)
            report(len(records), total)
    if progress:
        print()
    return records


def base_code(code: str) -> str:
    """The reference code without trailing text, e.g. "NT-F-00031-3-1 ADJUDENI" -> "NT-F-00031-3-1"."""
    parts = code.split()
    return parts[0].upper() if parts else ""


def unit_titles(fond: Result, records: list[Result], workers: int) -> dict[str, str]:
    """Reference code -> title of the units between `fond` and its `records` (e.g. communes).

    Only units at least two code segments above a record are opened (record codes end in
    year-number, e.g. NT-F-00031-3-47-1917-1), so the dossiers themselves are not listed.
    """
    record_codes = [base_code(r.reference_code) for r in records]

    def worth_opening(code: str) -> bool:
        depth = code.count("-")
        return any(rc.startswith(code + "-") and rc.count("-") - depth >= 3 for rc in record_codes)

    titles: dict[str, str] = {}
    frontier = [fond.cid] if worth_opening(base_code(fond.reference_code)) else []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while frontier:
            next_frontier: list[str] = []
            for children in pool.map(lambda pid: node_children(pid, "", workers), frontier):
                for child, has_children in children:
                    code = base_code(child.reference_code)
                    extra = child.reference_code.split(None, 1)
                    title = child.title or (extra[1].strip() if len(extra) > 1 else "")
                    if code and title:
                        titles[code] = title
                    if has_children and code and worth_opening(code):
                        next_frontier.append(child.cid)
            frontier = next_frontier
    return titles


def add_units(records: list[Result], titles: dict[str, str]) -> None:
    for record in records:
        parts = base_code(record.reference_code).split("-")
        record.unit = " / ".join(
            titles[code] for code in ("-".join(parts[:i]) for i in range(1, len(parts))) if code in titles
        )


def fond_units(fond: Result, records: list[Result], workers: int, cache_path: Path | None,
               refresh: bool = False) -> None:
    """Fill in `record.unit`, using (and updating) the per-fond cache of unit titles."""
    key = base_code(fond.reference_code)
    cache: dict = {}
    if cache_path and cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
    titles = None if refresh else cache.get(key)
    if not isinstance(titles, dict):
        print("🏘️  Reading the names of the units above the records (e.g. communes)...", flush=True)
        try:
            titles = unit_titles(fond, records, workers)
        except (OSError, ValueError) as error:
            print(f"⚠️  Could not read the unit names ({error}); the title filter only sees the record titles")
            return
        if cache_path:
            cache[key] = titles
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    add_units(records, titles)


def fond_search(
    code: str, texts: list[str], workers: int, units_cache: Path | None = None, refresh: bool = False
) -> tuple[list[Result], list[str]]:
    """Return the records of a fond, optionally only those whose title contains one of `texts`."""
    fond = find_fond(code)
    if fond is None:
        raise SystemExit(
            f'❌ Fond "{code}" not found. Check the code (e.g. VN-F-00021) '
            "or pass the numeric cid from the record URL (.../cota/?cid=NUMBER)."
        )
    print(f"🗂️  {fond.reference_code} | {fond.title} | {fond.url}")
    fond.query = fond.reference_code
    try:
        # Only records with files are kept in the end, and the field search returns just
        # those, 100 per request; walking the tree needs one request per branch.
        records, failures = records_with_files(fond.reference_code, progress=True, workers=workers), []
        for record in records:
            record.query = fond.reference_code
    except (OSError, ValueError) as error:
        print(f"\n⚠️  Quick search failed ({error}); walking the whole fond instead (slower)")
        records, failures = fond_records(fond, fond.reference_code, workers)
    fond_units(fond, records, workers, units_cache, refresh)
    if not texts:
        return records, failures

    filtered: list[Result] = []
    for text in texts:
        wanted = normalize_text(text)
        for record in records:
            if wanted in normalize_text(f"{record.title} {record.unit}"):
                filtered.append(replace(record, query=text, files=[]))
        print(f"🔎 [{text}] {sum(1 for r in filtered if r.query == text)} records in the fond with it in the title or unit")
    return filtered, failures
