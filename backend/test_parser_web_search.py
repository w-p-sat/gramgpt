import asyncio
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from parser_catalog import import_rows, lookup_usernames, source_details, statistics
from parser_geography import country_key, group_country
from parser_query_expansion import variants
from parser_web_api import apply_checks, pending, router, verification_lock, verification_stats
from group_discovery_api import export_names, target_rows
from parser_web_providers import QuotaError, query_urls, serper_available, tavily_available, username
from parser_web_search import candidate_audit, capture, configure, connect, control, diagnostics, engine_config, fingerprint, history, init, now, queries, read_web_findings, recent_verdict, record_web_checks, retry_time, status, tick
from parser_targets import TargetCriteria, assess


class WebSearchTests(unittest.TestCase):
    def test_wal_read_snapshot_and_connection_retry_do_not_replay_success(self):
        instant = now()
        target = TargetCriteria(keywords=["fixture"], providers={"wikimedia": 10}, minutes=15)
        configure({"preset_id": 8, "target": target.model_dump(), "minutes": 15}, self.db)
        engine_config("wikimedia", True, 10, None, False, False, self.db)
        control("running", self.db)
        calls = Mock(side_effect=[URLError("synthetic outage"), []])
        with patch("parser_web_search.now", return_value=instant):
            tick(self.db, self.catalog, urls=calls)
            self.assertEqual(history(self.db)[0]["status"], "network_error")
        # A long reader must not stop another connection updating Parser state.
        with closing(connect(self.db)) as reader:
            reader.execute("BEGIN")
            self.assertEqual(reader.execute("SELECT state FROM config").fetchone()[0], "running")
            control("paused", self.db)
            self.assertEqual(reader.execute("SELECT state FROM config").fetchone()[0], "running")
        control("running", self.db)
        init(self.db)
        with patch("parser_web_search.now", return_value=instant + timedelta(hours=2)):
            tick(self.db, self.catalog, urls=calls)
        with patch("parser_web_search.now", return_value=instant + timedelta(hours=23)):
            tick(self.db, self.catalog, urls=calls)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual([row["status"] for row in history(self.db)], ["ok", "network_error"])

    def test_virtual_day_no_reopening_requests_after_restart_and_empty_results(self):
        from datetime import datetime, timezone
        start = datetime(2026, 12, 8, tzinfo=timezone.utc)
        target = TargetCriteria(keywords=[f"fixture {number}" for number in range(24)],
                                providers={"wikimedia": 24, "telediscover": 24}, minutes=15)
        engine_config("wikimedia", True, 24, None, False, False, self.db)
        engine_config("telediscover", True, 24, None, False, False, self.db)
        configure({"preset_id": 7, "target": target.model_dump(), "minutes": 15}, self.db)
        control("running", self.db)
        calls = Mock(return_value=[])
        for hour in range(24):
            with patch("parser_web_search.now", return_value=start + timedelta(hours=hour)):
                if hour in (4, 12):
                    init(self.db)
                tick(self.db, self.catalog, urls=calls)
        executed = [(call.args[0], call.args[1]) for call in calls.call_args_list]
        self.assertEqual(len(executed), len(set(executed)))
        self.assertEqual(len(executed), 24)
        with patch("parser_web_search.now", return_value=start + timedelta(hours=23, minutes=59)):
            self.assertEqual(status(self.db)["waiting_reason"], "sources_unavailable")
        self.assertEqual(sum(row["new_groups"] for row in history(self.db)), 0)

    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.db, self.catalog = folder / "web.db", folder / "catalog.db"
        init(self.db)

    def test_verification_lock_is_shared_per_database_and_event_loop(self):
        async def contend():
            lock = verification_lock(self.db)
            self.assertIs(lock, verification_lock(self.db))
            self.assertIsNot(lock, verification_lock(self.catalog))
            async with lock:
                waiting = asyncio.create_task(verification_lock(self.db).acquire())
                await asyncio.sleep(0)
                self.assertFalse(waiting.done())
            self.assertTrue(await asyncio.wait_for(waiting, 1))
            lock.release()
            return lock

        # Retain the first lock to prove that a new loop never reuses it.
        original = asyncio.run(contend())
        self.assertIsNot(original, asyncio.run(contend()))

    def test_paid_provider_confirmation_survives_restart_and_key_replacement_requires_confirmation(self):
        with patch("parser_web_search.protect", return_value=b"ciphertext"):
            engine_config("exa", True, 3, "synthetic", False, True, self.db)
            init(self.db)
            self.assertTrue(next(engine for engine in status(self.db)["engines"] if engine["id"] == "exa")["free_account"])
            with closing(connect(self.db)) as db, db:
                db.execute("ALTER TABLE engine DROP COLUMN free_account")
            init(self.db)
            legacy = next(engine for engine in status(self.db)["engines"] if engine["id"] == "exa")
            self.assertTrue(legacy["has_key"])
            self.assertFalse(legacy["free_account"])
            self.assertFalse(legacy["enabled"])
            with self.assertRaises(ValueError):
                engine_config("exa", True, 3, None, False, None, self.db)
            engine_config("exa", True, 3, None, False, True, self.db)
            with closing(connect(self.db)) as db, db:
                db.execute("UPDATE engine SET status='rate_limited',retry_after='2099-01-01' WHERE id='exa'")
            engine_config("exa", True, 4, None, False, None, self.db)
            with closing(connect(self.db)) as db:
                self.assertEqual(tuple(db.execute("SELECT status,retry_after FROM engine WHERE id='exa'").fetchone()),
                                 ("rate_limited", "2099-01-01"))
            with self.assertRaises(ValueError):
                engine_config("exa", True, 3, "replacement", False, False, self.db)
            engine_config("exa", False, 3, None, True, False, self.db)
            self.assertFalse(next(engine for engine in status(self.db)["engines"] if engine["id"] == "exa")["free_account"])

    def test_twenty_four_hour_clock_preserves_cache_and_progress(self):
        instant = now().replace(day=2, hour=0, minute=0, second=0, microsecond=0)
        configure({"keywords": "astronomy", "minutes": 60}, self.db)
        engine_config("wikimedia", True, 3, None, False, False, self.db)
        control("running", self.db)
        urls = Mock(return_value=[])
        for hour in range(25):
            with patch("parser_web_search.now", return_value=instant + timedelta(hours=hour)):
                tick(self.db, self.catalog, urls=urls)
                if hour == 12:
                    init(self.db)
        self.assertEqual(urls.call_count, 1)
        self.assertFalse(status(self.db)["cycle_active"])

    def test_web_first_uses_complete_current_evidence_and_preserves_fallback(self):
        target = TargetCriteria(keywords=["astronomy"], languages=["en"], verify_writing=True)
        filters = {"min_members": 100}
        options = {"target": target.model_dump(), "target_filters": filters}
        configure(options, self.db)
        control("running", self.db)

        def metadata(name, **changes):
            return {"url": "https://t.me/" + name, "title": "Astronomy group", "description": "Astronomy and telescopes",
                    "kind": "supergroup", "members": 200, "language": "en", **changes}

        def save(provider, rows, at):
            with closing(connect(self.db)) as db, db:
                request = db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES(?,'fixture',?,'fixture','ok')",
                                     (provider, at.isoformat())).lastrowid
                names = capture(db, request, rows, {}, target=target, filters=filters)
                db.executemany("INSERT INTO pending(request_id,username) VALUES(?,?)", ((request, name) for name in names))

        at = now()
        save("telediscover", [metadata("verified_group"), metadata("conflicting_group"),
                              metadata("missing_group", language=None), metadata("small_group", members=10),
                              metadata("news_channel", kind="channel"),
                              metadata("astronomy_unrelated", title="Cooking", description="Recipes"),
                              metadata("duplicated_group"), metadata("duplicated_group", kind="channel")], at)
        first_seen = at - timedelta(hours=25)
        save("telediscover", [metadata("expired_group"), metadata("verified_group")], first_seen)
        save("tavily", [metadata("search_only"), metadata("conflicting_group", kind="channel")], at)
        web = read_web_findings(self.db, target, filters)
        self.assertEqual(web["verified_group"]["category"], "manual_access")
        self.assertEqual(web["verified_group"]["source"], "telediscover")
        self.assertEqual(web["verified_group"]["first_seen_at"], first_seen.isoformat())
        self.assertEqual(web["verified_group"]["checked_at"], at.isoformat())
        self.assertEqual(web["conflicting_group"]["reason"], "web_evidence_conflict")
        self.assertEqual(web["duplicated_group"]["reason"], "web_evidence_conflict")
        self.assertEqual(web["astronomy_unrelated"]["reason"], "target_keywords")
        self.assertEqual(web["news_channel"]["category"], "rejected")
        self.assertEqual(web["small_group"]["reason"], "target_members")
        self.assertNotIn("expired_group", web)
        self.assertEqual(set(pending(self.db, self.catalog, options)),
                         {"missing_group", "conflicting_group", "search_only", "expired_group", "duplicated_group"})
        items = [dict(row, key=row["username"]) for row in target_rows(self.catalog, self.db, target, filters)
                 if row.get("web_source")]
        self.assertEqual(export_names(items), ["verified_group"])
        # A stopped Telegram coordinator is unnecessary for the persistent web cycle.
        record_web_checks(self.db)
        record_web_checks(self.db)
        stats = verification_stats(self.db, self.catalog, include_sources=True)
        result = stats["web"]
        self.assertEqual((result["checked"], result["confirmed"], result["telegram_pending"], result["saved"]), (8, 1, 5, 1))
        self.assertEqual(result["rate_per_minute"], 1.6)
        self.assertEqual(result["reasons"], {"target_kind": 1, "target_members": 1, "target_keywords": 1})
        directory = next(row for row in stats["sources"] if row["source"] == "telediscover")
        self.assertEqual(directory["confirmed"], 1)
        switched = target.model_copy(update={"keywords": ["cooking"]})
        self.assertEqual(read_web_findings(self.db, switched, filters)["verified_group"]["category"], "irrelevant")
        with closing(connect(self.db)) as db, db:
            db.execute("INSERT INTO web_identity VALUES(?,NULL,?)", (fingerprint("verified_group"), now().isoformat()))
        self.assertNotIn("verified_group", read_web_findings(self.db, target, filters))

    def test_catalog_metadata_requeues_archived_web_candidate_without_confirming_it(self):
        target = TargetCriteria(keywords=["astronomy"], languages=["en"])
        options = {"target": target.model_dump()}
        with closing(connect(self.db)) as db, db:
            request_id = db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES('wikimedia','fixture',?,'fixture','ok')",
                                    (now().isoformat(),)).lastrowid
            capture(db, request_id, ["https://t.me/sky_fixture", "https://t.me/first_fixture"],
                    {}, target=target, filters={})
        self.assertEqual(pending(self.db, self.catalog, options), ["first_fixture", "sky_fixture"])
        import_rows(self.catalog, [{"username": "sky_fixture", "title": "Astronomy discussion",
                                    "type": "group", "language": "en"}], source_details("tgsonar"))
        self.assertEqual(pending(self.db, self.catalog, options), ["sky_fixture", "first_fixture"])
        self.assertEqual(read_web_findings(self.db, target, {}), {})
        self.assertEqual(pending(self.db, self.catalog, options), ["sky_fixture", "first_fixture"])

    def test_archived_missing_metadata_is_dispatched_without_a_current_preset_decision(self):
        target = TargetCriteria(keywords=["astronomy"])
        options = {"target": target.model_dump()}
        with closing(connect(self.db)) as db, db:
            request_id = db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES('wikimedia','fixture',?,'fixture','ok')",
                                    (now().isoformat(),)).lastrowid
            capture(db, request_id, ["https://t.me/sky_archive", "https://t.me/sky_channel"],
                    {}, target=target, filters={})
            db.execute("DELETE FROM web_target_decision WHERE request_id=?", (request_id,))
            db.execute("UPDATE web_candidate SET outcome='channel',reason='telegram_broadcast_channel' WHERE name='sky_channel'")
        self.assertEqual(pending(self.db, self.catalog, options), ["sky_archive"])
        self.assertEqual(pending(self.db, self.catalog, options), ["sky_archive"])
        self.assertEqual(read_web_findings(self.db, target, {}), {})

    def test_metadata_priority_and_channel_cache_preserve_pending(self):
        target = TargetCriteria(keywords=["astronomy"], languages=["en"])
        options = {"target": target.model_dump(), "target_filters": {"min_members": 100}}
        items = ["https://t.me/ambiguous_group", "https://t.me/cached_channel",
                 {"url": "https://t.me/orbit_club", "title": "Astronomy", "kind": "supergroup",
                  "description": "Astronomy club", "language": "en", "members": 200},
                 {"url": "https://t.me/broadcast_only", "title": "Telegram: Channel · Astronomy"}]
        with closing(connect(self.db)) as db, db:
            db.execute("INSERT INTO request(id,provider,query,at,cycle,status) VALUES(1,'wikimedia','fixture',?,'fixture','ok')",
                       (now().isoformat(),))
            names = capture(db, 1, items, {}, target=target, filters=options["target_filters"], verify_unclassified=True)
            self.assertNotIn("broadcast_only", names)
            db.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)", ((name,) for name in names))
            identity = fingerprint("cached_channel")
            db.execute("UPDATE web_candidate SET outcome='channel',reason='telegram_broadcast_channel' WHERE fingerprint=?",
                       (identity,))
            db.execute("INSERT INTO web_identity VALUES(?,NULL,?)", (identity, (now() - timedelta(days=14)).isoformat()))
            self.assertEqual(recent_verdict(db, "cached_channel", now()), "cached_telegram_channel")
        self.assertEqual(pending(self.db, self.catalog, options), ["orbit_club", "ambiguous_group", "broadcast_only"])
        with closing(connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pending").fetchone()[0], 4)

    def test_slow_web_engine_does_not_block_another_engine(self):
        configure({"keywords": "astronomy"}, self.db)
        for provider in ("commoncrawl", "wikimedia"):
            engine_config(provider, True, 5, None, False, False, self.db)
        control("running", self.db)
        other_finished = Event()
        observed = []

        def search(provider, *_):
            if provider == "commoncrawl":
                observed.append(other_finished.wait(3))
            else:
                other_finished.set()
            return []

        tick(self.db, self.catalog, urls=search, archive=lambda: "CC-MAIN-2026-47", parallel=True)
        self.assertEqual(observed, [True])
        self.assertEqual({row["provider"] for row in history(self.db) if row["status"] == "ok"},
                         {"commoncrawl", "wikimedia"})

    def test_telediscover_uses_public_metadata_and_cooldown(self):
        rows = [
            {"username": "orbit_club", "name": "Astronomy club", "type": "supergroup",
             "language": "english", "short_description": "Astronomy", "total_members": 80},
            {"username": "orbit_channel", "name": "Astronomy channel", "type": "channel"},
        ]
        get = Mock(return_value=rows)
        result = query_urls("telediscover", "site:t.me astronomy club", get=get, metadata=True)
        get.assert_called_once_with("https://telediscover.com/api/v1/search/astronomy%20club")
        self.assertEqual(result[0]["language"], "en")
        self.assertEqual(result[0]["members"], 80)
        target = TargetCriteria(keywords=["astronomy", "orbit"], languages=["en"], providers={"telediscover": 2})
        options = {"preset_id": 1, "target": target.model_dump()}
        engine_config("telediscover", True, 2, None, False, False, self.db)
        configure(options, self.db)
        control("running", self.db)
        search = Mock(return_value=result)
        tick(self.db, self.catalog, urls=search)
        tick(self.db, self.catalog, urls=search)
        search.assert_called_once()
        self.assertEqual(pending(self.db, self.catalog, options), [])
        self.assertEqual({item["username"]: item["audit_category"] for item in candidate_audit(self.db, target, {})},
                         {"orbit_club": "candidate", "orbit_channel": "rejected"})
        self.assertEqual(pending(self.db, self.catalog, options, checked={"orbit_club"}), [])
        self.assertEqual(diagnostics(self.db)["duplicates"], 0)
        self.assertEqual(pending(self.db, self.catalog, options), [])

    def test_target_preset_queries_quota_and_triage(self):
        astronomy = TargetCriteria(categories={"Астрономія": ["телескоп", "зорі"]},
                                   stop_words=["продаж"], providers={"wikimedia": 1}, rights=["text"])
        options = {"preset_id": 1, "target": astronomy.model_dump(), "target_filters": {}}
        configure(options, self.db)
        engine_config("wikimedia", True, 5, None, False, False, self.db)
        engine_config("commoncrawl", True, 5, None, False, False, self.db)
        control("running", self.db)
        urls = Mock(return_value=[
            {"url": "https://t.me/sky_club", "title": "Телескоп", "description": "Аматори"},
            {"url": "https://t.me/sky_channel", "title": "Телескоп", "description": "15 000 subscribers. Астрономія"},
            {"url": "https://t.me/sky_robotbot", "title": "Телескоп"},
            {"url": "https://t.me/sky_sales", "title": "Продаж", "description": "Телескоп"},
            {"url": "https://t.me/recipes_forum", "title": "Рецепти", "description": "Домашня випічка"},
            "https://t.me/unknown_kind",
        ])
        tick(self.db, self.catalog, urls=urls)
        tick(self.db, self.catalog, urls=urls)
        quota = next(engine for engine in status(self.db)["engines"] if engine["id"] == "wikimedia")
        self.assertEqual((quota["local_remaining"], quota["preset_used"], quota["preset_remaining"]), (4, 1, 0))
        self.assertIsNone(quota["reported_remote_remaining"])
        self.assertIsNotNone(quota["local_reset_at"])
        urls.assert_called_once_with("wikimedia", "site:t.me телескоп", "")
        self.assertEqual(pending(self.db, self.catalog, options),
                         ["sky_club", "recipes_forum", "sky_channel", "sky_sales", "unknown_kind"])
        outcomes = {row["username"]: row["audit_category"] for row in candidate_audit(self.db, astronomy, {})}
        self.assertEqual(outcomes, {"sky_club": "candidate", "sky_channel": "rejected", "sky_robotbot": "rejected",
                                    "sky_sales": "irrelevant", "recipes_forum": "irrelevant", "unknown_kind": "review"})
        cooking = TargetCriteria(keywords=["рецепти"], providers={"wikimedia": 1})
        configure({"preset_id": 2, "target": cooking.model_dump()}, self.db)
        self.assertIn("recipes_forum", pending(self.db, self.catalog, {"target": cooking.model_dump()}))
        self.assertEqual(pending(self.db, self.catalog, {"target": cooking.model_dump()})[0], "recipes_forum")
        tick(self.db, self.catalog, urls=urls)
        self.assertEqual(urls.call_args.args[1], "site:t.me рецепти")
        self.assertEqual(len(history(self.db)), 2)
        row = {"username": "sky_club", "kind": "group", "title": "Телескоп", "rights": {"text": True}}
        self.assertEqual(assess(row, astronomy, {})[0], "candidate")
        self.assertEqual(assess(row, astronomy, {}, checked=True)[0], "confirmed")
        writing = astronomy.model_copy(update={"verify_writing": True})
        for conditions in ({"rights": {}}, {"status": "closed", "rights": {"text": False}},
                           {"public_access": False}, {"status": "unavailable", "public_access": False},
                           {"membership_required": True},
                           {"join_request": True}, {"captcha_required": True}):
            for preset in (astronomy, writing):
                with self.subTest(conditions=conditions, verify_writing=preset.verify_writing):
                    self.assertEqual(assess({**row, **conditions}, preset, {}, checked=True)[0], "manual_access")
                    self.assertEqual(assess({**row, **conditions, "title": "Unrelated"}, preset, {}, checked=True)[0],
                                     "irrelevant")

    def test_preset_distinguishes_geography_public_access_and_writing(self):
        preset = TargetCriteria(keywords=["робота"], countries=["Polska"])
        row = {"title": "Робота", "kind": "supergroup", "username": "robota_Wroclaw",
               "public_access": True, "membership_required": True, "is_member": False,
               "status": "review", "rights": {"text": None}}
        self.assertEqual(assess(row, preset, {}, checked=True), ("confirmed", "target_match"))
        self.assertEqual(assess({**row, "username": "robota_chat", "query": "робота Польща"},
                                preset, {}, checked=True), ("review", "target_country_unknown"))
        writing = preset.model_copy(update={"verify_writing": True})
        self.assertEqual(assess({**row, "join_to_send": True}, writing, {}, checked=True),
                         ("manual_access", "target_access_required"))
        for name in ("Polsce", "Польшча", "Польша", "Poland", "Польщі", "pl"):
            self.assertEqual(country_key(name), "PL")
        for city in ("Warsaw", "Варшава", "Уроцлаў", "Краков", "Gdańsk", "Bialystok"):
            self.assertEqual(group_country({"description": f"Робота {city}"}), "PL")
        self.assertIsNone(group_country({"title": "Poland Germany"}))

    def test_only_required_rights_send_a_group_to_manual_check(self):
        preset = TargetCriteria(keywords=["робота"], rights=["text"], verify_writing=True)
        row = {"title": "Робота", "kind": "supergroup", "username": "robota_chat", "public_access": True,
               "rights": {"text": True, "photo": False, "video": False, "document": False}}
        verdict = lambda row, preset, account=None: assess(row, preset, {}, checked=True, account_id=account)
        self.assertEqual(verdict(row, preset), ("confirmed", "target_match"))
        self.assertEqual(verdict(row, preset.model_copy(update={"rights": ["text", "photo"]})),
                         ("manual_access", "target_rights"))
        self.assertEqual(verdict({**row, "rights": {"text": None, "photo": False}}, preset),
                         ("manual_access", "target_rights_unknown"))
        own = preset.model_copy(update={"account_rights": True})
        self.assertEqual(verdict(row, own, 5), ("manual_access", "target_account_rights_unknown"))
        self.assertEqual(verdict({**row, "checked_account_id": 5, "account_rights": {"text": False}}, own, 5),
                         ("manual_access", "target_account_rights"))
        self.assertEqual(verdict({**row, "checked_account_id": 5, "account_rights": {"text": True}}, own, 5)[0], "confirmed")

    def test_each_source_reports_why_it_waits(self):
        target = TargetCriteria(keywords=["робота", "житло"], providers={"wikimedia": 1})
        configure({"preset_id": 7, "target": target.model_dump(), "minutes": 60}, self.db)
        reason = lambda name: next((row["wait_reason"], row["wait_until"]) for row in status(self.db)["engines"]
                                   if row["id"] == name)
        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE engine SET enabled=0")
        self.assertEqual(reason("wikimedia"), ("disabled", None))
        engine_config("wikimedia", True, 10, None, False, None, self.db)
        engine_config("commoncrawl", True, 10, None, False, None, self.db)
        self.assertEqual(reason("commoncrawl")[0], "not_in_preset")
        self.assertEqual(reason("wikimedia")[0], "stopped")
        control("running", self.db)
        self.assertEqual(reason("wikimedia"), (None, None))
        with patch("parser_web_search.now", return_value=now()):
            tick(self.db, self.catalog, urls=Mock(return_value=[]))
        self.assertEqual(reason("wikimedia")[0], "preset_quota")
        # GramGPT's own low-yield pause belongs to the previous preset.
        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE engine SET status='low_yield',retry_after='2999-01-01' WHERE id='wikimedia'")
        control("stopped", self.db)
        configure({"preset_id": 8, "target": target.model_dump(), "minutes": 60}, self.db, selection=True)
        self.assertEqual(next(row["status"] for row in status(self.db)["engines"] if row["id"] == "wikimedia"), "ready")

    def test_russian_keyword_inflections_preserve_language_and_phrase_order(self):
        target = TargetCriteria(keywords=["поиск вакансий"], languages=["ru"])
        row = {"title": "Поиска вакансии", "username": "work_fixture", "kind": "supergroup", "members": 100}
        self.assertEqual(assess({**row, "language": "ru"}, target, {})[0], "candidate")
        self.assertEqual(assess(row, target, {}, checked=True), ("review", "target_missing_evidence"))
        self.assertEqual(assess({**row, "language": "uk"}, target, {}), ("irrelevant", "target_language"))
        self.assertEqual(assess({**row, "title": "Вакансии для поиска"}, target, {}),
                         ("irrelevant", "target_keywords"))
        target.minimum_matches = 2
        target.keywords.append("поиска вакансии")
        self.assertEqual(assess(row, target, {}), ("irrelevant", "target_keywords"))

    def test_urls_and_query_generation(self):
        self.assertEqual(username("https://t.me/s/Public_Chat/123"), "public_chat")
        for link in ("https://t.me/+secret", "https://t.me/joinchat/invite", "https://t.me/SomeBot",
                     "https://t.me.evil.example/Public_Chat", "https://t.me/public_chat/help"):
            self.assertIsNone(username(link))
        generated = queries({"keywords": '\ufeffkeyword;note\n"Python";technical', "topics": "робота",
                             "countries": "Польща", "cities": "Варшава", "professions": "QA"})
        self.assertEqual(generated, ["site:t.me Python", "site:t.me робота Польща Варшава QA"])
        get = Mock(return_value={"query": {"pages": [{"extlinks": [{"url": "https://t.me/public_chat"}]}]}})
        self.assertEqual(query_urls("wikimedia", generated[-1], get=get), ["https://t.me/public_chat"])
        self.assertIn("elquery=t.me", get.call_args.args[0])

    def test_tavily_fails_closed_and_uses_basic_search(self):
        key = "synthetic-key"
        payload = {"key": {"usage": 24, "limit": 25}, "account": {"current_plan": "Researcher",
                   "plan_limit": 1000, "plan_usage": 60, "paygo_limit": 0, "paygo_usage": 0}}
        self.assertEqual(tavily_available(key, Mock(return_value=payload)), 1)
        for limit in (None, 1, False):
            with self.subTest(limit=limit), self.assertRaises(QuotaError):
                payload["account"]["paygo_limit"] = limit
                tavily_available(key, Mock(return_value=payload))
        payload["account"]["paygo_limit"] = None
        self.assertEqual(tavily_available(key, Mock(return_value=payload), allow_null_paygo=True), 1)
        del payload["account"]["paygo_limit"]
        with self.assertRaises(QuotaError):
            tavily_available(key, Mock(return_value=payload), allow_null_paygo=True)
        get = Mock(return_value={"results": []})
        query_urls("tavily", "site:t.me python", key, get)
        body = get.call_args.args[2]
        self.assertEqual(body["search_depth"], "basic")
        self.assertFalse(body["auto_parameters"])

    def test_serper_and_exa_only_request_bounded_search(self):
        serper = Mock(return_value={"organic": [{"link": "https://t.me/public_chat", "snippet": "ignored"}]})
        exa = Mock(return_value={"results": [{"url": "https://t.me/public_chat", "text": "ignored"}]})
        self.assertEqual(query_urls("serper", "site:t.me test", "fixture", serper), ["https://t.me/public_chat"])
        self.assertEqual(query_urls("exa", "site:t.me test", "fixture", exa), ["https://t.me/public_chat"])

        self.assertEqual(serper.call_args.args[2]["num"], 10)
        self.assertEqual(exa.call_args.args[2]["type"], "lite")
        self.assertNotIn("contents", exa.call_args.args[2])
        exhausted = HTTPError("https://google.serper.dev/search", 402, "quota", {}, None)
        self.assertTrue(retry_time(exhausted, "serper", now()).startswith("9999"))

    def test_serper_balance_must_fit_the_free_trial(self):
        self.assertEqual(serper_available("fixture", Mock(return_value={"balance": 2407})), 2407)
        for value in (0, 2501, True, None):
            with self.subTest(value=value), self.assertRaises(QuotaError):
                serper_available("fixture", Mock(return_value={"balance": value}))

    def test_scheduler_dedup_quota_and_classification(self):
        import_rows(self.catalog, [{"username": "existing_chat", "type": "group"}], source_details("tgsonar"))
        configure({"keywords": "python\nsecond\nthird"}, self.db)
        engine_config("commoncrawl", True, 1, None, False, False, self.db)
        engine_config("wikimedia", True, 3, None, False, False, self.db)
        urls = Mock(return_value=["https://t.me/existing_chat", "https://t.me/synthetic_chat",
                                  "https://t.me/synthetic_other"])
        archive = lambda: "CC-MAIN-2026-47"
        tick(self.db, self.catalog, urls=urls, archive=archive)
        urls.assert_not_called()
        control("running", self.db)
        tick(self.db, self.catalog, urls=urls, archive=archive)
        self.assertEqual(status(self.db)["pending"], 2)
        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE pending SET run_id=42")
        apply_checks(self.db, self.catalog, 42, {"synthetic_chat": {
            "username": "synthetic_chat", "telegram_id": -1000000000420, "kind": "supergroup", "title": "Fixture",
        }})
        self.assertEqual(statistics(self.catalog)["unique"], 2)
        self.assertEqual(sum(row["new_groups"] for row in history(self.db)), 1)
        init(self.db)
        control("running", self.db)
        tick(self.db, self.catalog, urls=urls, archive=archive)
        self.assertEqual(urls.call_count, 3)
        self.assertEqual(next(row for row in status(self.db)["engines"] if row["id"] == "commoncrawl")["remaining"], 0)
        self.assertEqual(len({row["query"] for row in history(self.db) if row["provider"] == "wikimedia"}), 2)
        control("paused", self.db)
        tick(self.db, self.catalog, urls=urls, archive=archive)
        self.assertEqual(urls.call_count, 3)

    def test_cycle_drains_full_list_with_restart_and_interval_after_completion(self):
        instant = now()
        words = [f"keyword_{index:03d}" for index in range(135)]
        configure({"keywords": "\n".join(words), "minutes": 60}, self.db)
        engine_config("wikimedia", True, 140, None, False, False, self.db)
        with closing(connect(self.db)) as db, db:
            db.executemany("INSERT INTO request(provider,query,at,cycle,status) VALUES('wikimedia',?,?,?,'ok')",
                           (("site:t.me " + word, instant.isoformat(), instant.strftime("%Y-%m")) for word in words[:2]))
        control("running", self.db)
        urls = Mock(return_value=[])
        with patch("parser_web_search.now", return_value=instant):
            tick(self.db, self.catalog, urls=urls)
            self.assertEqual(status(self.db)["progress"]["wikimedia"], {
                "processed": 1, "cached": 2, "interrupted": 0, "remaining": 132, "current": words[3],
            })
            self.assertIsNone(status(self.db)["next_at"])
            control("paused", self.db)
            init(self.db)
            tick(self.db, self.catalog, urls=urls)
            self.assertEqual(urls.call_count, 1)
            control("running", self.db)
            for _ in range(132):
                tick(self.db, self.catalog, urls=urls)
            self.assertEqual([call.args[1] for call in urls.call_args_list], ["site:t.me " + word for word in words[2:]])
            result = status(self.db)
            self.assertEqual(result["progress"]["wikimedia"]["remaining"], 0)
            self.assertEqual(result["next_at"], (instant + timedelta(hours=1)).isoformat())
        with patch("parser_web_search.now", return_value=instant + timedelta(minutes=59)):
            tick(self.db, self.catalog, urls=urls)
            self.assertEqual(urls.call_count, 133)

    def test_interrupted_reservation_keeps_cursor_and_consumed_quota(self):
        configure({"keywords": "first\nsecond\nthird"}, self.db)
        engine_config("wikimedia", True, 100, None, False, False, self.db)
        init(self.db)
        with closing(connect(self.db)) as db, db:
            instant = now()
            req = db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES('wikimedia',?,?,?,'reserved')",
                             ("site:t.me first", instant.isoformat(), instant.strftime("%Y-%m"))).lastrowid
            db.execute("UPDATE scan_work SET state='sending',request_id=? WHERE position=0", (req,))
        init(self.db)
        control("running", self.db)
        urls = Mock(return_value=[])
        tick(self.db, self.catalog, urls=urls)
        self.assertEqual(urls.call_args.args[1], "site:t.me second")
        self.assertEqual(status(self.db)["progress"]["wikimedia"]["interrupted"], 1)
        self.assertEqual(next(e for e in status(self.db)["engines"] if e["id"] == "wikimedia")["used"], 2)

    def test_quota_defers_remaining_without_blocking_next_cycle(self):
        instant = now()
        configure({"keywords": "first\nsecond", "minutes": 60}, self.db)
        engine_config("commoncrawl", True, 1, None, False, False, self.db)
        engine_config("wikimedia", True, 3, None, False, False, self.db)
        control("running", self.db)
        urls = Mock(return_value=[])
        with patch("parser_web_search.now", return_value=instant):
            for _ in range(2):
                tick(self.db, self.catalog, urls=urls, archive=lambda: "CC-MAIN-2026-47")
            result = status(self.db)
            self.assertEqual(urls.call_count, 3)
            self.assertEqual(result["progress"]["commoncrawl"]["current"], "second")
            self.assertEqual(result["next_at"], (instant + timedelta(hours=1)).isoformat())
            engine_config("commoncrawl", True, 2, None, False, False, self.db)
        with patch("parser_web_search.now", return_value=instant + timedelta(hours=1)):
            tick(self.db, self.catalog, urls=urls, archive=lambda: "CC-MAIN-2026-47")
            self.assertEqual(urls.call_args.args[1], "CC-MAIN-2026-47 second")

    def test_failed_provider_defers_bad_word_and_preserves_other_provider_progress(self):
        instant = now()
        configure({"keywords": "first\nsecond", "minutes": 60}, self.db)
        engine_config("commoncrawl", True, 10, None, False, False, self.db)
        engine_config("wikimedia", True, 10, None, False, False, self.db)
        control("running", self.db)
        archive = lambda: "CC-MAIN-2026-47"

        def find(provider, query, key):
            if provider == "commoncrawl" and query.endswith("first"):
                raise TimeoutError
            return []

        urls = Mock(side_effect=find)
        with patch("parser_web_search.now", return_value=instant):
            tick(self.db, self.catalog, urls=urls, archive=archive)
            init(self.db)
            tick(self.db, self.catalog, urls=urls, archive=archive)
            result = status(self.db)
            self.assertEqual(result["progress"]["commoncrawl"]["deferred_by_error"], 1)
            self.assertEqual(result["progress"]["wikimedia"]["processed"], 2)
            self.assertFalse(result["cycle_active"])
            self.assertEqual(urls.call_count, 3)
        with patch("parser_web_search.now", return_value=instant + timedelta(hours=1)):
            tick(self.db, self.catalog, urls=urls, archive=archive)
            self.assertEqual(urls.call_args.args[:2], ("commoncrawl", "CC-MAIN-2026-47 second"))

    def test_commoncrawl_504_stops_after_two_retries_without_blocking_wikimedia(self):
        instant = now().replace(day=1, hour=0)
        configure({"keywords": "astronomy", "minutes": 60}, self.db)
        engine_config("commoncrawl", True, 20, None, False, False, self.db)
        engine_config("wikimedia", True, 20, None, False, False, self.db)
        control("running", self.db)

        def find(provider, query, key):
            if provider == "commoncrawl":
                raise HTTPError("https://index.commoncrawl.org/", 504, "Gateway Timeout", {}, None)
            return []

        urls = Mock(side_effect=find)
        for day in range(4):
            with patch("parser_web_search.now", return_value=instant + timedelta(days=day)):
                tick(self.db, self.catalog, urls=urls, archive=lambda: "CC-MAIN-2026-47")
                init(self.db)
        self.assertEqual(sum(call.args[0] == "commoncrawl" for call in urls.call_args_list), 3)
        self.assertEqual(sum(call.args[0] == "wikimedia" for call in urls.call_args_list), 1)
        self.assertEqual(status(self.db)["progress"]["wikimedia"]["cached"], 1)
        self.assertEqual(status(self.db)["progress"]["commoncrawl"]["retry_exhausted"], 1)

    def test_rejected_credentials_wait_for_key_replacement(self):
        instant = now()
        configure({"keywords": "fixture"}, self.db)
        control("running", self.db)
        with patch("parser_web_search.protect", side_effect=lambda value, **kw: value):
            engine_config("exa", True, 10, "old-fixture", False, True, self.db, free_credits=10)
            urls = Mock(side_effect=HTTPError("https://api.exa.ai/search", 401, "unauthorized", {}, None))
            tick(self.db, self.catalog, urls=urls)
            self.assertFalse(status(self.db)["cycle_active"])
            with patch("parser_web_search.now", return_value=instant + timedelta(days=2)):
                tick(self.db, self.catalog, urls=urls)
                urls.assert_called_once()
                state = next(engine for engine in status(self.db)["engines"] if engine["id"] == "exa")
                self.assertEqual((state["status"], state["next_retry_at"]), ("auth_error", None))
                engine_config("exa", True, 10, "new-fixture", False, True, self.db, free_credits=10)
                state = next(engine for engine in status(self.db)["engines"] if engine["id"] == "exa")
                self.assertEqual((state["status"], state["retry_after"]), ("ready", None))

    def test_cached_preset_tries_a_group_specific_query_without_repeating_the_base_query(self):
        target = TargetCriteria(keywords=["работа"], languages=["ru"], providers={"exa": 3})
        configure({"target": target.model_dump()}, self.db)
        control("running", self.db)
        with patch("parser_web_search.protect", side_effect=lambda value, **kw: value):
            engine_config("exa", True, 3, "synthetic", False, True, self.db, free_credits=1)
            with closing(connect(self.db)) as db, db:
                db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES('exa',?,?,?,'ok')",
                           ("site:t.me работа", now().isoformat(), now().strftime("%Y-%m")))
            urls = Mock(return_value=[])
            tick(self.db, self.catalog, urls=urls)
            urls.assert_called_once_with("exa", "site:t.me работа чат", "synthetic")

    def test_expansion_continues_exhausted_legacy_scan_and_respects_free_balance(self):
        keywords = [f"keyword_{index:03d}" for index in range(117)] + ["робота"]
        target = TargetCriteria(keywords=keywords, languages=["uk"], providers={"exa": 130, "serper": 130})
        configure({"preset_id": 7, "target": target.model_dump()}, self.db)
        instant = now()
        with (patch("parser_web_search.protect", side_effect=lambda value, **kw: value),
              patch("parser_web_search.serper_available", side_effect=[2, 1]) as remote):
            for provider in target.providers:
                engine_config(provider, True, 130, "fixture", False, True, self.db, free_credits=2)
            init(self.db)
            with closing(connect(self.db)) as db, db:
                for provider in target.providers:
                    for keyword in keywords:
                        request = db.execute("""INSERT INTO request(provider,query,at,cycle,status,new_groups)
                            VALUES(?,?,?,?,'ok',?)""",
                            (provider, "SITE:T.ME  " + keyword.upper(), (instant - timedelta(days=31)).isoformat(),
                             "total" if provider == "serper" else instant.strftime("%Y-%m"), int(keyword == "робота")))
                        db.execute("INSERT INTO web_request_preset VALUES(?,7)", (request.lastrowid,))
                db.execute("UPDATE scan_work SET state='done'")
            urls = Mock(return_value=[{"url": "https://t.me/only_synonym", "title": "Вакансії",
                                      "description": "Спільнота фахівців"}])
            tick(self.db, self.catalog, urls=urls)
            urls.assert_not_called()
            control("running", self.db)
            tick(self.db, self.catalog, urls=urls)
            init(self.db)
            tick(self.db, self.catalog, urls=urls)
            tick(self.db, self.catalog, urls=urls)
            self.assertEqual([(call.args[0], call.args[1]) for call in urls.call_args_list], [
                ("exa", "site:t.me робота чат"), ("serper", "site:t.me робота чат"),
                ("exa", "site:t.me робота група"), ("serper", "site:t.me робота група"),
            ])
            self.assertEqual(remote.call_count, 2)
            self.assertEqual({row["free_remaining"] for row in status(self.db)["engines"]
                              if row["id"] in target.providers}, {0})
            self.assertEqual(candidate_audit(self.db, target, {})[0]["audit_category"], "irrelevant")
            self.assertEqual(status(self.db)["cycle_active"], False)

    def test_expansion_uses_preset_synonyms_and_combines_dimensions(self):
        target = TargetCriteria(categories={"Логістика": ["робота"]}, languages=["uk"],
                                countries=["Польща"], cities=["Варшава"], professions=["водій"])
        phrases = set(variants("site:t.me робота", target))
        self.assertTrue({"вакансії", "робота Польща", "робота Варшава",
                         "робота водій", "робота Польща Варшава", "робота Логістика"} <= phrases)
        cities = target.model_copy(update={"cities": []})
        self.assertIn("робота Краків", set(variants("site:t.me робота", cities)))

    def test_expansion_stops_at_remote_denial_and_preset_cap(self):
        target = TargetCriteria(keywords=["робота"], languages=["uk"], providers={"exa": 2, "serper": 5})
        configure({"preset_id": 7, "target": target.model_dump()}, self.db)
        with (patch("parser_web_search.protect", side_effect=lambda value, **kw: value),
              patch("parser_web_search.serper_available", side_effect=[2, QuotaError("fixture")])):
            for provider in target.providers:
                engine_config(provider, True, 5, "fixture", False, True, self.db, free_credits=3)
            control("running", self.db)
            urls = Mock(return_value=[])
            for _ in range(4):
                tick(self.db, self.catalog, urls=urls)
            self.assertEqual([(call.args[0], call.args[1]) for call in urls.call_args_list], [
                ("exa", "site:t.me робота"), ("serper", "site:t.me робота"), ("exa", "site:t.me робота чат"),
            ])
            engines = {engine["id"]: engine for engine in status(self.db)["engines"]}
            self.assertEqual((engines["exa"]["preset_remaining"], engines["exa"]["free_remaining"]), (0, 1))
            self.assertEqual((engines["serper"]["status"], engines["serper"]["free_remaining"]), ("quota", 2))

    def test_free_balance_is_reserved_once_and_key_change_cannot_inherit_it(self):
        configure({"keywords": "first\nsecond"}, self.db)
        control("running", self.db)
        urls = Mock(return_value=[])
        with patch("parser_web_search.protect", side_effect=lambda value, **kw: value):
            engine_config("exa", True, 3, "synthetic", False, True, self.db)
            self.assertEqual(next(engine for engine in status(self.db)["engines"] if engine["id"] == "exa")["status"],
                             "free_credit_required")
            tick(self.db, self.catalog, urls=urls)
            urls.assert_not_called()
            engine_config("exa", True, 3, None, False, True, self.db, free_credits=1)
            # Resume the same cycle without waiting for the normal scan interval.
            with closing(connect(self.db)) as db, db:
                db.execute("UPDATE config SET next_at=NULL")
            tick(self.db, self.catalog, urls=urls)
            init(self.db)
            tick(self.db, self.catalog, urls=urls)
            urls.assert_called_once()
            state = next(engine for engine in status(self.db)["engines"] if engine["id"] == "exa")
            self.assertEqual((state["free_remaining"], state["remaining"], state["status"]),
                             (0, 0, "free_credit_exhausted"))
            engine_config("exa", True, 3, "synthetic", False, True, self.db, free_credits=1)
            self.assertEqual(next(engine for engine in status(self.db)["engines"]
                                  if engine["id"] == "exa")["free_remaining"], 0)
            engine_config("exa", True, 3, "replacement", False, True, self.db)
            self.assertIsNone(next(engine for engine in status(self.db)["engines"]
                                   if engine["id"] == "exa")["free_remaining"])

    def test_candidate_audit_tracks_rejections_and_import(self):
        import_rows(self.catalog, [{"username": "known_group", "type": "group"}], source_details("tgsonar"))
        configure({"keywords": "fixture"}, self.db)
        engine_config("wikimedia", True, 100, None, False, False, self.db)
        control("running", self.db)
        tick(self.db, self.catalog, urls=lambda *args: [
            "https://t.me/new_group", "https://t.me/new_group/1", "https://t.me/known_group",
            "https://t.me/examplebot", "https://t.me/closed_group", "https://t.me/+private",
        ])
        self.assertEqual(diagnostics(self.db)["found_links"], 6)
        self.assertEqual(diagnostics(self.db)["duplicates"], 2)
        self.assertEqual(diagnostics(self.db)["unique_candidates"], 4)
        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE pending SET run_id=2")
        verified = {
            "new_group": {"username": "new_group", "telegram_id": -1000000000123, "kind": "supergroup"},
            "closed_group": {"username": "closed_group", "telegram_id": -1000000000124, "kind": "supergroup"},
        }
        outcomes = {
            "new_group": {"outcome": "open", "reason": "telegram_public_text_allowed"},
            "closed_group": {"outcome": "closed", "reason": "telegram_default_text_restricted"},
            "examplebot": {"outcome": "bot_profile", "reason": "telegram_bot"},
        }
        apply_checks(self.db, self.catalog, 2, verified, outcomes)
        apply_checks(self.db, self.catalog, 2, verified, outcomes)
        audit = diagnostics(self.db, history(self.db)[0]["id"])
        self.assertEqual(audit["added"], 2)
        self.assertEqual(audit["outcomes"]["closed"], 1)
        self.assertEqual(audit["outcomes"]["open"], 1)
        bot = next(item for item in audit["items"] if item["outcome"] == "bot_profile")
        self.assertIsNone(bot["name"])
        self.assertEqual(bot["reason"], "telegram_bot")

    def test_repeated_name_is_audited_without_queuing_a_second_row(self):
        configure({"keywords": "first\nsecond"}, self.db)
        engine_config("wikimedia", True, 100, None, False, False, self.db)
        control("running", self.db)
        tick(self.db, self.catalog, urls=lambda *args: ["https://t.me/EXAMPLE_chat"])
        tick(self.db, self.catalog, urls=lambda *args: ["https://t.me/s/example_chat/20"])
        with closing(connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT username FROM pending").fetchall()[0][0], "example_chat")
            self.assertEqual(db.execute("SELECT count(*) FROM pending").fetchone()[0], 1)
        latest = diagnostics(self.db, history(self.db)[0]["id"])
        self.assertEqual(latest["items"][0]["reason"], "already_queued")

    def test_alias_identity_is_deduplicated_and_recent_verdict_expires(self):
        details = source_details("tgsonar")
        import_rows(self.catalog, [{"username": "first_alias", "telegram_id": -1000000000456,
                                   "type": "supergroup", "title": "Original"}], details)
        configure({"keywords": "first\nsecond"}, self.db)
        engine_config("wikimedia", True, 100, None, False, False, self.db)
        control("running", self.db)
        tick(self.db, self.catalog, urls=lambda *args: ["https://t.me/second_alias"])
        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE pending SET run_id=9")
        apply_checks(self.db, self.catalog, 9, {"second_alias": {
            "username": "first_alias", "telegram_id": -1000000000456, "kind": "supergroup", "title": "Changed",
        }}, {"second_alias": {"outcome": "open", "reason": "telegram_public_text_allowed"}})
        self.assertEqual(statistics(self.catalog)["unique"], 1)
        record = lookup_usernames(self.catalog, ["first_alias"])["first_alias"]
        self.assertEqual(record["title"], "Original")
        self.assertEqual({origin["source"] for origin in record["origins"]}, {"tgsonar", "web-wikimedia"})
        self.assertEqual(diagnostics(self.db, history(self.db)[0]["id"])["items"][0]["reason"],
                         "telegram_id_or_username_already_in_catalog")
        tick(self.db, self.catalog, urls=lambda *args: ["https://t.me/second_alias"])
        self.assertEqual(pending(self.db), [])
        self.assertEqual(diagnostics(self.db, history(self.db)[0]["id"])["items"][0]["reason"],
                         "recent_telegram_verification")
        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE web_identity SET checked_at=?", ((now() - timedelta(days=8)).isoformat(),))
        with closing(connect(self.db)) as db:
            self.assertIsNone(recent_verdict(db, "second_alias", now()))

    def test_existing_queue_compaction_keeps_assigned_candidate_and_audit(self):
        with closing(connect(self.db)) as db, db:
            db.execute("DROP INDEX pending_username")
            db.executemany("INSERT INTO pending VALUES(?,?,?)",
                           ((1, "SAME_chat", None), (2, "same_chat", 9), (3, "unique_chat", None)))
        init(self.db)
        with closing(connect(self.db)) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM pending ORDER BY request_id")],
                             [(2, "same_chat", 9), (3, "unique_chat", None)])
        self.assertEqual(diagnostics(self.db, 1)["items"][0]["reason"], "already_queued")

    def test_key_management_does_not_return_secret(self):
        app = FastAPI()
        app.include_router(router(self.db))
        client = TestClient(app)
        base = "/api/group-search/web"
        secret = "synthetic-key-Test01"
        request = {"enabled": True, "cap": 10, "key": secret}
        self.assertEqual(client.post(base + "/control/start").status_code, 409)
        self.assertEqual(client.put(base + "/engine/tavily", json=request).status_code, 422)
        request["free_account"] = True
        with patch("parser_web_search.protect", return_value=b"ciphertext") as encryption:
            self.assertEqual(client.put(base + "/engine/tavily", json=request).status_code, 200)
            encryption.assert_called_once_with(secret.encode())
        self.assertNotIn(secret, client.get(base + "/settings").text)
        self.assertEqual(client.put(base + "/engine/tavily", json={"enabled": False, "cap": 10, "remove": True}).status_code, 200)
        self.assertFalse(next(row for row in status(self.db)["engines"] if row["id"] == "tavily")["has_key"])
