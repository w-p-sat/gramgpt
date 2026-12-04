import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from parser_catalog import import_rows, source_details, statistics
from parser_source_api import router
from parser_source_providers import ADAPTERS, Finding, zenodo_files
from parser_source_registry import connect, init, list_rows, metrics, save_findings, source_import, state, tick


class SourceRegistryTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.registry, self.catalog = directory / "registry.db", directory / "catalog.db"
        init(self.registry)
        app = FastAPI()
        app.include_router(router(self.registry, self.catalog))
        self.client = TestClient(app)
        self.root = "/api/group-search/sources"

    def request(self, method, route, status=200, **options):
        response = self.client.request(method, self.root + route, **options)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def test_links_without_catalog_files_are_screened_and_logged(self):
        with closing(connect(self.registry)) as db, db:
            save_findings(db, "wikimedia", [Finding("Reference", "https://en.wikipedia.org/?curid=42",
                                                      "", "link", username="sample_group"),
                                           Finding("Same reference", "https://en.wikipedia.org/?curid=43",
                                                   "", "link", username="SAMPLE_GROUP")])
            db.execute("UPDATE source SET state='review' WHERE username='sample_group'")
        init(self.registry)
        init(self.registry)
        self.assertEqual(list_rows("source", 25, 0, self.registry, "review")["total"], 0)
        rejected = list_rows("source", 25, 0, self.registry, "rejected")["items"]
        self.assertEqual([row["classification"] for row in rejected], ["telegram_reference"])
        with closing(connect(self.registry)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event WHERE action='screened'").fetchone()[0], 2)

    def test_group_metadata_is_kept_for_review_and_unrelated_files_are_ignored(self):
        names = ["chats.csv", "chat_language.csv", "users.json", "messages.csv", "readme.txt"]
        record = {"id": 123, "metadata": {"title": "Telegram chats", "access_right": "open",
                                          "license": {"id": "odc-by-1.0"}, "resource_type": {"type": "dataset"}},
                  "files": [{"key": name, "links": {"self": f"https://zenodo.org/files/{name}"}} for name in names]}
        findings = list(zenodo_files(record))
        self.assertEqual([finding.file.rsplit("/", 1)[-1] for finding in findings], ["chats.csv"])
        with closing(connect(self.registry)) as db, db:
            save_findings(db, "zenodo", findings, auto_licensed=True)
            self.assertEqual(db.execute("SELECT state FROM source WHERE provider='zenodo'").fetchone()[0], "review")

    def configure(self, auto=False):
        return self.request("PUT", "/settings", json={
            "query": "Telegram groups", "providers": ["zenodo"], "minutes": 60, "auto_licensed": auto,
        })

    def test_catalog_upload_and_preset_source_cursor(self):
        query = {"extension": "txt", "url": "https://example.org/groups.txt",
                 "license": "CC-BY-4.0", "attribution": "Synthetic"}
        for expected in (1, 0):
            outcome = self.request("POST", "/import-file", params=query, content=b"@sample_group\n",
                                   headers={"Content-Type": "application/octet-stream"})
            self.assertEqual(outcome["new"], expected)
        self.configure()
        self.request("POST", "/control/start")
        called = []

        def discover(phrase, cursor, get):
            called.append((phrase, cursor))
            return [], "next" if phrase == "astronomy" and not cursor else ""

        with patch.dict(ADAPTERS, zenodo=discover):
            for _ in range(3):
                self.due()
                init(self.registry)
                tick(self.registry, self.catalog, load=lambda *args: {"new": 0},
                     planned=("fixture", ["astronomy", "recipes"]))
        self.assertEqual(called, [("astronomy", ""), ("astronomy", "next"), ("recipes", "")])

    def due(self):
        with closing(connect(self.registry)) as db, db:
            db.execute("UPDATE settings SET next_at=NULL")
            db.execute("UPDATE provider SET next_at=NULL")
            db.execute("UPDATE source SET next_at=NULL")

    @staticmethod
    def finding(license="cc-by-4.0", automatic=False):
        return Finding("Public Telegram groups", "https://zenodo.org/records/123",
                       "https://zenodo.org/records/123/files/groups.csv", ".csv", license, catalog_license=automatic)

    def test_review_import_rescan_dedup_pause_stop_and_restart(self):
        self.configure()
        downloads = []

        def load(row, catalog, allowed):
            self.assertTrue(allowed())
            downloads.append(row["provider"])
            return import_rows(catalog, [{"type": "group", "username": "synthetic_one"}],
                               source_details("source-" + str(row["id"]), row["page"], row["license"], row["attribution"]))

        def discover(query, cursor, get):
            return [self.finding()], "2"

        with patch.dict(ADAPTERS, zenodo=discover):
            tick(self.registry, self.catalog, load=load)
            self.assertEqual(downloads, [])
            self.request("POST", "/control/start")
            tick(self.registry, self.catalog, load=load)
            result = self.request("GET", "/registry?status=review")
            source = result["items"][0]["id"]
            self.assertEqual(result["total"], 1)
            self.assertEqual(downloads, ["tgsonar"])
            self.request("POST", f"/registry/{source}/approve", 422, json={"license": "CC-BY-NC-4.0"})
            self.request("POST", f"/registry/{source}/approve", json={
                "license": "CC-BY-4.0", "attribution": "Fixture", "evidence": "https://zenodo.org/records/123",
            })
            init(self.registry)
            self.assertEqual(state(self.registry)["state"], "running")
            self.assertEqual(state(self.registry)["platforms"][-1]["cursor"], "2")
            self.due()
            tick(self.registry, self.catalog, load=load)
            self.assertEqual(downloads[-2:], ["tgsonar", "zenodo"])
            self.assertEqual(statistics(self.catalog)["unique"], 1)
            self.assertEqual(metrics(self.registry, self.catalog)["growth"], {"day": 1, "week": 1, "month": 1})
            self.request("POST", "/control/pause")
            self.due()
            tick(self.registry, self.catalog, load=lambda *args: self.fail("paused download"))
            self.request("POST", "/control/stop")
            self.request("POST", f"/registry/{source}/reject", json={})
            self.assertEqual(self.request("GET", "/registry?status=rejected")["total"], 1)
            events = self.request("GET", "/events")["items"]
            self.assertTrue({"found", "imported", "approve", "reject"}.issubset(event["action"] for event in events))

    def test_automatic_open_catalog_and_rate_limit(self):
        self.configure(auto=True)
        self.request("POST", "/control/start")
        with patch.dict(ADAPTERS, zenodo=lambda *args: ([self.finding(automatic=True)], "")):
            tick(self.registry, self.catalog, load=lambda *args: {"new": 0})
        rows = self.request("GET", "/registry?status=approved")["items"]
        source = next(item for item in rows if item["provider"] == "zenodo")
        self.assertEqual(source["automatic"], 1)
        payload = BytesIO(b"type,username,phone\ngroup,synthetic_one,0000\n")
        with (patch("parser_source_registry.get_json"), patch("parser_source_registry.zenodo_files",
              return_value=[self.finding(automatic=True)]), patch("parser_source_registry.public_open", return_value=payload)):
            with self.assertRaises(ValueError):
                source_import(source, self.catalog, lambda: True)
        self.assertFalse(self.catalog.exists())
        payload = BytesIO(b"type,username,title\ngroup,synthetic_one,Fixture\n")
        with (patch("parser_source_registry.get_json"), patch("parser_source_registry.zenodo_files",
              return_value=[self.finding(automatic=True)]), patch("parser_source_registry.public_open", return_value=payload)):
            self.assertEqual(source_import(source, self.catalog, lambda: True)["new"], 1)
        self.assertEqual(statistics(self.catalog)["unique"], 1)

        def limit(*args):
            raise HTTPError("https://zenodo.org", 429, "limited", {"Retry-After": "86460"}, None)

        self.due()
        with patch.dict(ADAPTERS, zenodo=limit):
            tick(self.registry, self.catalog, load=lambda *args: {"new": 0})
        self.assertEqual(state(self.registry)["platforms"][-1]["status"], "rate_limited")
        self.due()
        with patch.dict(ADAPTERS, zenodo=lambda *args: self.fail("retried before quota reset")):
            tick(self.registry, self.catalog, load=lambda *args: {"new": 0})

    def test_wikimedia_retains_public_links_and_cursor(self):
        findings, cursor = ADAPTERS["wikimedia"]("Telegram", "", lambda *args, **kwargs: {
            "query": {"exturlusage": [
                {"title": "Fixture", "pageid": 1, "url": "https://t.me/synthetic_group"},
                {"title": "Private", "pageid": 2, "url": "https://t.me/+invite"},
            ]}, "continue": {"eucontinue": "abc"},
        })
        self.assertEqual([finding.username for finding in findings], ["synthetic_group"])
        self.assertEqual(cursor, "abc")

    def test_pause_during_stream_rolls_back_growth(self):
        with self.assertRaises(InterruptedError):
            import_rows(self.catalog, [{"type": "group", "username": "synthetic_chat"}],
                        source_details("tgsonar"), may_continue=iter([True, False]).__next__)
        self.assertEqual(statistics(self.catalog)["unique"], 0)
        self.assertEqual(metrics(self.registry, self.catalog)["growth"]["day"], 0)
