"""Search downloaded _IDX.pdf files for a name."""

import argparse
import re
import sys
import unicodedata
from pathlib import Path
from types import ModuleType


def normalize_for_search(text: str) -> tuple[str, list[int]]:
    """Normalize text for matching and retain offsets into the original text."""
    normalized: list[str] = []
    original_offsets: list[int] = []

    for offset, character in enumerate(text):
        decomposed = unicodedata.normalize("NFKD", character).casefold()
        for item in decomposed:
            if unicodedata.category(item) == "Mn":
                continue
            if item.isspace():
                if normalized and normalized[-1] != " ":
                    normalized.append(" ")
                    original_offsets.append(offset)
            else:
                normalized.append(item)
                original_offsets.append(offset)

    while normalized and normalized[-1] == " ":
        normalized.pop()
        original_offsets.pop()

    return "".join(normalized), original_offsets


def find_matches(text: str, query: str, context_chars: int) -> list[str]:
    normalized_text, offsets = normalize_for_search(text)
    normalized_query, _ = normalize_for_search(query)
    if not normalized_query:
        return []

    snippets: list[str] = []
    cursor = 0
    while (match_start := normalized_text.find(normalized_query, cursor)) != -1:
        match_end = match_start + len(normalized_query)
        original_start = offsets[match_start]
        original_end = offsets[match_end - 1] + 1
        snippet_start = max(0, original_start - context_chars)
        snippet_end = min(len(text), original_end + context_chars)
        snippet = re.sub(r"\s+", " ", text[snippet_start:snippet_end]).strip()
        if snippet_start:
            snippet = "…" + snippet
        if snippet_end < len(text):
            snippet += "…"
        snippets.append(snippet)
        cursor = match_end

    return snippets


def search_pdfs(
    folder: Path, query: str, context_chars: int, pdf_module: ModuleType
) -> tuple[int, int]:
    pdfs = sorted(
        path for path in folder.iterdir()
        if path.is_file() and path.name.lower().endswith("_idx.pdf")
    )
    if not pdfs:
        print(f"No _IDX.pdf files found in: {folder}")
        return 0, 0

    total_matches = 0
    files_with_matches = 0
    failed_files: list[tuple[Path, Exception]] = []

    for pdf_path in pdfs:
        file_matches = 0
        try:
            with pdf_module.open(pdf_path) as document:
                for page_number, page in enumerate(document, start=1):
                    for snippet in find_matches(page.get_text(), query, context_chars):
                        if file_matches == 0:
                            print(f"\n{pdf_path.name}")
                        print(f"  page {page_number}: {snippet}")
                        file_matches += 1
        except (OSError, RuntimeError) as error:
            failed_files.append((pdf_path, error))
            print(f"\nCould not read {pdf_path.name}: {error}", file=sys.stderr)
            continue

        if file_matches:
            files_with_matches += 1
            total_matches += file_matches

    print(
        f"\nFound {total_matches} match(es) in "
        f"{files_with_matches} of {len(pdfs)} IDX file(s)."
    )
    if failed_files:
        print(f"{len(failed_files)} PDF file(s) could not be searched.", file=sys.stderr)
    return total_matches, len(failed_files)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Search downloaded _IDX.pdf files for a name. "
            "PDFs must contain a searchable text layer; image-only scans need OCR."
        )
    )
    parser.add_argument("name", help="name or text to search for (quote phrases)")
    parser.add_argument(
        "--idx-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "IDX",
        help="folder containing _IDX.pdf files (default: %(default)s)",
    )
    parser.add_argument(
        "--context",
        type=int,
        default=80,
        metavar="CHARS",
        help="number of surrounding characters to show (default: %(default)s)",
    )
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")

    if not args.name.strip():
        parser.error("name must not be empty")
    if args.context < 0:
        parser.error("--context must be zero or greater")
    if not args.idx_dir.is_dir():
        parser.error(f"IDX folder does not exist: {args.idx_dir}")

    try:
        import pymupdf
    except ImportError:
        parser.error("PyMuPDF is required; install it with: python -m pip install -r requirements.txt")

    _, failed_count = search_pdfs(args.idx_dir, args.name.strip(), args.context, pymupdf)
    if failed_count:
        sys.exit(1)


if __name__ == "__main__":
    main()
