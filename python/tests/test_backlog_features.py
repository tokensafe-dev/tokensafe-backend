"""Unit tests for Python backend backlog features (TS-INT-10, 13, 14, 15, 16, 20, 21)."""

import os
import sqlite3
import tempfile
import unittest

from tokensafe_python.core.db_constraints import normalize_constraint_error, summarize_table_diffs
from tokensafe_python.core.db_ephemeral import classify_fault_origin, clone_sqlite_file, with_savepoint
from tokensafe_python.core.db_sandbox import DBSandbox
from tokensafe_python.core.verify_expect import evaluate_expect


class TestPythonBacklogFeatures(unittest.TestCase):
    def test_evaluate_expect(self):
        st, mm = evaluate_expect(
            {"statusCode": 200, "fields": {"ok": True}, "predicates": [{"path": "total", "op": "gt", "value": 0}]},
            status_code=200,
            body={"ok": True, "total": 10},
        )
        self.assertEqual(st, "passed")
        self.assertEqual(mm, [])

        st2, mm2 = evaluate_expect(
            {"statusCode": 200, "predicates": [{"path": "total", "op": "gt", "value": 0}]},
            status_code=200,
            body={"total": -1},
        )
        self.assertEqual(st2, "failed")
        self.assertEqual(len(mm2), 1)

    def test_constraint_normalizer_and_table_diffs(self):
        cv = normalize_constraint_error('pq: duplicate key value violates unique constraint "users_email_key" (23505)')
        self.assertEqual(cv["kind"], "unique")
        self.assertEqual(cv["constraint"], "users_email_key")
        self.assertEqual(cv["sqlState"], "23505")

        cv2 = normalize_constraint_error("NOT NULL constraint failed: orders.title")
        self.assertEqual(cv2, {"kind": "not_null", "table": "orders", "column": "title"})

        diffs = summarize_table_diffs([
            "INSERT INTO orders (title, qty) VALUES ('secret', 3)",
            "UPDATE orders SET qty = 4 WHERE id = 1",
            "DELETE FROM logs WHERE id = 9",
        ])
        self.assertEqual(len(diffs), 2)
        self.assertEqual(diffs[0]["inserted"], 1)
        self.assertEqual(diffs[0]["updated"], 1)
        self.assertNotIn("secret", str(diffs))

    def test_sqlite_clone_savepoint_and_fk_check(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            conn = sqlite3.connect(tmp.name)
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
            conn.execute("INSERT INTO items (name) VALUES ('base')")
            conn.commit()
            conn.close()

            with clone_sqlite_file(tmp.name) as cloned:
                c2 = sqlite3.connect(cloned)
                sb = DBSandbox()
                self.assertFalse(sb.check_sqlite_foreign_keys(c2))
                c2.execute("PRAGMA foreign_keys = ON")
                self.assertTrue(sb.check_sqlite_foreign_keys(c2))
                # Real COMMIT inside cloned DB does not touch source
                c2.execute("INSERT INTO items (name) VALUES ('eph')")
                c2.commit()
                # Savepoint rollback protects outer transaction
                def boom():
                    c2.execute("INSERT INTO items (name) VALUES ('bad')")
                    raise RuntimeError("inner fail")
                with self.assertRaises(RuntimeError):
                    with_savepoint(c2, "nested", boom)
                cnt = c2.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                self.assertEqual(cnt, 2)
                c2.close()

            # Source untouched
            c_src = sqlite3.connect(tmp.name)
            self.assertEqual(c_src.execute("SELECT COUNT(*) FROM items").fetchone()[0], 1)
            c_src.close()
        finally:
            os.remove(tmp.name)

    def test_fault_origin_classification(self):
        self.assertEqual(classify_fault_origin(RuntimeError("x"), "tokensafe_python/core/db_sandbox.py"), "sandbox")
        self.assertEqual(classify_fault_origin(RuntimeError("x"), "tokensafe_python.core.runtime"), "oumv_adapter")
        self.assertEqual(classify_fault_origin(RuntimeError("x"), "app/views.py"), "application")


if __name__ == "__main__":
    unittest.main()
