import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from studybuddy import ingest, retrieval
from studybuddy.db import FTS, connect


class RetrievalTest(unittest.TestCase):
    def test_fts_rebuilds_material_indexed_without_fts(self):
        for scenario in ("missing", "legacy_empty", "missing_after_migration"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                courses = root / "courses"
                material = courses / "network" / "material"
                material.mkdir(parents=True)
                lesson = material / "lesson.txt"
                lesson.write_text("Routers forward network packets.", encoding="utf-8")
                database = root / "study.db"
                with closing(connect(database)) as conn:
                    if not conn.fts:
                        self.skipTest("SQLite FTS5 is unavailable")
                    conn.execute("DROP TABLE chunks_fts")
                    if scenario != "missing_after_migration":
                        conn.execute("DROP TABLE IF EXISTS fts_migrations")
                    conn.fts = False
                    ingest.index_course(conn, courses, "network")
                    self.assertTrue(retrieval.search(conn, "network", "routers"))
                    if scenario == "legacy_empty":
                        conn.execute(FTS)
                        conn.commit()

                with closing(connect(database)) as conn:
                    self.assertTrue(conn.fts)
                    self.assertEqual(ingest.index_course(conn, courses, "network")["skipped"], 1)
                    self.assertEqual(retrieval.search(conn, "network", "routers")[0]["text"],
                                     "Routers forward network packets.")
                    self.assertEqual(retrieval.search(conn, "other", "routers"), [])
                    lesson.write_text("Switches forward frames.", encoding="utf-8")
                    self.assertEqual(ingest.index_course(conn, courses, "network")["updated"], 1)
                    self.assertFalse(retrieval.search(conn, "network", "routers"))
                    self.assertTrue(retrieval.search(conn, "network", "switches"))

                with closing(connect(database)) as conn:
                    self.assertTrue(retrieval.search(conn, "network", "switches"))
                    lesson.unlink()
                    self.assertEqual(ingest.index_course(conn, courses, "network")["removed"], 1)
                    self.assertFalse(retrieval.search(conn, "network", "switches"))

    def test_fts_rebuilds_after_existing_index_becomes_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            courses = root / "courses"
            material = courses / "network" / "material"
            material.mkdir(parents=True)
            lesson = material / "lesson.txt"
            lesson.write_text("Routers forward network packets.", encoding="utf-8")
            database = root / "study.db"
            with closing(connect(database)) as conn:
                if not conn.fts:
                    self.skipTest("SQLite FTS5 is unavailable")
                ingest.index_course(conn, courses, "network")
                self.assertTrue(retrieval.search(conn, "network", "routers"))

            with patch("studybuddy.db.FTS", "CREATE VIRTUAL TABLE unavailable USING missing_module(text)"):
                with closing(connect(database)) as conn:
                    self.assertFalse(conn.fts)
                    lesson.write_text("Switches forward frames.", encoding="utf-8")
                    self.assertEqual(ingest.index_course(conn, courses, "network")["updated"], 1)
                    self.assertTrue(retrieval.search(conn, "network", "switches"))

            with closing(connect(database)) as conn:
                self.assertTrue(conn.fts)
                self.assertEqual(ingest.index_course(conn, courses, "network")["skipped"], 1)
                self.assertFalse(retrieval.search(conn, "network", "routers"))
                self.assertTrue(retrieval.search(conn, "network", "switches"))

    def test_fts_migration_does_not_rebuild_on_every_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "study.db"
            with closing(connect(database)) as conn:
                if not conn.fts:
                    self.skipTest("SQLite FTS5 is unavailable")
            statements = []
            sqlite_connect = sqlite3.connect

            def traced_connect(*args, **kwargs):
                conn = sqlite_connect(*args, **kwargs)
                conn.set_trace_callback(statements.append)
                return conn

            with patch("studybuddy.db.sqlite3.connect", side_effect=traced_connect):
                with closing(connect(database)) as conn:
                    self.assertTrue(conn.fts)
            self.assertFalse(any("VALUES('rebuild')" in statement for statement in statements))

    def test_split_preserves_whitespace_in_chunks(self):
        source = '    if ready:\n\tprint("two  spaces")\n\n\n    return result\n' * 3
        chunks = ingest.split(source, size=50, overlap=10)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 50 for chunk in chunks))
        self.assertEqual(chunks[0] + "".join(chunk[10:] for chunk in chunks[1:]), source)
        self.assertEqual(ingest.split(" \n\t"), [])

    def test_reindex_repairs_legacy_whitespace_and_then_skips_unchanged_files(self):
        source = 'def route():\n    message = "two  spaces"\n    if message:\n        return message'
        for use_fts in (False, True):
            with self.subTest(use_fts=use_fts), tempfile.TemporaryDirectory() as directory:
                courses = Path(directory)
                material = courses / "programming" / "material"
                material.mkdir(parents=True)
                lesson = material / "lesson.py"
                lesson.write_text(source, encoding="utf-8")
                with closing(connect(":memory:")) as conn:
                    if use_fts and not conn.fts:
                        continue
                    conn.fts = use_fts
                    with patch.object(ingest, "split", return_value=["def route():\n message = two spaces"]):
                        ingest.index_course(conn, courses, "programming")
                    conn.execute("UPDATE files SET sha=?", (ingest._sha(lesson),))
                    conn.commit()

                    stats = ingest.index_course(conn, courses, "programming")
                    self.assertEqual(stats["updated"], 1)
                    self.assertEqual(retrieval.search(conn, "programming", "route")[0]["text"], source)
                    self.assertEqual(ingest.index_course(conn, courses, "programming")["skipped"], 1)

    def test_single_letter_terms_and_stop_words(self):
        self.assertEqual(retrieval._terms("How do I use C++?"), ["use", "c"])
        self.assertEqual(retrieval._terms("How do I?"), [])

    def test_unicode_search_with_fts_and_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            courses = Path(directory)
            material = courses / "languages" / "material"
            material.mkdir(parents=True)
            (material / "lesson.txt").write_text("RÉSUMÉ, Straße and 東京. C++ pointers.", encoding="utf-8")
            (material / "unrelated.txt").write_text("An éCé identifier.", encoding="utf-8")

            with closing(connect(":memory:")) as conn:
                ingest.index_course(conn, courses, "languages")
                fts_available = conn.fts
                for use_fts in (False, True):
                    if use_fts and not fts_available:
                        continue
                    with self.subTest(use_fts=use_fts):
                        conn.fts = use_fts
                        for query in ("résumé", "STRAẞE", "東京", "C++"):
                            with self.subTest(query=query):
                                self.assertEqual(
                                    [hit["source"] for hit in retrieval.search(conn, "languages", query)],
                                    ["material/lesson.txt"])
                        self.assertEqual(retrieval.search(conn, "languages", "résumé pointers", k=1)[0]["source"],
                                         "material/lesson.txt")
                        self.assertEqual(retrieval.search(conn, "other", "résumé"), [])

    def check_single_letter_search(self, use_fts):
        with tempfile.TemporaryDirectory() as directory:
            courses = Path(directory)
            for course in ("programming", "other"):
                material = courses / course / "material"
                material.mkdir(parents=True)
                (material / "lesson.txt").write_text("C++ pointers store memory addresses.", encoding="utf-8")
            material = courses / "statistics" / "material"
            material.mkdir(parents=True)
            (material / "lesson.txt").write_text("R vectors hold statistical data.", encoding="utf-8")

            with closing(connect(":memory:")) as conn:
                if use_fts and not conn.fts:
                    self.skipTest("SQLite FTS5 is unavailable")
                conn.fts = use_fts
                for course in ("programming", "other", "statistics"):
                    ingest.index_course(conn, courses, course)
                hits = retrieval.search(conn, "programming", "C++")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["source"], "material/lesson.txt")
                self.assertIn("C++ pointers", hits[0]["text"])
                self.assertIn("R vectors", retrieval.search(conn, "statistics", "R")[0]["text"])
                self.assertEqual(retrieval.search(conn, "missing", "C++"), [])
                self.assertEqual(retrieval.search(conn, "programming", "How do I?"), [])

    def test_single_letter_search_with_fts(self):
        self.check_single_letter_search(use_fts=True)

    def test_single_letter_search_with_fallback(self):
        self.check_single_letter_search(use_fts=False)

    def test_single_letter_search_ignores_embedded_letters(self):
        with tempfile.TemporaryDirectory() as directory:
            courses = Path(directory)
            material = courses / "programming" / "material"
            material.mkdir(parents=True)
            for number in range(6):
                (material / f"a-network-{number}.txt").write_text(
                    "Routers forward packets across networks.", encoding="utf-8")
            (material / "z-cpp.txt").write_text("C++ pointers store memory addresses.", encoding="utf-8")
            (material / "z-c.txt").write_text("The language is C.", encoding="utf-8")
            (material / "z-r.txt").write_text("R vectors hold statistical data.", encoding="utf-8")

            with closing(connect(":memory:")) as conn:
                ingest.index_course(conn, courses, "programming")
                fts_available = conn.fts
                for use_fts in (False, True):
                    if use_fts and not fts_available:
                        continue
                    with self.subTest(use_fts=use_fts):
                        conn.fts = use_fts
                        self.assertEqual({hit["source"] for hit in retrieval.search(conn, "programming", "C++")},
                                         {"material/z-cpp.txt", "material/z-c.txt"})
                        self.assertEqual([hit["source"] for hit in retrieval.search(conn, "programming", "R")],
                                         ["material/z-r.txt"])
                        self.assertEqual(retrieval.search(conn, "programming", "C++ pointers", k=1)[0]["source"],
                                         "material/z-cpp.txt")


if __name__ == "__main__":
    unittest.main()
