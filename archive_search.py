"""Paginated text search on the eANR server."""

import json
import re
import time
import urllib.parse

from archive_common import API_URL, Result, extract, get

PAGE_SIZE = 100

ROW_RE = re.compile(r"<div[^>]*data-idx=['\"](\d+)['\"][^>]*class=['\"][^'\"]*\btblRow\b", re.IGNORECASE)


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


def search(query: str, max_pages: int | None = None, quiet: bool = False) -> list[Result]:
    """Return search results (with or without files), walking through all pages or the first `max_pages`."""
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
            if not quiet:
                print(f"🔎 [{query}] {total if total is not None else '?'} results in total")

        rows = list(ROW_RE.finditer(html))
        for i, row in enumerate(rows):
            end = rows[i + 1].start() if i + 1 < len(rows) else len(html)
            results.append(parse_row(html[row.end():end], row.group(1), query))

        if not quiet:
            print(f"   page {page}: {len(results)}/{total or '?'}")
        if not rows or len(rows) < PAGE_SIZE or (total is not None and len(results) >= total):
            break
        if max_pages is not None and page >= max_pages:
            break
        page += 1
        time.sleep(0.5)

    return results
