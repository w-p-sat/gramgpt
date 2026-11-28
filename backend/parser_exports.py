import csv
import io
import json
import re
from tempfile import TemporaryFile
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile

from starlette.responses import StreamingResponse

FIELDS = ("chat_id", "message_id", "published_at", "edited_at", "imported_at", "kind", "content", "ai_status")
XML_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
MEDIA_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def spreadsheet_text(value):
    text = "" if value is None else str(value)
    if isinstance(value, int):
        return text
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def csv_line(values):
    buffer = io.StringIO(newline="")
    csv.writer(buffer).writerow([spreadsheet_text(value) for value in values])
    return buffer.getvalue()


def xlsx_row(values):
    cells = []
    for value in values:
        value = escape(XML_CONTROLS.sub("", spreadsheet_text(value)))
        cells.append(f'<c t="inlineStr"><is><t xml:space="preserve">{value}</t></is></c>')
    return ("<row>" + "".join(cells) + "</row>").encode("utf-8")


async def stream_xlsx(rows, fields=FIELDS, *, sheet_name="Parsers"):
    with TemporaryFile() as output:
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>""")
            archive.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>""")
            archive.writestr("xl/workbook.xml", f"""<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>
<sheet name={quoteattr(sheet_name)} sheetId="1" r:id="rId1"/></sheets></workbook>""")
            archive.writestr("xl/_rels/workbook.xml.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>""")
            with archive.open("xl/worksheets/sheet1.xml", "w") as sheet:
                sheet.write(b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>')
                sheet.write(xlsx_row(fields))
                async for row in rows:
                    sheet.write(xlsx_row(row[key] for key in fields))
                sheet.write(b"</sheetData></worksheet>")
        output.seek(0)
        while chunk := output.read(64 * 1024):
            yield chunk


async def stream_text(rows, export_format):
    if export_format == "csv":
        yield "\ufeff" + csv_line(FIELDS)
        async for row in rows:
            yield csv_line(row[key] for key in FIELDS)
        return
    yield "["
    separator = ""
    async for row in rows:
        yield separator + json.dumps(row, ensure_ascii=False)
        separator = ","
    yield "]"


def export_response(rows, export_format, run_id):
    stream = stream_xlsx(rows) if export_format == "xlsx" else stream_text(rows, export_format)
    return StreamingResponse(stream, media_type=MEDIA_TYPES[export_format], headers={
        "Content-Disposition": f'attachment; filename="parsers-{run_id}.{export_format}"',
        "Cache-Control": "no-store",
    })
