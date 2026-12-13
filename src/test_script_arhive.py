import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import archive_files
import archive_fond as archive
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

    def test_title_filters_ignore_accents_and_group_queries(self):
        root = archive.Result("807", "807", reference_code="VN-F-00021")
        child = archive.Result("fond", "1", title="Mărășești-deces")
        with patch.object(archive, "find_fond", return_value=root):
            with patch.object(archive, "fond_records", return_value=([root, child], [])):
                records, failures = archive.fond_search("807", ["marasesti", "DECES"], 1)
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


if __name__ == "__main__":
    unittest.main()
