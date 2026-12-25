import csv
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import archive_files
import archive_fond as archive
import list_fonds
import script_arhive as cli
import search_idx


def node(cid: int, title: str = "Name") -> str:
    return (
        f"<div id='node_{cid}' data-idx='{cid}' class='treeNode leaf'>"
        f"<div class='tblCol_title'><a href='/cota/?cid={cid}'><img /></a>"
        f"<a href='/cota/?cid={cid}'>{title}</a><br>"
        f"<b>Cota UD:</b> VN-F-00021-{cid}</div>"
        "<div class='tblCol_nivel'>niv.Dosar</div>"
        "<div class='tblCol_date_extreme'>1896</div></div>"
    )


class FondSearchTests(unittest.TestCase):
    def test_cut_off_response_is_retried_then_reported_as_oserror(self):
        import archive_common
        import http.client
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"x")
        with patch.object(archive_common.urllib.request, "urlopen", return_value=response) as opened, \
                patch.object(archive_common.time, "sleep"):
            with self.assertRaises(OSError):
                archive_common.get("https://example.invalid")
        self.assertEqual(opened.call_count, 3)
    def test_tree_title_skips_icon_link(self):
        result = archive.parse_node(node(1, "Mărășești-deces"), "1", "fond")
        self.assertEqual(result.title, "Mărășești-deces")
        self.assertEqual(result.reference_code, "VN-F-00021-1")
        self.assertEqual(result.dates, "1896")

    def test_children_pagination(self):
        responses = [
            {"data": {"nodeChildren": "".join(node(i) for i in range(100)),
                      "params": {"count": 101}}},
            {"data": {"nodeChildren": node(100), "params": {"count": 101}}},
        ]
        with patch.object(archive, "get", side_effect=map(json.dumps, responses)) as get:
            children = archive.node_children("root", "fond")
        self.assertEqual(len(children), 101)
        params = [parse_qs(urlparse(call.args[0]).query) for call in get.call_args_list]
        self.assertEqual(params[0]["searchParams[pgs]"], ["100"])
        self.assertEqual(params[1]["searchParams[pg]"], ["2"])
        self.assertEqual(params[1]["searchParams[count]"], ["101"])

    def test_field_search_pages_fetched_in_parallel_keep_their_order(self):
        def row(i):
            return (f"<div data-idx='{i}' class='tblRow'><div class='tblCol_title'><a>T</a><br>"
                    f"<b>Cota UD:</b> VN-F-00021-{i}</div></div>")

        def get(url, ajax=False):
            page = int(parse_qs(urlparse(url).query)["searchParams[pg]"][0])
            ids = range((page - 1) * 100, min(page * 100, 250))
            html = f"<div data-count='250'></div>" + "".join(row(i) for i in ids)
            return json.dumps({"data": {"htmlResult": html}})

        with patch.object(archive, "get", side_effect=get) as fetched:
            records = archive.records_with_files("VN-F-00021", workers=3)
        self.assertEqual([r.cid for r in records], [str(i) for i in range(250)])
        self.assertEqual(fetched.call_count, 3)

    def test_children_pages_fetched_in_parallel_keep_their_order(self):
        def get(url, ajax=False):
            page = int(parse_qs(urlparse(url).query)["searchParams[pg]"][0])
            ids = range((page - 1) * 100, min(page * 100, 250))
            return json.dumps({"data": {"nodeChildren": "".join(node(i) for i in ids),
                                        "params": {"count": 250}}})
        with patch.object(archive, "get", side_effect=get):
            children = archive.node_children("root", "fond", workers=3)
        self.assertEqual([r.cid for r, _ in children], [str(i) for i in range(250)])

    def test_invalid_or_truncated_response_is_not_success(self):
        for response in (
            {"success": False},
            {"data": {"params": {"count": 2}, "nodeChildren": None}},
        ):
            with self.subTest(response=response):
                with patch.object(archive, "get", return_value=json.dumps(response)):
                    with self.assertRaises(ValueError):
                        archive.node_children("root", "fond")

    def test_walk_avoids_cycles_and_reports_failures(self):
        root = archive.Result("fond", "root")
        child = archive.Result("fond", "child")
        def children(pid, query):
            if pid == "root":
                return [(root, True), (child, True), (child, True)]
            raise OSError("offline")
        with patch.object(archive, "node_children", side_effect=children):
            records, failures = archive.fond_records(root, "fond", 1)
        self.assertEqual([r.cid for r in records], ["root", "child"])
        self.assertEqual(len(failures), 1)
        self.assertIn("offline", failures[0])

    def test_title_filter_also_matches_the_commune_above_the_record(self):
        fond = archive.Result("x", "F", reference_code="NT-F-00031")
        tree = {
            "F": [(archive.Result("", "S2", reference_code="NT-F-00031-2 SECTIUNEA EXEMPLARUL I"), True)],
            "S2": [(archive.Result("", "C4", title="BĂCEŞTI", reference_code="NT-F-00031-2-4"), True),
                   (archive.Result("", "C3", title="BAHNA", reference_code="NT-F-00031-2-3"), True)],
        }
        records = [archive.Result("x", "1", title="Registru pentru născuţi", reference_code="NT-F-00031-2-4-1900-1"),
                   archive.Result("x", "2", title="Registru", reference_code="NT-F-00031-2-3-1901-1")]
        with patch.object(archive, "node_children", side_effect=lambda pid, q, w=1: tree[pid]) as opened, \
                patch.object(archive, "records_with_files", return_value=records), \
                patch.object(archive, "find_fond", return_value=fond), redirect_stdout(io.StringIO()):
            found, _ = archive.fond_search("NT-F-00031", ["Bacesti"], 2)
        self.assertEqual([r.cid for r in found], ["1"])
        self.assertEqual(found[0].unit, "SECTIUNEA EXEMPLARUL I / BĂCEŞTI")
        self.assertEqual(sorted(call.args[0] for call in opened.call_args_list), ["F", "S2"])

    def test_title_filters_ignore_accents_and_group_queries(self):
        root = archive.Result("807", "807", reference_code="VN-F-00021")
        child = archive.Result("fond", "1", title="Mărășești-deces")
        with patch.object(archive, "find_fond", return_value=root):
            with patch.object(archive, "records_with_files", return_value=[root, child]), \
                    patch.object(archive, "fond_records") as walked, redirect_stdout(io.StringIO()):
                records, failures = archive.fond_search("807", ["marasesti", "DECES"], 1)
        walked.assert_not_called()
        self.assertEqual([r.query for r in records], ["marasesti", "DECES"])
        self.assertEqual([r.cid for r in records], ["1", "1"])
        self.assertEqual(root.query, "VN-F-00021")
        self.assertFalse(failures)


class ArchiveCliTests(unittest.TestCase):
    def test_idx_record_lookup_uses_relocated_helpers(self):
        result = cli.Result("sample", "1")
        html = (
            "<div id='mediaFiles'>"
            "<div class='file_item'><a href='https://example.org/02.pdf' "
            "data-title='sample_02.pdf'></a></div>"
            "<div class='file_item'><a href='https://example.org/index.pdf' "
            "data-title='sample_IDX.pdf'></a></div>"
            "<div class='file_item'><a href='https://example.org/01.pdf' "
            "data-title='sample_01.pdf'></a></div></div>"
        )
        records = {}
        with (
            patch.object(cli, "search", return_value=[result]) as search,
            patch.object(archive_files, "get", return_value=html) as get,
        ):
            parts = search_idx.find_record_parts("sample_IDX.pdf", records, cli)
            cached_parts = search_idx.find_record_parts("sample_IDX.pdf", records, cli)
        search.assert_called_once_with("sample", max_pages=1, quiet=True)
        get.assert_called_once()
        self.assertEqual(parts, [
            ("https://example.org/01.pdf", "sample_01.pdf"),
            ("https://example.org/02.pdf", "sample_02.pdf"),
        ])
        self.assertEqual(cached_parts, parts)
        self.assertEqual(records["sample_IDX.pdf"]["cid"], "1")

    def test_text_and_fond_flows_preserve_csv_cache_and_existing_idx(self):
        for mode in ("text", "fond"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                cache = root / "cache.json"
                output = root / "results"
                idx_dir = root / "IDX"
                idx_dir.mkdir()
                idx = idx_dir / "sample_IDX.pdf"
                idx.write_bytes(b"existing index")
                records = [
                    cli.Result(query, "1", title="Register", reference_code="VN-F-00021-1")
                    for query in ("first", "second")
                ]
                args = [
                    "script_arhive.py", "first", "second", "-o", str(output),
                    "--idx", "--idx-dir", str(idx_dir),
                ]
                if mode == "fond":
                    args.extend(["--fond-bulk", "VN-F-00021"])
                html = (
                    "<div id='mediaFiles'>"
                    "<div class='file_item'><a href='https://example.org/register.pdf' "
                    "data-title='register.pdf'></a></div>"
                    "<div class='file_item'><a href='https://example.org/index.pdf' "
                    "data-title='sample_IDX.pdf'></a></div></div>"
                )
                with (
                    patch.object(sys, "argv", args),
                    patch.object(cli, "CACHE_FILE", str(cache)),
                    patch.object(cli, "search", side_effect=lambda query: [
                        record for record in records if record.query == query
                    ]),
                    patch.object(cli, "fond_search", return_value=(records, [])),
                    patch.object(archive_files, "get", return_value=html) as get,
                    redirect_stdout(io.StringIO()),
                ):
                    cli.main()
                    first_csv = output.with_suffix(".csv").read_bytes()
                    cli.main()
                get.assert_called_once()
                self.assertEqual(output.with_suffix(".csv").read_bytes(), first_csv)
                with output.with_suffix(".csv").open(encoding="utf-8-sig", newline="") as f:
                    rows = list(csv.DictReader(f))
                self.assertEqual([row["query"] for row in rows], ["first", "second"])
                self.assertEqual([row["files"] for row in rows], [
                    "https://example.org/register.pdf", "https://example.org/register.pdf"
                ])
                self.assertTrue(all(row["has_idx"] == "yes" for row in rows))
                self.assertTrue(all(row["file_count"] == "2" for row in rows))
                self.assertEqual(len(json.loads(cache.read_text())["1"]["files"]), 2)
                self.assertEqual(idx.read_bytes(), b"existing index")


    def test_list_only_csv_leaves_file_columns_of_unopened_records_empty(self):
        checked = archive_files.Result("q", "1", title="Checked", files=[("u1", "A_IDX.pdf"), ("u2", "A.pdf")])
        unopened = archive_files.Result("q", "2", title="Unopened")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "list.csv"
            archive_files.write_csv([checked, unopened], path, frozenset({"2"}))
            with path.open(encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
        self.assertEqual((rows[0]["files"], rows[0]["file_count"], rows[0]["has_idx"]), ("u2", "2", "yes"))
        self.assertEqual((rows[1]["files"], rows[1]["file_count"], rows[1]["has_idx"]), ("", "", ""))
        self.assertEqual(rows[1]["record_url"], unopened.url)


class ListFondsTests(unittest.TestCase):
    def test_fonds_sorted_by_code_number_and_saved(self):
        county = archive.Result("8070533", "8070533", reference_code="VRANCEA")
        children = [
            (archive.Result("VRANCEA", "3", title="Hundred", reference_code="VN-F-00100"), False),
            (archive.Result("VRANCEA", "2", title="No code"), False),
            (archive.Result("VRANCEA", "1", title="Registers", reference_code="VN-F-00021"), True),
        ]
        with patch.object(list_fonds, "find_fond", return_value=county), \
                patch.object(list_fonds, "node_children", return_value=children), \
                redirect_stdout(io.StringIO()):
            _, fonds = list_fonds.list_fonds("8070533")
        self.assertEqual([f.cid for f in fonds], ["1", "3", "2"])

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fonds.csv"
            list_fonds.write_csv("VRANCEA", fonds, path, county_cid="8070533")
            with path.open(encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            county_name, reread = list_fonds.read_fonds_csv(path)
        self.assertEqual(county_name, "VRANCEA")
        self.assertEqual([(f.cid, f.reference_code, f.title) for f in reread],
                         [(f.cid, f.reference_code, f.title) for f in fonds])
        self.assertEqual([r["reference_code"] for r in rows], ["VN-F-00021", "VN-F-00100", ""])
        self.assertEqual(rows[0]["county_cid"], "8070533")
        self.assertEqual(rows[0]["url"], "https://descopera.arhivelenationale.ro/cota/?cid=1")

    def test_scan_counts_from_cache_are_not_counted_again(self):
        fonds = [archive.Result("VRANCEA", "1", reference_code="VN-F-00021"),
                 archive.Result("VRANCEA", "2", reference_code="VN-F-00022")]
        counts = {"1": 7}
        with patch.object(list_fonds, "count_scanned_records", return_value=3) as counted, \
                redirect_stdout(io.StringIO()):
            scans, problems = list_fonds.count_scans(fonds, 2, counts)
        self.assertEqual(scans, {"1": 7, "2": 3})
        self.assertIs(scans, counts)
        self.assertEqual(problems, [])
        counted.assert_called_once_with("VN-F-00022")
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "sub" / "fonds_scans_cache.json"
            self.assertEqual(list_fonds.load_scans_cache(cache), {})
            list_fonds.save_scans_cache(cache, scans)
            self.assertEqual(list_fonds.load_scans_cache(cache), {"1": 7, "2": 3})

    def test_scan_count_skips_inventories_indexes_and_other_fonds(self):
        def row(cid, code, level):
            return (f"<div data-idx='{cid}' class='tblRow'><div class='tblCol_title'><a>T</a><br>"
                    f"<b>Cota UD:</b> {code}</div><div class='tblCol_nivel'>{level}</div></div>")
        html = (row(1, "VN-F-00021", "niv.Fond") + row(2, "VN-F-00021-3-1907-10", "niv.Dosar")
                + row(3, "VN-F-000210-1", "niv.Dosar") + row(4, "VN-F-00021-3", "niv.Subfond"))
        files = {
            "1": [("u1", "VN-ID-00182.pdf"), ("u2", "VN-FD-00021_IDX.pdf")],
            "4": [("u3", "VN-FD-00021-3-1907-010_01.PDF")],
        }

        def load(record):
            record.files = files[record.cid]
            return record

        response = json.dumps({"data": {"htmlResult": html}})
        with patch.object(archive, "get", return_value=response), \
                patch.object(list_fonds, "load_files", side_effect=load) as loaded:
            self.assertEqual(list_fonds.count_scanned_records("VN-F-00021"), 2)
        self.assertEqual(sorted(call.args[0].cid for call in loaded.call_args_list), ["1", "4"])


@unittest.skipUnless(importlib.util.find_spec("streamlit"), "streamlit is not installed")
class AppRunnerTests(unittest.TestCase):
    def setUp(self):
        import app
        self.app = app
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        patcher = patch.object(app, "SRC", Path(self.folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def script(self, body):
        (Path(self.folder.name) / "fake.py").write_text(body, encoding="utf-8")

    def test_progress_lines_replace_each_other_and_csv_path_is_found(self):
        self.script(
            "import sys\n"
            "print('\\r📂 Checked 1/2', end='')\n"
            "print('\\r📂 Checked 2/2')\n"
            "print('Mărășești')\n"
            "print('   -> /out/csv/Rezultate.csv')\n"
            "sys.exit(1)\n"
        )
        box = unittest.mock.MagicMock()
        code, lines = self.app.run_script("fake.py", [], box)
        self.assertEqual(code, 1)
        self.assertEqual(lines, ["📂 Checked 2/2", "Mărășești", "   -> /out/csv/Rezultate.csv"])
        self.assertEqual(self.app.saved_path(lines), Path("/out/csv/Rezultate.csv"))

    @unittest.skipIf(os.name == "nt", "Ctrl+C is simulated differently on Windows")
    def test_interrupting_the_ui_stops_the_script_like_ctrl_c(self):
        marker = Path(self.folder.name) / "saved"
        self.script(
            "import time\n"
            "try:\n"
            "    print('started', flush=True)\n"
            "    time.sleep(30)\n"
            "finally:\n"
            f"    open({str(marker)!r}, 'w').close()\n"
        )
        box = unittest.mock.MagicMock()
        box.code.side_effect = [None, None, RuntimeError("stop pressed")]
        with self.assertRaises(RuntimeError):
            self.app.run_script("fake.py", [], box)
        self.assertTrue(marker.exists())

    def test_data_layout_creates_folders_and_saves_paths(self):
        root = Path(self.folder.name) / "Data"
        config_file = Path(self.folder.name) / "app_config.json"
        config = self.app.apply_data_layout({**self.app.DEFAULTS, "workers": 3}, root)
        self.app.save_config(config, config_file)
        loaded = self.app.load_config(config_file)
        self.assertEqual(loaded["data_root"], str(root))
        self.assertEqual(loaded["csv_dir"], str(root / "CSV"))
        self.assertEqual(loaded["records_cache"], str(root / "records_cache.json"))
        self.assertEqual(loaded["workers"], 3)
        for name in ["CSV", "IDX", "Pages", "PDF_Cache", "Favorite"]:
            self.assertTrue((root / name).is_dir())
        self.assertFalse((root / "records_cache.json").exists())

    def test_saved_fonds_csv_is_found_by_county_cid(self):
        folder = Path(self.folder.name)
        (folder / "notes.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        for name, cid in [("Fonds_VRANCEA.csv", "8070533"), ("Fonds_GALATI.csv", "8070000")]:
            (folder / name).write_text(f"county,county_cid,cid\nX,{cid},1\n", encoding="utf-8-sig")
        self.assertEqual(self.app.saved_fonds_csv(folder, "8070533"), folder / "Fonds_VRANCEA.csv")
        self.assertIsNone(self.app.saved_fonds_csv(folder, "1"))

    def test_counties_come_from_cache_and_refresh_from_site(self):
        cache = Path(self.folder.name) / "Data" / "counties.json"
        with patch.object(self.app, "list_counties", return_value=[("VRANCEA", "8070533")]) as site:
            self.assertEqual(self.app.load_counties(cache), [{"name": "VRANCEA", "cid": "8070533"}])
            self.assertEqual(self.app.load_counties(cache), [{"name": "VRANCEA", "cid": "8070533"}])
            self.assertEqual(site.call_count, 1)
            self.app.load_counties(cache, refresh=True)
            self.assertEqual(site.call_count, 2)

    def test_favorite_is_copied_under_its_name_without_overwriting(self):
        source = Path(self.folder.name) / "Pages" / "Stoleru" / "scan 0199.pdf"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"%PDF page")
        favorites = Path(self.folder.name) / "Favorite"
        self.assertEqual(self.app.page_pdfs(source.parents[1]), [source])
        target = self.app.add_favorite(source, " Bunica: Varvara.pdf ", favorites)
        self.assertEqual(target, favorites / "Bunica_ Varvara.pdf")
        self.assertEqual(target.read_bytes(), b"%PDF page")
        self.assertTrue(source.exists())
        with self.assertRaises(FileExistsError):
            self.app.add_favorite(source, "Bunica_ Varvara", favorites)
        with self.assertRaises(ValueError):
            self.app.add_favorite(source, " .pdf ", favorites)


if __name__ == "__main__":
    unittest.main()
