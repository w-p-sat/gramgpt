import json
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
from unittest.mock import patch

from pyarrow import table
from pyarrow.parquet import write_table

from group_catalog_filters import FLAGS, CatalogQuery, filter_catalog
from parser_catalog import TGSONAR, import_rows, search, source_details, statistics
from parser_catalog_sources import import_local, refresh_tgsonar


class ParserCatalogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "catalog.db"
        self.source = source_details("fixture", "https://example.org/groups", "CC0-1.0", "Тестове джерело")

    def test_formats_filters_identity_and_provenance(self):
        csv = self.root / "groups.csv"
        csv.write_text("username;type;title;language;country;topic;members\n"
                       "example_one;supergroup;Новые вакансии;ru;Польща;Робота;123\n", encoding="utf-8-sig")
        import_local(self.db, csv, self.source)
        txt = self.root / "groups.txt"
        txt.write_text("https://t.me/Example_One\nhttps://t.me/+privateInvite\n", encoding="utf-8")
        self.assertEqual(import_local(self.db, txt, self.source)["skipped"], 1)
        file = self.root / "groups.json"
        file.write_text(json.dumps({"items": [
            {"type": "channel", "username": "broadcast_channel"},
            {"type": "group", "username": "example_one", "telegram_id": -55},
            {"type": "group", "username": "example_one", "telegram_id": -56},
        ]}), encoding="utf-8-sig")
        self.assertEqual(import_local(self.db, file, source_details("tgsonar"))["conflicts"], 1)
        group, = search(self.db, "роботою", language="ru", country="Польща", topic="Робота", min_members=120)
        self.assertEqual((group["username"], group["telegram_id"], len(group["origins"])), ("example_one", -55, 2))
        self.assertEqual(statistics(self.db)["russian"], 1)

    def test_failed_import_rolls_back(self):
        def broken():
            yield {"type": "group", "username": "rollback_test"}
            raise ValueError("bad row")

        with self.assertRaises(ValueError):
            import_rows(self.db, broken(), self.source)
        self.assertEqual(statistics(self.db)["unique"], 0)

    def test_refresh_requires_license_and_preserves_attribution(self):
        class Response(BytesIO):
            def geturl(self):
                return TGSONAR

        payload = {"items": [{"type": "chat", "username": "licensed_chat", "measured_at": "2026-11-29T00:00:00Z"}]}
        for license in ("CC BY-NC 4.0", "CC BY 4.0"):
            response = Response(json.dumps({**payload, "license": license}).encode())
            with patch("parser_catalog_sources.urlopen", return_value=response):
                if license == "CC BY 4.0":
                    self.assertEqual(refresh_tgsonar(self.db)["new"], 1)
                else:
                    with self.assertRaises(ValueError):
                        refresh_tgsonar(self.db)
                    self.assertEqual(statistics(self.db)["unique"], 0)
        origin, = search(self.db)[0]["origins"]
        self.assertEqual((origin["license"], origin["attribution"], origin["observed_at"]),
                         ("CC-BY-4.0", "tgsonar.com", "2026-11-29T00:00:00Z"))

    def test_xlsx_shared_strings_and_sparse_columns(self):
        main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        file = self.root / "groups.xlsx"
        with ZipFile(file, "w") as package:
            package.writestr("xl/workbook.xml", f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
                             '<sheet r:id="rId1"/></sheets></workbook>')
            package.writestr("xl/_rels/workbook.xml.rels",
                             '<Relationships><Relationship Id="rId1" Type="x/worksheet" '
                             'Target="worksheets/sheet1.xml"/></Relationships>')
            package.writestr("xl/sharedStrings.xml", f'<sst xmlns="{main}"><si><t>username</t></si>'
                             '<si><t>xlsx_chat</t></si></sst>')
            package.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{main}"><sheetData>'
                             '<row><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>type</t></is></c></row>'
                             '<row><c r="A2" t="s"><v>1</v></c><c r="C2" t="inlineStr"><is><t>chat</t></is></c></row>'
                             '</sheetData></worksheet>')
        self.assertEqual(import_local(self.db, file, self.source)["new"], 1)
        self.assertEqual(search(self.db, "@xlsx_chat")[0]["username"], "xlsx_chat")

    def test_teragram_joins_confident_language_by_internal_id(self):
        chats = self.root / "chats.parquet"
        write_table(table({"id": [1], "telegram_id": [44], "name": ["group_fixture"],
                           "type": ["ChatType.SUPERGROUP"]}), chats)
        languages = self.root / "chat_language.parquet"
        write_table(table({"chat_id": [1, 1], "lang": ["en", "ru"], "score": [0.1, 0.95]}), languages)
        import_local(self.db, chats, source_details("teragram"), languages)
        group, = search(self.db, language="ru")
        self.assertEqual(group["telegram_id"], -1000000000044)


class CatalogSearchTests(unittest.TestCase):
    def test_search_accepts_name_username_and_link(self):
        base = {**dict.fromkeys(FLAGS, True), "category": "confirmed", "public_access": True, "reason": None,
                "description": "", "topic": None, "country": None, "language": None, "sources": [], "city_names": [],
                "target_topics": {}, "members": None, "first_seen_at": None, "checked_at": None}
        rows = [{**base, "key": "1", "title": "Робота в Польщі", "username": "praca_pl"},
                {**base, "key": "2", "title": "Сад", "username": "garden"}]
        for text, expected in (("", ["praca_pl", "garden"]), ("  робота в ", ["praca_pl"]), ("@Garden", ["garden"]),
                               ("https://t.me/praca_pl/", ["praca_pl"]), ("t.me/gard", ["garden"]), ("немає", [])):
            found, counts, _ = filter_catalog(rows, CatalogQuery(filters={"search": text}))
            self.assertEqual(sorted(row["username"] for row in found), sorted(expected), text)
            self.assertEqual(counts.get("confirmed", 0), len(expected))
