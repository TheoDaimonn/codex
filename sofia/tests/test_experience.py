import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from sofia.catalog import Catalog
from sofia.knowledge import Knowledge


class PersonalExperience(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.graph = Knowledge(Path(folder.name) / "graph")
        self.addCleanup(self.graph.close)

    def test_map_contains_edges_across_the_former_page_boundary(self):
        copies = [
            self.graph.action(
                {
                    "operation": "create",
                    "kind": "claim",
                    "title": f"Orion {i:02}",
                    "domain": "test",
                    "reason": "Fixture",
                },
                "owner",
            )
            for i in range(45)
        ]
        first, last = copies[0], copies[-1]
        self.graph.action(
            {
                "operation": "link",
                "id": first["id"],
                "version": first["version"],
                "target": last["id"],
                "relation": "related",
                "reason": "Fixture",
            },
            "owner",
        )
        result = self.graph.action({"operation": "graph", "query": "Orion"}, "owner")
        self.assertTrue({row["id"] for row in copies} <= set(result["matches"]))
        self.assertGreater(len(result["nodes"]), 40)
        self.assertIn(
            {"source": first["id"], "target": last["id"], "relation": "related"},
            result["edges"],
        )

    def test_quartile_preserves_pins_and_requires_current_revision(self):
        records = []
        for i in range(9):
            records.append(
                self.graph.action(
                    {
                        "operation": "create",
                        "kind": "claim",
                        "title": f"Факт {i}",
                        "domain": "проект",
                        "reason": "Тест",
                        "pinned": i == 8,
                    },
                    "Соня",
                )
            )
        for item in records[:6]:
            self.graph.review.signal(
                item["id"], item["version"], "первый чат", strong=True
            )
            self.graph.review.signal(
                item["id"], item["version"], "первый чат", strong=False
            )
        self.assertEqual(
            self.graph.rows("MATCH (s:GraphUse) RETURN count(s),sum(s.weight)"),
            [[6, 6.0]],
        )
        batch = self.graph.review.freeze(time.time())
        snapshot = self.graph.review.snapshot(batch)
        first, second = [entry["id"] for entry in snapshot["items"]]
        self.assertEqual({first, second}, {r["id"] for r in records[6:8]})
        self.graph.action(
            {
                "operation": "update",
                "id": first,
                "version": self.graph.record(first)["version"],
                "reason": "Уточнение",
                "pinned": True,
            },
            "Владелец",
        )
        with self.assertRaises(ValueError):
            self.graph.review.decide(batch, first, "delete", "Устарело", "Соня")
        self.graph.review.decide(batch, first, "keep", "Владелец закрепил", "Соня")
        self.graph.review.decide(batch, second, "delete", "Устарело", "Соня")
        self.assertEqual(self.graph.review.freeze(time.time()), batch)
        with self.assertRaises(KeyError):
            self.graph.record(second)
        self.assertTrue(self.graph.record(first)["pinned"])
        self.assertTrue(self.graph.record(records[-1]["id"])["pinned"])

    def test_origin_records_basis_and_failed_create_rolls_back(self):
        def create(name, kind, **data):
            return self.graph.action(
                {
                    "operation": "create",
                    "kind": kind,
                    "title": name,
                    "domain": "test",
                    "reason": "Проверила исходный CSV",
                    **data,
                },
                "Соня",
            )

        source = create("CSV", "source")
        skill = create("Проверка", "skill", basis=[source["id"]])
        data = self.graph.action({"operation": "get", "id": skill["id"]}, "Владелец")
        self.assertEqual(data["origin"]["change"]["basis"][0]["title"], "CSV")
        self.assertIn(
            (source["id"], "source"),
            [(e["id"], e["relation"]) for e in data["neighbors"]],
        )
        self.assertEqual(data["origin"]["actor"], "Соня")
        with self.assertRaises(KeyError):
            create("Не записывать", "skill", basis=["missing"])
        self.assertFalse(
            any(n["title"] == "Не записывать" for n in self.graph.search(domain="test"))
        )

    def test_catalog_refresh_preserves_manual_edits(self):
        catalog = Catalog(SimpleNamespace(graph=self.graph))
        args = ("mcp", "mcp/notes/search", "notes-search", "notes")
        self.assertEqual(catalog.upsert(*args, "schema 1"), "created")
        self.assertEqual(catalog.upsert(*args, "schema 1"), "unchanged")
        self.assertEqual(catalog.upsert(*args, "schema 2"), "updated")
        (entry,) = self.graph.search(domain="notes", kind="mcp")
        self.graph.action(
            {
                "operation": "update",
                "id": entry["id"],
                "version": entry["version"],
                "domain": "личное",
                "reason": "Уточнение",
            },
            "Владелец",
        )
        self.assertEqual(catalog.upsert(*args, "schema 3"), "edited")
        self.assertEqual(self.graph.record(entry["id"])["domain"], "личное")
