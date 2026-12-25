"""Simple browser UI for the archive scripts.

Start it from the project folder with:
    streamlit run src/app.py

Every action runs the existing command-line script, exactly as from a terminal, and then
shows the CSV it produced. Paths are set in the "Configurare" tab and saved in
app_config.json next to this file.
"""

import codecs
import csv
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import streamlit as st

from archive_common import preview_url
from list_fonds import list_counties, load_scans_cache

SRC = Path(__file__).resolve().parent
CONFIG_FILE = SRC / "app_config.json"
DEFAULT_OUT = SRC.parent / "out"
# Predefined layout under the Data root: config key -> path relative to the root.
DATA_LAYOUT = {
    "csv_dir": "CSV",
    "idx_dir": "IDX",
    "pages_dir": "Pages",
    "pdf_cache_dir": "PDF_Cache",
    "records_cache": "records_cache.json",
    "fonds_cache": "fonds_scans_cache.json",
    "counties_cache": "counties.json",
    "favorites_dir": "Favorite",
}
DEFAULTS: dict[str, str | int] = {
    "data_root": str(DEFAULT_OUT),
    **{key: str(DEFAULT_OUT / relative) for key, relative in DATA_LAYOUT.items()},
    "workers": 8,
}
PATH_LABELS = {
    "csv_dir": "Folder pentru rezultatele CSV",
    "idx_dir": "Folder pentru indexurile _IDX.pdf (câte un subfolder pe căutare)",
    "pages_dir": "Folder pentru paginile extrase din registre",
    "pdf_cache_dir": "Folder cache pentru PDF-urile mari descărcate (~100 MB fiecare)",
    "records_cache": "Fișier cache cu dosarele deja verificate",
    "fonds_cache": "Fișier cache cu numărul de dosare scanate din fiecare fond",
    "counties_cache": "Fișier cache cu lista județelor și cid-urile lor",
    "favorites_dir": "Folder pentru paginile favorite",
}
LOG_LINES = 15
# Shown while a script runs: blocks clicks on the whole page (tabs included), except the
# "<key>_stop" button. Streamlit drops it on the next rerun, which unlocks the page.
LOCK_CSS = """
<style>
[data-testid="stMainBlockContainer"] { pointer-events: none; }
[data-testid="stMainBlockContainer"] [class*="st-key-"][class*="_stop"] { pointer-events: auto; }
[data-testid="stMainBlockContainer"] [role="tablist"] { opacity: 0.4; }
</style>
"""
# Scripts are started through this snippet. On Windows the Stop button sends Ctrl+Break,
# which would kill a script outright; mapping it to Ctrl+C lets the script save its caches.
CHILD_BOOTSTRAP = (
    "import runpy, signal, sys\n"
    "if hasattr(signal, 'SIGBREAK'):\n"
    "    signal.signal(signal.SIGBREAK, signal.default_int_handler)\n"
    "sys.argv = sys.argv[1:]\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
)


# ----------------------------------------------------------------------------- config

def load_config(path: Path = CONFIG_FILE) -> dict[str, str | int]:
    config = dict(DEFAULTS)
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        config.update({key: value for key, value in saved.items() if key in DEFAULTS})
        # Configs saved before the Data root existed: use the folder that holds the CSV folder.
        if "data_root" not in saved and "csv_dir" in saved:
            config["data_root"] = str(Path(saved["csv_dir"]).parent)
        # Folders added to the layout later go under the saved Data root.
        for key, relative in DATA_LAYOUT.items():
            if key not in saved:
                config[key] = str(Path(config["data_root"]) / relative)
    return config


def data_layout_paths(root: Path) -> dict[str, str]:
    return {key: str(root / relative) for key, relative in DATA_LAYOUT.items()}


def save_config(config: dict[str, str | int], path: Path = CONFIG_FILE) -> None:
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")


def apply_data_layout(config: dict[str, str | int], root: Path) -> dict[str, str | int]:
    """Point every path at the predefined layout under `root`, create its folders, return the new config."""
    updated = {**config, "data_root": str(root), **data_layout_paths(root)}
    for relative in DATA_LAYOUT.values():
        path = root / relative
        (path.parent if path.suffix else path).mkdir(parents=True, exist_ok=True)
    return updated


def slug(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("_") or "rezultate"


# ----------------------------------------------------------------------------- running scripts

def run_script(script: str, args: list[str], output_box) -> tuple[int, list[str]]:
    """Run a script from src/, showing its output live in `output_box`; return (exit code, lines).

    Progress lines that the scripts rewrite with "\\r" replace each other instead of piling up.
    If Streamlit interrupts the run (Stop button, page closed), the script is stopped the
    same way as Ctrl+C in a terminal, so it still saves its caches.
    """
    command = [sys.executable, "-u", "-c", CHILD_BOOTSTRAP, str(SRC / script), *args]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    process = subprocess.Popen(
        command, cwd=SRC, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, **extra
    )
    chunks: queue.Queue[bytes | None] = queue.Queue()

    def pump() -> None:
        for chunk in iter(lambda: os.read(process.stdout.fileno(), 4096), b""):
            chunks.put(chunk)
        chunks.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    lines: list[str] = []
    current = ""
    finished = False
    try:
        while not finished:
            try:
                chunk = chunks.get(timeout=0.3)
            except queue.Empty:
                chunk = b""
            if chunk is None:
                finished = True
                chunk = b""
            for part in re.split(r"(\r\n|\r|\n)", decoder.decode(chunk, final=finished)):
                if part in ("\n", "\r\n"):
                    lines.append(current)
                    current = ""
                elif part == "\r":
                    current = ""
                else:
                    current += part
            # Each update is also the point where Streamlit can interrupt this loop.
            output_box.code("\n".join((lines + [current])[-LOG_LINES:]) or "…", language=None)
        process.wait()
    finally:
        if process.poll() is None:
            if os.name == "nt":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        reader.join(timeout=5)
        process.stdout.close()
    if current:
        lines.append(current)
    return process.returncode, lines


def saved_path(lines: list[str]) -> Path | None:
    """The CSV path the scripts print after "-> " or "to: "."""
    for line in reversed(lines):
        match = re.search(r"(?:->|to:)\s+(.+\.csv)\s*$", line)
        if match:
            return Path(match.group(1).strip())
    return None


def run_with_ui(key: str, script: str, args: list[str]) -> list[str] | None:
    """Run a script with a Stop button and a live log; return its output lines, or None if stopped."""
    st.session_state[f"{key}_running"] = True
    lock_box = st.empty()
    lock_box.markdown(LOCK_CSS, unsafe_allow_html=True)
    stop_box = st.empty()
    stop_box.button("⏹ Oprește", key=f"{key}_stop", type="secondary",
                    help="Restul aplicației e blocat până se termină sau oprești căutarea.")
    with st.status("Rulează…", expanded=True) as status:
        code, lines = run_script(script, args, st.empty())
        status.update(
            label="Gata" if code == 0 else "Gata, cu probleme (vezi mesajele de mai sus)",
            state="complete" if code == 0 else "error",
            expanded=code != 0,
        )
    stop_box.empty()
    lock_box.empty()
    st.session_state[f"{key}_running"] = False
    return lines


def show_interrupted(key: str) -> None:
    if st.session_state.get(f"{key}_running"):
        st.warning("Rularea anterioară a fost oprită. Ce s-a terminat până atunci a rămas salvat în cache.")
        st.session_state[f"{key}_running"] = False


def open_local(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


def read_csv(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, encoding="utf-8-sig", dtype=str, keep_default_na=False)


def csv_download(path: Path, key: str) -> None:
    st.download_button("⬇️ Descarcă CSV", path.read_bytes(), file_name=path.name, mime="text/csv", key=key)


# ----------------------------------------------------------------------------- tabs

def search_tab(config: dict) -> None:
    st.subheader("🔎 Căutare în arhivă")
    show_interrupted("search")
    # Set by the Fonduri tab; applied here, before the widgets exist in this run.
    if pending := st.session_state.pop("pending_fond", None):
        st.session_state["search_mode"] = "Tot un fond"
        st.session_state["fond_code"] = pending
    mode = st.radio(
        "Ce cauți", ["Text", "Tot un fond"], horizontal=True, key="search_mode",
        help="„Text” folosește căutarea site-ului. „Tot un fond” parcurge toate dosarele unui fond.",
    )
    if mode == "Text":
        queries_text = st.text_area(
            "Text de căutat (o căutare pe rând)", key="search_queries",
            placeholder="Matca Tecuci stare civila\nMarasesti Dogaru",
            help="Cuvintele de pe un rând trebuie să apară toate. Mai multe rânduri = mai multe căutări.",
        )
        fond_code = ""
        name_default = slug(queries_text.splitlines()[0]) if queries_text.strip() else "Rezultate"
    else:
        fond_code = st.text_input("Codul fondului sau cid-ul lui", key="fond_code", placeholder="VN-F-00021")
        queries_text = st.text_area(
            "Doar dosarele cu aceste cuvinte în titlu (opțional, unul pe rând)", key="fond_titles",
        )
        name_default = slug(fond_code) if fond_code.strip() else "Fond"

    queries = [line.strip() for line in queries_text.splitlines() if line.strip()]
    col1, col2 = st.columns(2)
    name = col1.text_input("Numele rezultatului (CSV și subfolderul IDX)", value=name_default, key=f"search_name_{name_default}")
    list_only = col2.checkbox(
        "Doar lista (fără să deschidă fiecare dosar)", key="search_list_only",
        help="Mult mai rapid: nu citește fișierele fiecărui dosar, deci fără linkuri PDF și fără indexuri. "
             "Dosarele verificate deja (din cache) își păstrează fișierele.",
    )
    download_idx = col2.checkbox("Descarcă indexurile _IDX.pdf", value=True, key="search_idx",
                                 disabled=list_only) and not list_only
    refresh = col2.checkbox("Reverifică toate dosarele (ignoră cache-ul)", key="search_refresh")

    can_run = bool(fond_code.strip()) if mode == "Tot un fond" else bool(queries)
    if st.button("Caută", type="primary", disabled=not can_run, key="search_run"):
        csv_dir, cache = Path(config["csv_dir"]), Path(config["records_cache"])
        csv_dir.mkdir(parents=True, exist_ok=True)
        cache.parent.mkdir(parents=True, exist_ok=True)
        args = [*queries, "-o", str(csv_dir / slug(name)), "--cache-file", str(cache),
                "--workers", str(config["workers"])]
        if mode == "Tot un fond":
            args += ["--fond-bulk", fond_code.strip()]
        if list_only:
            args.append("--list-only")
        elif download_idx:
            args += ["--idx", "--idx-dir", str(Path(config["idx_dir"]) / slug(name))]
        if refresh:
            args.append("--refresh")
        lines = run_with_ui("search", "script_arhive.py", args)
        st.session_state["search_csv"] = str(saved_path(lines) or (csv_dir / slug(name)).with_suffix(".csv"))

    path = Path(st.session_state.get("search_csv", ""))
    if not path.is_file():
        return
    table = read_csv(path)
    st.markdown(f"**{len(table)} dosare** · `{path}`")
    if table.empty:
        return
    table["pdf"] = [preview_url(files.split(" | ")[0]) if files else "" for files in table["files"]]
    title_filter = st.text_input("Filtrează după titlu sau unitate", key="search_filter")
    if title_filter:
        searched = table["title"] + " " + table.get("unit", "")
        table = table[searched.str.contains(title_filter, case=False, regex=False)]
    columns = [c for c in ["query", "title", "unit", "dates", "reference_code", "level", "has_idx", "file_count",
                           "pdf", "record_url"] if c in table.columns]
    st.dataframe(
        table[columns], hide_index=True, width="stretch",
        column_config={
            "query": "Căutare", "title": "Titlu", "unit": "Unitate (comuna)", "dates": "Ani", "reference_code": "Cotă",
            "level": "Nivel", "has_idx": "Are index", "file_count": "Fișiere",
            "pdf": st.column_config.LinkColumn("PDF", display_text="Deschide"),
            "record_url": st.column_config.LinkColumn("Pagina", display_text="Pagina"),
        },
    )
    csv_download(path, "search_download")


def saved_fonds_csvs(folder: Path) -> dict[str, Path]:
    """County cid -> the newest fonds CSV in `folder` that list_fonds.py saved for it."""
    found: dict[str, Path] = {}
    for path in sorted(folder.glob("*.csv")) if folder.is_dir() else []:
        try:
            with path.open(encoding="utf-8-sig", newline="") as f:
                first = next(csv.DictReader(f), None)
        except (OSError, UnicodeDecodeError, csv.Error):
            continue
        cid = (first or {}).get("county_cid")
        if cid and (cid not in found or path.stat().st_mtime > found[cid].stat().st_mtime):
            found[cid] = path
    return found


def saved_fonds_csv(folder: Path, county_cid: str) -> Path | None:
    return saved_fonds_csvs(folder).get(county_cid)


def load_counties(path: Path, refresh: bool = False) -> list[dict[str, str]]:
    """[{"name", "cid"}] of every county: from the cache file, or from the website (then cached)."""
    if not refresh:
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = None
        if isinstance(saved, list) and saved and all(
            isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("cid"), str)
            for c in saved
        ):
            return saved
    counties = [{"name": name, "cid": cid} for name, cid in list_counties()]
    if not counties:
        raise ValueError("site-ul nu a întors niciun județ")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(counties, ensure_ascii=False, indent=2), encoding="utf-8")
    return counties


MANUAL_CID = "manual"


def request_counties_refresh() -> None:
    st.session_state["counties_refresh"] = True


def county_picker(config: dict, column, saved: dict[str, Path]) -> str:
    """County list with the cid filled in; falls back to typing the cid when the list is unavailable."""
    counties: list[dict[str, str]] = []
    try:
        counties = load_counties(Path(config["counties_cache"]),
                                 refresh=st.session_state.pop("counties_refresh", False))
    except (OSError, ValueError) as error:
        column.warning(f"Nu am putut încărca lista județelor ({error}). Scrie cid-ul de mână.")
    names = {c["cid"]: c["name"] for c in counties}
    choice = MANUAL_CID
    if counties:
        options = [*names, MANUAL_CID]
        default = "8070533" if "8070533" in names else options[0]
        pick_col, refresh_col = column.columns([5, 1], vertical_alignment="bottom")
        choice = pick_col.selectbox(
            "Județul", options, index=options.index(default), key="county_choice",
            format_func=lambda cid: "✏️ Alt cid (îl scriu eu)" if cid == MANUAL_CID
            else f"{names[cid]}{'  💾' if cid in saved else ''}",
            help="Scrie câteva litere ca să cauți. 💾 = lista de fonduri e deja salvată pe disc.",
        )
        refresh_col.button("🔄", key="counties_refresh_button", on_click=request_counties_refresh,
                           help="Reîncarcă lista județelor de pe site")
    if choice != MANUAL_CID:
        column.caption(f"cid: `{choice}`")
        return choice
    return column.text_input(
        "cid-ul județului", value="8070533", key="county_cid",
        help="Numărul de după cid= în adresa județului din „Navigare” (8070533 = VRANCEA).",
    ).strip()


def fonds_tab(config: dict) -> None:
    st.subheader("🗂️ Fondurile unui județ")
    show_interrupted("fonds")
    csv_dir = Path(config["csv_dir"])
    saved_csvs = saved_fonds_csvs(csv_dir)
    col1, col2 = st.columns(2)
    county = county_picker(config, col1, saved_csvs)
    scans = col2.checkbox(
        "Numără și dosarele scanate din fiecare fond", key="fonds_scans",
        help="Durează: câteva secunde pe fond, câteva minute pentru fondurile mari. "
             "Numărătorile se păstrează în cache: se numără doar fondurile care nu sunt deja numărate, "
             "iar cele din cache apar în tabel și fără bifa asta.",
    )
    refresh_scans = col2.checkbox(
        "Renumără toate fondurile (ignoră cache-ul)", key="fonds_refresh_scans",
    )
    saved = saved_csvs.get(county) if county.isdigit() else None
    common = ["--workers", str(config["workers"]), "--scans-cache", str(config["fonds_cache"])]
    if saved:
        # Overwrite the saved list in place, whatever its file name.
        common += ["-o", saved.stem, "--out-dir", str(saved.parent)]
    else:
        common += ["--out-dir", str(csv_dir)]
    count_flags = ["--scan-only-media", *(["--refresh-scans"] if refresh_scans else [])]
    run_col, count_col = st.columns(2)
    label = "🔄 Reîmprospătează lista de pe site" if saved else "Listează fondurile"
    run_clicked = run_col.button(label, type="primary", disabled=not county.isdigit(), key="fonds_run",
                                 width="stretch")
    count_clicked = bool(saved) and count_col.button(
        "🖼️ Numără dosarele scanate (fără reîmprospătare)", key="fonds_count", width="stretch",
        help="Folosește lista salvată pe disc, fără s-o mai descarce de pe site.",
    )
    if run_clicked:
        run_with_ui("fonds", "list_fonds.py", [county, *common, *(count_flags if scans else [])])
        saved = saved_fonds_csv(csv_dir, county)
    elif count_clicked:
        run_with_ui("fonds", "list_fonds.py",
                    [county, "--from-csv", str(saved), *common, *count_flags])
        saved = saved_fonds_csv(csv_dir, county)

    if saved is None:
        return
    path = saved
    updated = time.strftime("%d.%m.%Y %H:%M", time.localtime(path.stat().st_mtime))
    st.caption(f"📁 Salvat pe disc pe {updated} · apasă „Reîmprospătează” pentru date noi de pe site.")
    table = read_csv(path)
    # Counts finished after the CSV was written (e.g. a stopped count) are only in the cache.
    cached = load_scans_cache(Path(config["fonds_cache"]))
    if cached and "cid" in table.columns:
        from_cache = table["cid"].map(lambda cid: str(cached[cid]) if cid in cached else "")
        if "scanned_records" in table.columns:
            table["scanned_records"] = from_cache.where(from_cache != "", table["scanned_records"])
        else:
            table["scanned_records"] = from_cache
    has_scans = "scanned_records" in table.columns
    if has_scans and st.checkbox("Doar fondurile cu scanări", value=True, key="fonds_only_scans"):
        table = table[pd.to_numeric(table["scanned_records"], errors="coerce").fillna(0) > 0]
    title_filter = st.text_input("Filtrează după titlu sau cotă", key="fonds_filter")
    if title_filter:
        mask = (table["title"].str.contains(title_filter, case=False, regex=False)
                | table["reference_code"].str.contains(title_filter, case=False, regex=False))
        table = table[mask]
    st.markdown(f"**{len(table)} fonduri** · `{path}` · selectează un rând ca să-l cauți")
    columns = ["reference_code", "title", "dates", *(["scanned_records"] if has_scans else []), "url"]
    event = st.dataframe(
        table[columns], hide_index=True, width="stretch",
        on_select="rerun", selection_mode="single-row", key="fonds_table",
        column_config={
            "reference_code": "Cotă", "title": "Titlu", "dates": "Ani",
            "scanned_records": st.column_config.NumberColumn("Dosare scanate"),
            "url": st.column_config.LinkColumn("Pagina", display_text="Pagina"),
        },
    )
    rows = event.selection.rows if event else []
    if rows:
        code = table.iloc[rows[0]]["reference_code"]
        if st.button(f"Caută tot fondul {code} în tabul Căutare", key="fonds_use"):
            st.session_state["pending_fond"] = code
            st.session_state["fonds_used"] = code
            st.rerun()
    if used := st.session_state.pop("fonds_used", None):
        st.success(f"Am pus {used} în tabul Căutare. Deschide-l și apasă „Caută”.")
    csv_download(path, "fonds_download")


def idx_folders(root: Path) -> list[Path]:
    """`root` and its subfolders that contain _IDX.pdf files."""
    folders = [root] if root.is_dir() else []
    if root.is_dir():
        folders += sorted(p for p in root.iterdir() if p.is_dir() and any(p.glob("*_IDX.pdf")))
    return folders


def idx_tab(config: dict) -> None:
    st.subheader("👤 Caută persoane în indexuri")
    show_interrupted("idx")
    names_text = st.text_area("Nume (unul pe rând)", key="idx_names", placeholder="Dogaru\nElena Botescu")
    names = [line.strip() for line in names_text.splitlines() if line.strip()]
    root = Path(config["idx_dir"])
    folders = idx_folders(root)
    folder = st.selectbox(
        "Indexurile în care cauți", folders, key="idx_folder",
        format_func=lambda p: f"{p.name}/ ({len(list(p.glob('*_IDX.pdf')))} indexuri)",
    )
    if not folders:
        st.info(f"Nu există încă indexuri în `{root}`. Descarcă-le din tabul Căutare, cu bifa „Descarcă indexurile”.")
    col1, col2 = st.columns(2)
    pages = col1.checkbox("Extrage paginile găsite din registre", key="idx_pages",
                          help="Descarcă registrul întreg o singură dată (în cache) și salvează doar paginile.")
    context = col2.number_input("Pagini înainte/după", min_value=0, max_value=5, value=1, key="idx_context",
                                disabled=not pages)

    if st.button("Caută în indexuri", type="primary", disabled=not (names and folder), key="idx_run"):
        csv_dir = Path(config["csv_dir"])
        csv_dir.mkdir(parents=True, exist_ok=True)
        csv_path = csv_dir / f"Persoane_{slug(names[0])}.csv"
        args = [*names, "--idx-dir", str(folder), "-o", str(csv_path)]
        if pages:
            args += ["--pages", "--context", str(context), "--pages-dir", str(config["pages_dir"]),
                     "--cache-dir", str(config["pdf_cache_dir"])]
        run_with_ui("idx", "search_idx.py", args)
        st.session_state["idx_csv"] = str(csv_path)

    path = Path(st.session_state.get("idx_csv", ""))
    if not path.is_file():
        return
    table = read_csv(path)
    st.markdown(f"**{len(table)} persoane găsite** · `{path}`")
    if table.empty:
        return
    columns = [c for c in ["query", "Nume", "Data eveniment", "Localitate (adresa)", "Tip eveniment",
                           "Nr act", "pdf_file", "page_file"] if c in table.columns]
    st.dataframe(table[columns], hide_index=True, width="stretch",
                 column_config={"query": "Căutare", "pdf_file": "Index", "page_file": "Pagini extrase"})
    if "page_file" in table.columns:
        extracted = [p for p in table["page_file"] if p]
        if extracted:
            chosen = st.selectbox("Pagini extrase", extracted, key="idx_page_choice",
                                  format_func=lambda p: Path(p).name)
            page_path = (path.parent / chosen).resolve()
            col1, col2 = st.columns(2)
            if col1.button("📄 Deschide", key="idx_open", disabled=not page_path.is_file()):
                open_local(page_path)
            if page_path.is_file():
                col2.download_button("⬇️ Descarcă PDF", page_path.read_bytes(), file_name=page_path.name,
                                     mime="application/pdf", key="idx_page_download")
    csv_download(path, "idx_download")


def page_pdfs(folder: Path) -> list[Path]:
    """Extracted page PDFs under `folder`, including its per-search subfolders."""
    return sorted(folder.rglob("*.pdf")) if folder.is_dir() else []


def add_favorite(source: Path, name: str, folder: Path) -> Path:
    """Copy `source` into `folder` as "<name>.pdf"; never overwrites an existing favorite."""
    clean = re.sub(r'[\\/:*?"<>|]+', "_", name.strip())
    clean = re.sub(r"\.pdf$", "", clean, flags=re.IGNORECASE).strip(" .")
    if not clean:
        raise ValueError("Scrie un nume pentru favorit.")
    target = folder / f"{clean}.pdf"
    if target.exists():
        raise FileExistsError(f"Există deja un favorit numit „{clean}”.")
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return target


def favorites_tab(config: dict) -> None:
    st.subheader("⭐ Favorite")
    pages_root, favorites_root = Path(config["pages_dir"]), Path(config["favorites_dir"])
    pages = page_pdfs(pages_root)
    if not pages:
        st.info(f"Nu există încă pagini extrase în `{pages_root}`. Extrage-le din tabul Indexuri.")
    else:
        page = st.selectbox("Pagina extrasă", pages, key="fav_page",
                            format_func=lambda p: str(p.relative_to(pages_root)))
        name = st.text_input("Numele sub care o salvezi", value=page.stem, key=f"fav_name_{page}")
        if st.button("⭐ Adaugă la favorite", type="primary", disabled=not name.strip(), key="fav_add"):
            try:
                target = add_favorite(page, name, favorites_root)
            except (ValueError, OSError) as error:
                st.error(str(error))
            else:
                st.success(f"Adăugat la favorite: {target.stem}")

    st.divider()
    favorites = sorted(favorites_root.glob("*.pdf")) if favorites_root.is_dir() else []
    st.markdown(f"**{len(favorites)} favorite** · `{favorites_root}`")
    for favorite in favorites:
        name_col, open_col, download_col, delete_col = st.columns([8, 1, 1, 1])
        name_col.write(favorite.stem)
        if open_col.button("📄", key=f"fav_open_{favorite.name}", help="Deschide"):
            open_local(favorite)
        download_col.download_button("⬇️", favorite.read_bytes(), file_name=favorite.name,
                                     mime="application/pdf", key=f"fav_download_{favorite.name}",
                                     help="Descarcă")
        if delete_col.button("🗑️", key=f"fav_delete_{favorite.name}", help="Șterge din favorite"):
            favorite.unlink(missing_ok=True)
            st.rerun()


def follow_data_root() -> None:
    """Called when the Data root field changes: move every path field under the new root."""
    root = st.session_state["config_data_root"].strip()
    if root:
        for key, path in data_layout_paths(Path(root).expanduser()).items():
            st.session_state[f"config_{key}"] = path


def config_tab(config: dict) -> None:
    st.subheader("⚙️ Configurare")
    st.caption(f"Setările se salvează în `{CONFIG_FILE}`. Implicit totul merge în `{DEFAULT_OUT}`.")
    for key in ["data_root", *PATH_LABELS]:
        st.session_state.setdefault(f"config_{key}", str(config[key]))
    edited = dict(config)
    st.markdown("**📁 Structură predefinită de foldere**")
    root_col, button_col = st.columns([4, 1], vertical_alignment="bottom")
    edited["data_root"] = root_col.text_input(
        "Folderul rădăcină Data", key="config_data_root", on_change=follow_data_root,
        help="Când îl schimbi, toate folderele de mai jos se mută sub el.",
    )
    st.caption("Structura: " + ", ".join(f"`{name}`" for name in DATA_LAYOUT.values()))
    if button_col.button("Încarcă structura", key="config_layout",
                         disabled=not edited["data_root"].strip()):
        try:
            save_config(apply_data_layout(edited, Path(edited["data_root"].strip()).expanduser()))
        except OSError as error:
            st.error(f"Nu am putut crea folderele: {error}")
        else:
            for key in ["data_root", *PATH_LABELS]:
                st.session_state.pop(f"config_{key}", None)
            st.session_state["config_layout_done"] = True
            st.rerun()
    if st.session_state.pop("config_layout_done", False):
        st.success("Structura a fost creată și salvată.")
    st.divider()
    for key, label in PATH_LABELS.items():
        edited[key] = st.text_input(label, key=f"config_{key}")
    edited["workers"] = int(st.number_input(
        "Câte cereri simultane către site", min_value=1, max_value=16, value=int(config["workers"]),
        key="config_workers", help="Mai multe = mai rapid, dar prea multe pot duce la blocare de către arhivă.",
    ))
    col1, col2 = st.columns(2)
    if col1.button("💾 Salvează", type="primary", key="config_save"):
        save_config(edited)
        st.success("Salvat.")
        st.rerun()
    if col2.button("↩️ Valori implicite", key="config_reset"):
        save_config(dict(DEFAULTS))
        for key in [*PATH_LABELS, "data_root", "workers"]:
            st.session_state.pop(f"config_{key}", None)
        st.rerun()
    st.divider()
    st.caption("Starea folderelor:")
    for key in PATH_LABELS:
        path = Path(edited[key])
        st.text(f"{'✅' if path.exists() else '➖ (va fi creat)'}  {path}")


def main() -> None:
    st.set_page_config(page_title="Arhivele Naționale", page_icon="📜", layout="wide")
    st.title("📜 Arhivele Naționale — căutare")
    config = load_config()
    search, fonds, idx, favorites, settings = st.tabs(
        ["🔎 Căutare", "🗂️ Fonduri", "👤 Indexuri", "⭐ Favorite", "⚙️ Configurare"]
    )
    with search:
        search_tab(config)
    with fonds:
        fonds_tab(config)
    with idx:
        idx_tab(config)
    with favorites:
        favorites_tab(config)
    with settings:
        config_tab(config)


if __name__ == "__main__":
    main()
