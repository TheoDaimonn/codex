import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sofia.schedules import ANNUAL, next_due
from sofia.store import Store


class TimersAndRouting(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.db"
        self.store = Store(self.path)
        self.cid = self.store.current()["id"]

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_delivery_survives_restart_and_pause(self):
        args = {
            "operation": "create",
            "request_id": "button",
            "kind": "interval",
            "spec": "60",
            "title": "Цикл",
            "prompt": "Сводка",
            "max_runs": 3,
        }
        job = self.store.schedules.action(args, "Вы", self.cid, now=100)
        self.assertEqual(
            self.store.schedules.action(args, "Вы", self.cid, now=103)["id"], job["id"]
        )
        self.store.db.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.schedules.release_due(now=1000), 1)
        self.assertEqual(self.store.schedules.release_due(now=1001), 0)
        self.assertEqual(self.store.schedules.release_due(now=2000), 0)
        self.assertEqual(self.store.schedules.get(job["id"])["due"], 1060)
        self.store.schedules.action(
            {"operation": "pause", "id": job["id"], "version": 1}, "Соня"
        )
        self.assertEqual(
            self.store.schedules.action({"operation": "runs", "id": job["id"]}, "Вы")[
                0
            ]["status"],
            "cancelled",
        )
        self.assertIsNone(self.store.pending())
        self.store.clean(self.cid)
        self.assertEqual(self.store.schedules.get(job["id"])["state"], "finished")
        self.assertEqual(self.store.schedules.get(ANNUAL)["state"], "active")

    def test_dst_transition_and_one_time(self):
        zone = "Europe/Berlin"
        local = ZoneInfo(zone)
        start = datetime(2026, 3, 28, 12, tzinfo=local)
        future = datetime.fromtimestamp(
            next_due("cron", "0 9 * * *", zone, start.timestamp()), local
        )
        self.assertEqual(
            (future.day, future.hour, future.utcoffset().total_seconds()), (29, 9, 7200)
        )
        job = self.store.schedules.action(
            {
                "operation": "create",
                "title": "Сон",
                "prompt": "Проснись",
                "kind": "once",
                "spec": "360",
            },
            "Соня",
            self.cid,
            now=250,
        )
        self.store.schedules.release_due(now=361)
        self.assertEqual(self.store.schedules.get(job["id"])["state"], "finished")
        self.assertEqual(self.store.schedules.release_due(now=500), 0)

    def test_fallback_shared_pool_and_votes(self):
        routes = self.store.routing
        for model, pool in [("A", "shared"), ("B", "other"), ("C", "shared")]:
            routes.register("p", model, pool)
        for i in range(12):
            routes.vote("a" + str(i), "p", "A", 1001 + i)
        for i in range(13):
            routes.vote("b" + str(i), "p", "B", 1001 + i)
            routes.vote("b" + str(i), "p", "B", 1001 + i)

        def observe(pool, used):
            routes.observe(
                pool, {"primary": {"usedPercent": used, "resetsAt": 2000}}, now=1100
            )

        observe("shared", 20)
        observe("other", 10)
        ranking = lambda: routes.ranked("p", "A", now=1102)
        self.assertEqual([x["uses"] for x in ranking()], [13, 12, 0])
        routes.reserve("other", 15)
        observe("other", 85)
        self.assertEqual(ranking()[0]["model"], "A")
        observe("shared", 100)
        self.assertTrue(all(x["reason"] for x in ranking()))
        observe("other", 83)
        self.assertEqual(ranking()[0]["model"], "B")
