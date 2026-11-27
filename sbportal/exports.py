import io
import re
import tempfile
from datetime import date, datetime

import openpyxl
from fastapi import UploadFile
from fastapi.responses import StreamingResponse
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def xlsx_response(filename: str, headers: list[str], rows: list[list], sheet: str = "Sheet1") -> StreamingResponse:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet[:31]
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F3A5F")
        c.alignment = Alignment(vertical="center")
    for r in rows:
        ws.append([v if not isinstance(v, (list, tuple)) else ", ".join(map(str, v)) for v in r])
    for i, h in enumerate(headers, 1):
        width = max([len(str(h))] + [min(len(str(r[i - 1] or "")), 60) for r in rows[:300]])
        ws.column_dimensions[get_column_letter(i)].width = max(10, min(width + 2, 62))
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    safe = re.sub(r"[^\w\-. ]", "_", filename)
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe}"'},
    )


def stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d")


async def save_upload_temp(upload: UploadFile) -> str:
    suffix = "." + (upload.filename or "x.xlsx").rsplit(".", 1)[-1].lower()
    if suffix not in (".xlsx", ".xlsm"):
        raise ValueError("Please upload an .xlsx Excel file (old .xls / .csv: open in Excel and 'Save As' .xlsx).")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(await upload.read())
    tmp.close()
    return tmp.name


def d(v):
    if isinstance(v, (date, datetime)):
        return v.strftime("%Y-%m-%d")
    return v
