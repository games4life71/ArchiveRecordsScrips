"""Fond resolution, hierarchy traversal and local title filtering."""

import json
import re
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from html import unescape

from archive_common import API_URL, BASE_URL, Result, clean_html, extract, get
from archive_search import search

NODE_RE = re.compile(r"<div id='node_(\d+)'[^>]*class='treeNode([^']*)'", re.IGNORECASE)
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
    """Walk the whole hierarchy below `fond` and return (all records including the fond, failures)."""
    records = [fond]
    seen = {fond.cid}
    failures: list[str] = []
    frontier = [fond.cid]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while frontier:
            def job(pid: str) -> tuple[str, list[tuple[Result, bool]] | Exception]:
                try:
                    return pid, node_children(pid, query)
                except (OSError, ValueError) as error:
                    return pid, error

            next_frontier: list[str] = []
            for pid, outcome in pool.map(job, frontier):
                if isinstance(outcome, Exception):
                    failures.append(f"children of {BASE_URL}/cota/?cid={pid} could not be listed: {outcome}")
                    continue
                for record, has_children in outcome:
                    if record.cid in seen:
                        continue
                    seen.add(record.cid)
                    records.append(record)
                    if has_children:
                        next_frontier.append(record.cid)
            frontier = next_frontier
            print(f"\r🌳 {len(records)} records found in the fond so far", end="", flush=True)
    print()
    return records, failures


def fond_search(code: str, texts: list[str], workers: int) -> tuple[list[Result], list[str]]:
    """Return the records of a fond, optionally only those whose title contains one of `texts`."""
    fond = find_fond(code)
    if fond is None:
        raise SystemExit(
            f'❌ Fond "{code}" not found. Check the code (e.g. VN-F-00021) '
            "or pass the numeric cid from the record URL (.../cota/?cid=NUMBER)."
        )
    print(f"🗂️  {fond.reference_code} | {fond.title} | {fond.url}")
    fond.query = fond.reference_code
    records, failures = fond_records(fond, fond.reference_code, workers)
    if not texts:
        return records, failures

    filtered: list[Result] = []
    for text in texts:
        wanted = normalize_text(text)
        for record in records:
            if wanted in normalize_text(record.title):
                filtered.append(replace(record, query=text, files=[]))
        print(f"🔎 [{text}] {sum(1 for r in filtered if r.query == text)} records in the fond with it in the title")
    return filtered, failures
