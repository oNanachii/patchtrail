"""Rolling IP quotas are part of committing one real public run."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest

from patchtrail.demo_quota import PublicDemoIPQuota
from patchtrail.storage import Store, StoreConflict


class PublicDemoQuotaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database = Path(tmp.name) / "runs.sqlite3"
        self.store = Store(self.database)
        self.now = 172800.0
        self.quota = PublicDemoIPQuota(2, clock=lambda: self.now)
        self.peer = "192.0.2.5"

    def create(self, key, *, peer=None, store=None, owner=None):
        return (store or self.store).create_run("task", "curated", key, {"max_calls": 8},
                                                visitor_hash=owner, ip_quota=self.quota,
                                                demo_peer=self.peer if peer is None else peer)

    def starts(self):
        with sqlite3.connect(self.database) as conn:
            return conn.execute("SELECT ip_hash, started_at FROM curated_ip_starts ORDER BY started_at").fetchall()

    def test_rolling_window_canonical_addresses_restart_and_pruning(self):
        self.assertEqual(self.create("one")["mode"], "curated")
        self.now += 1
        self.assertEqual(self.create("two", peer="::ffff:c000:205")["mode"], "curated")
        self.assertEqual(self.create("three")["limits"]["fallback_reason"], "daily_ip_limit")
        self.assertEqual(self.create("separate", peer="2001:db8::9")["mode"], "curated")
        rows = self.starts()
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({h for h, _ in rows}), 2)
        self.assertTrue(all(isinstance(h, bytes) and len(h) == 32 for h, _ in rows))
        self.now += 86398
        reopened = Store(self.database)
        self.assertEqual(self.create("before-expiry", store=reopened)["mode"], "curated_fallback")
        self.now += 1
        at_boundary = self.create("at-expiry", store=reopened)
        self.assertEqual(at_boundary["mode"], "curated")
        self.assertEqual(self.create("still-full")["mode"], "curated_fallback")
        self.assertEqual(self.create("three")["id"], self.store.find_request("three")["id"])
        self.now += 86401
        self.create("next-window", peer="2001:0db8:0:0:0:0:0:9")
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.starts()[0][0], next(h for h, _ in rows if h != rows[0][0]))

    def test_rejected_runs_do_not_take_a_slot_and_invalid_sources_use_script(self):
        for value in (True, 0, -1, 1.5):
            with self.assertRaises(ValueError):
                PublicDemoIPQuota(value)
        for key, invalid in enumerate(("", "host.invalid", "192.0.2.9, 198.51.100.1", "::", "::1%abc")):
            row = self.create("invalid" + str(key), peer=invalid)
            self.assertEqual((row["mode"], row["limits"]["fallback_reason"]),
                             ("curated_fallback", "daily_limiter_unavailable"))
        self.assertEqual(self.starts(), [])
        with self.assertRaises(sqlite3.IntegrityError):
            self.create("retry-after-rollback", owner="invalid-hash")
        self.assertEqual(self.starts(), [])
        self.assertIsNone(self.store.find_request("retry-after-rollback"))
        new = self.create("retry-after-rollback", owner="a" * 64)
        with self.assertRaises(StoreConflict):
            self.create("retry-after-rollback", owner="b" * 64)
        repeat = self.create("retry-after-rollback", owner="a" * 64)
        self.assertEqual(new["id"], repeat["id"])
        self.assertEqual(len(self.starts()), 1)

    def test_separate_connections_contend_for_same_quota_and_idempotency_key(self):
        stores = [Store(self.database) for _ in range(12)]
        with ThreadPoolExecutor(max_workers=len(stores)) as executor:
            repeats = list(executor.map(lambda store: self.create("common", store=store), stores))
            remaining = list(executor.map(lambda i: self.create(f"distinct-{i}", store=stores[i]), range(len(stores))))
        self.assertEqual(len({r["id"] for r in repeats}), 1)
        self.assertEqual(sum(r["created"] for r in repeats), 1)
        self.assertEqual(sum(r["mode"] == "curated" for r in remaining), 1)
        blocked = next(r for r in remaining if r["mode"] == "curated_fallback")
        with ThreadPoolExecutor(max_workers=len(stores)) as executor:
            fallback = list(executor.map(lambda store: self.create("common-fallback", store=store), stores))
        self.assertEqual(len({r["id"] for r in fallback}), 1)
        self.assertEqual(sum(r["created"] for r in fallback), 1)
        self.assertEqual(fallback[0]["limits"], blocked["limits"])
        self.assertEqual(len(self.starts()), 2)
