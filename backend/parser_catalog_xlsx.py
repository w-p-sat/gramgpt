"""Read XLSX rows incrementally, with shared strings indexed on disk."""

import posixpath
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZipFile

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
LINK = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def elements(package, name, tag):
    with package.open(name) as stream:
        stack = []
        for event, node in ET.iterparse(stream, ("start", "end")):
            if event == "start":
                stack.append(node)
                continue
            if node.tag == MAIN + tag:
                yield node
                if len(stack) > 1:
                    stack[-2].remove(node)
            stack.pop()


def text(node):
    return "".join(item.text or "" for item in node.iter(MAIN + "t"))


def column(cell):
    result = 0
    for character in cell.get("r", ""):
        if not "A" <= character <= "Z":
            break
        result = 26 * result + ord(character) - ord("A") + 1
    return result


def cells(row, db):
    previous = 0
    for cell in row.findall(MAIN + "c"):
        index = column(cell) or previous + 1
        previous = index
        kind = cell.get("t")
        value = cell.findtext(MAIN + "v")
        if kind == "s" and value is not None:
            record = db.execute("SELECT value FROM strings WHERE id=?", (int(value),)).fetchone()
            value = record[0] if record else None
        elif kind == "inlineStr":
            value = text(cell)
        yield index, value


def xlsx_rows(path):
    with TemporaryDirectory(dir=path.parent) as directory, ZipFile(path) as package:
        with closing(sqlite3.connect(Path(directory) / "strings.sqlite")) as db:
            db.execute("CREATE TABLE strings (id INTEGER PRIMARY KEY, value TEXT)")
            try:
                package.getinfo("xl/sharedStrings.xml")
            except KeyError:
                pass
            else:
                db.executemany("INSERT INTO strings VALUES (?, ?)", (
                    (index, text(node))
                    for index, node in enumerate(elements(package, "xl/sharedStrings.xml", "si"))
                ))
            with package.open("xl/_rels/workbook.xml.rels") as stream:
                relations = {node.get("Id"): node.get("Target") for node in ET.parse(stream).getroot()
                             if node.get("Type", "").endswith("/worksheet") and node.get("TargetMode") != "External"}
            for sheet in elements(package, "xl/workbook.xml", "sheet"):
                target = relations.get(sheet.get(LINK))
                if not target:
                    continue
                filename = target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/" + target)
                rows = elements(package, filename, "row")
                try:
                    headers = {key: value for key, value in cells(next(rows), db) if value}
                except StopIteration:
                    continue
                for row in rows:
                    yield {headers[key]: value for key, value in cells(row, db) if key in headers}
