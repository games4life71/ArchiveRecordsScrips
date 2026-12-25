"""Shared archive record model, URLs, HTTP requests and HTML helpers."""

import http.client
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html import unescape

BASE_URL = "https://descopera.arhivelenationale.ro"
API_URL = f"{BASE_URL}/wp-admin/admin-ajax.php"
PDF_VIEWER_URL = f"{BASE_URL}/wp-content/themes/anr-theme/libs/pdfjs/web/viewer.html"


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


@dataclass
class Result:
    query: str
    cid: str
    title: str = ""
    reference_code: str = ""
    level: str = ""
    dates: str = ""
    files: list[tuple[str, str]] = field(default_factory=list)
    # Titles of the units above the record inside its fond (e.g. the commune), " / "-separated.
    unit: str = ""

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
        except (OSError, http.client.HTTPException) as error:
            if attempt == 2:
                # Callers handle OSError; a cut-off response is reported the same way.
                if isinstance(error, OSError):
                    raise
                raise OSError(f"{type(error).__name__}: {error}") from error
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")
