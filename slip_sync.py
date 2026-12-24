"""อ่านสลิปจาก Google Drive แล้วเขียนผลวิเคราะห์ลง Google Sheet จากนั้นย้ายไฟล์ไปเก็บตามวันที่

โครงสร้างโฟลเดอร์ใน Drive:
    slips/                      <- DRIVE_ROOT_FOLDER_ID
      inbox/                    <- วางสลิปใหม่ที่นี่ (อ่านเฉพาะโฟลเดอร์นี้)
        kbank/  make/  krungsri/   <- โฟลเดอร์ธนาคาร/แอป ชื่ออะไรก็ได้
          slip1.jpg
      2026-12-15/               <- สร้างอัตโนมัติหลังประมวลผล ตามวันที่ของรายการในสลิป
        kbank/
          slip1.jpg
      unknown-date/             <- กรณีอ่านวันที่จากสลิปไม่ได้ (ควรเปิดตรวจ)

ขั้นตอนต่อไฟล์: ดาวน์โหลด -> อ่านด้วย Gemini -> เขียน Sheet -> ย้ายไฟล์ออกจาก inbox
การกันซ้ำ: ใช้ "ชื่อโฟลเดอร์ธนาคาร + ชื่อไฟล์" เทียบกับแถวที่มีอยู่ใน Sheet
(ไฟล์ที่ชื่อซ้ำจะไม่ถูกอ่านซ้ำและไม่ถูกย้าย ปล่อยไว้ใน inbox พร้อมคำเตือน)

ออกแบบให้รันซ้ำได้และไม่เก็บสถานะในเครื่อง จึงนำไปรันเป็น Cloud Run Job ได้

วิธีใช้:
    python slip_sync.py --dry-run --limit 3     # ทดลอง ไม่เขียน Sheet ไม่ย้ายไฟล์
    python slip_sync.py                         # รันจริง
    python slip_sync.py --mode ocr-gemini       # ใช้ Typhoon OCR + Gemini เทียบกัน
"""
import argparse
import json
import logging
import mimetypes
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Optional

import google.auth
from dotenv import load_dotenv
from google.genai import types
from googleapiclient.discovery import build

from analyze import Transaction, analyze_image, analyze_text

log = logging.getLogger("slip_sync")

# ต้องใช้สิทธิ์ drive (เต็ม) เพราะต้องย้ายไฟล์ — แนะนำให้ใช้ service account ที่แชร์เฉพาะโฟลเดอร์ slips
SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]
FOLDER_MIME = "application/vnd.google-apps.folder"
SUPPORTED_MIME = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif", "application/pdf"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
UNKNOWN_DATE = "unknown-date"

META_COLUMNS = ["source_file_id", "source_file_name", "bank_folder", "drive_url", "processed_at", "mode"]
FIELD_COLUMNS = [f for f in Transaction.model_fields if f != "ocr_discrepancies"]
COLUMNS = META_COLUMNS + FIELD_COLUMNS
IDX_ID, IDX_NAME, IDX_BANK = (COLUMNS.index(c) for c in ("source_file_id", "source_file_name", "bank_folder"))
IDX_DATE = COLUMNS.index("date")


@dataclass
class SlipFile:
    id: str
    name: str
    mime: str
    bank_folder: str
    parent_id: str  # โฟลเดอร์ธนาคารใน inbox ที่ไฟล์อยู่ตอนนี้


def dedup_key(bank_folder: str, name: str) -> tuple[str, str]:
    return (bank_folder.strip().casefold(), name.strip().casefold())


# ---------- Google Drive ----------

def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def list_children(drive, parent_id: str) -> Iterator[dict]:
    page_token = None
    while True:
        resp = drive.files().list(
            q=f"'{parent_id}' in parents and trashed = false",
            fields="nextPageToken, files(id, name, mimeType)",
            pageSize=1000,
            pageToken=page_token,
            orderBy="name",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        yield from resp.get("files", [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            return


def find_inbox(drive, root_id: str, inbox_name: str) -> str:
    for c in list_children(drive, root_id):
        if c["mimeType"] == FOLDER_MIME and c["name"].casefold() == inbox_name.casefold():
            return c["id"]
    raise SystemExit(f"ไม่พบโฟลเดอร์ '{inbox_name}' ใต้โฟลเดอร์ slips (สร้างโฟลเดอร์นี้ก่อน)")


def walk_inbox(drive, inbox_id: str) -> Iterator[SlipFile]:
    """inbox / <bank> / ไฟล์สลิป (ชื่อโฟลเดอร์ธนาคารเป็นอะไรก็ได้)"""
    for bank_dir in list_children(drive, inbox_id):
        if bank_dir["mimeType"] != FOLDER_MIME:
            if bank_dir["mimeType"] in SUPPORTED_MIME:
                log.warning("พบไฟล์นอกโฟลเดอร์ธนาคารใน inbox (ข้าม): %s", bank_dir["name"])
            continue
        for f in list_children(drive, bank_dir["id"]):
            if f["mimeType"] in SUPPORTED_MIME:
                yield SlipFile(f["id"], f["name"], f["mimeType"], bank_dir["name"], bank_dir["id"])
            elif f["mimeType"] != FOLDER_MIME:
                log.info("ข้ามไฟล์ชนิดที่ไม่รองรับ: %s/%s (%s)", bank_dir["name"], f["name"], f["mimeType"])


def download(drive, file_id: str) -> bytes:
    return drive.files().get_media(fileId=file_id, supportsAllDrives=True).execute()


def get_or_create_folder(drive, parent_id: str, name: str, cache: dict) -> str:
    key = (parent_id, name.casefold())
    if key in cache:
        return cache[key]
    resp = drive.files().list(
        q=f"'{parent_id}' in parents and trashed = false and mimeType = '{FOLDER_MIME}' and name = '{_esc(name)}'",
        fields="files(id)", pageSize=1, supportsAllDrives=True, includeItemsFromAllDrives=True,
    ).execute()
    files = resp.get("files", [])
    if files:
        folder_id = files[0]["id"]
    else:
        folder_id = drive.files().create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
            fields="id", supportsAllDrives=True,
        ).execute()["id"]
    cache[key] = folder_id
    return folder_id


def archive_date(value: Optional[str]) -> str:
    """ชื่อโฟลเดอร์วันที่จากค่า date ที่ Gemini อ่านได้ ถ้าไม่ใช่วันที่จริงให้ใช้ unknown-date"""
    if value and DATE_RE.match(value):
        try:
            datetime.strptime(value, "%Y-%m-%d")
            return value
        except ValueError:
            pass
    return UNKNOWN_DATE


def move_to_archive(drive, f: SlipFile, root_id: str, date_name: str, cache: dict) -> None:
    date_id = get_or_create_folder(drive, root_id, date_name, cache)
    bank_id = get_or_create_folder(drive, date_id, f.bank_folder, cache)
    drive.files().update(
        fileId=f.id, addParents=bank_id, removeParents=f.parent_id,
        fields="id", supportsAllDrives=True,
    ).execute()


# ---------- อ่านสลิป ----------

def read_slip(data: bytes, mime: str, mode: str, gemini_model: Optional[str]) -> list[Transaction]:
    part = types.Part.from_bytes(data=data, mime_type=mime)
    if mode == "gemini-only":
        return analyze_image(part, model=gemini_model)

    from ocr_api import extract_text  # โหมด OCR เท่านั้นที่ต้องใช้ TYPHOON_API_KEY

    api_key = os.getenv("TYPHOON_API_KEY")
    if not api_key:
        raise RuntimeError("โหมด ocr-gemini ต้องตั้ง TYPHOON_API_KEY")
    suffix = mimetypes.guess_extension(mime) or ""
    with tempfile.NamedTemporaryFile(suffix=suffix) as tmp:
        tmp.write(data)
        tmp.flush()
        pages = extract_text(tmp.name, api_key=api_key, task_type="default")
    markdown = "\n\n".join(t for _, t in pages)
    return analyze_text(markdown, model=gemini_model, image_path=part)


# ---------- Google Sheets ----------

def _q(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def _col_letter(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def ensure_header(sheets, sheet_id: str, tab: str) -> None:
    resp = sheets.spreadsheets().values().get(spreadsheetId=sheet_id, range=f"{_q(tab)}!1:1").execute()
    existing = (resp.get("values") or [[]])[0]
    if not existing:
        sheets.spreadsheets().values().update(
            spreadsheetId=sheet_id, range=f"{_q(tab)}!A1",
            valueInputOption="RAW", body={"values": [COLUMNS]},
        ).execute()
        log.info("สร้างแถวหัวตารางแล้ว")
    elif existing[: len(COLUMNS)] != COLUMNS:
        raise SystemExit(
            f"หัวตารางในแท็บ '{tab}' ไม่ตรงกับที่โปรแกรมคาดไว้ — กันเขียนข้อมูลผิดคอลัมน์\n"
            f"ที่คาดไว้: {COLUMNS}\nที่พบ: {existing}"
        )


def load_known(sheets, sheet_id: str, tab: str) -> dict:
    """คืน {(bank, ชื่อไฟล์): (file_id, date)} จากแถวที่มีอยู่แล้วใน Sheet"""
    resp = sheets.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=f"{_q(tab)}!A2:{_col_letter(len(COLUMNS))}").execute()
    known = {}
    for row in resp.get("values", []):
        row = row + [""] * (len(COLUMNS) - len(row))
        if row[IDX_NAME]:
            known.setdefault(dedup_key(row[IDX_BANK], row[IDX_NAME]), (row[IDX_ID], row[IDX_DATE]))
    return known


def build_rows(f: SlipFile, transactions: list[Transaction], mode: str) -> list[list]:
    meta = {
        "source_file_id": f.id,
        "source_file_name": f.name,
        "bank_folder": f.bank_folder,
        "drive_url": f"https://drive.google.com/file/d/{f.id}/view",
        "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": mode,
    }
    if not transactions:  # เขียนแถวเปล่าไว้ เพื่อให้ชื่อไฟล์นี้ถูกบันทึกและไม่ถูกอ่านซ้ำ
        return [[meta.get(c, "") if c != "verification_comment" else "ไม่พบรายการในไฟล์" for c in COLUMNS]]
    rows = []
    for t in transactions:
        values = {**meta, **t.model_dump(mode="json")}
        rows.append(["" if values.get(c) is None else values[c] for c in COLUMNS])
    return rows


def append_rows(sheets, sheet_id: str, tab: str, rows: list[list]) -> None:
    # RAW: เก็บเลขบัญชี/รหัสที่ขึ้นต้นด้วย 0 เป็นข้อความ และไม่ตีความข้อความจาก OCR เป็นสูตร
    # ไม่ใช้ values().append: API เดาตำแหน่ง "ตาราง" เอง ถ้าเดาพลาดจะแทรกแถวที่ row 1 แล้วดัน header ลงมา
    # แต่คำนวณแถวถัดไปเอง (คอลัมน์ A = source_file_id มีค่าทุกแถว) แล้วเขียนลง range ที่ระบุชัดเจน
    last_col = _col_letter(len(COLUMNS))
    resp = sheets.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=f"{_q(tab)}!A:A").execute()
    col_a = resp.get("values", [])
    if not col_a or not col_a[0] or col_a[0][0] != COLUMNS[0]:
        raise SystemExit(f"แถวแรกของแท็บ '{tab}' ไม่ใช่หัวตาราง — หยุดเขียนเพื่อไม่ให้ข้อมูลผิดตำแหน่ง")
    start = len(col_a) + 1
    sheets.spreadsheets().values().update(
        spreadsheetId=sheet_id, range=f"{_q(tab)}!A{start}:{last_col}{start + len(rows) - 1}",
        valueInputOption="RAW", body={"values": rows},
    ).execute()


# ---------- credentials ----------

def user_credentials(client_secret_file: str):
    """รันในเครื่องโดยยังไม่มี service account: ล็อกอินด้วยบัญชี Google ของตัวเอง (เปิดเบราว์เซอร์ครั้งแรก)
    แล้วเก็บ token ไว้ในไฟล์เพื่อใช้ครั้งต่อไป"""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    token_path = os.getenv("OAUTH_TOKEN_FILE", "token.json")
    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None  # refresh token หมดอายุ/ถูกเพิกถอน -> ล็อกอินใหม่
        if not creds or not creds.valid:
            creds = InstalledAppFlow.from_client_secrets_file(client_secret_file, SCOPES).run_local_server(port=0)
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # token เป็นความลับ
        with os.fdopen(fd, "w") as f:
            f.write(creds.to_json())
    return creds


def get_credentials():
    client_secret_file = os.getenv("OAUTH_CLIENT_SECRET_FILE")
    if client_secret_file:  # โหมดทดลองในเครื่อง
        return user_credentials(client_secret_file)
    creds, _ = google.auth.default(scopes=SCOPES)
    target = os.getenv("IMPERSONATE_SERVICE_ACCOUNT")
    if target:  # ทางเลือกสำรองบน Cloud Run ถ้า token ของ runtime ไม่มี scope ของ Drive/Sheets
        from google.auth import impersonated_credentials
        creds = impersonated_credentials.Credentials(
            source_credentials=creds, target_principal=target, target_scopes=SCOPES)
    return creds


# ---------- main ----------

def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Sync Google Drive slips -> Google Sheet")
    parser.add_argument("--root-folder-id", default=os.getenv("DRIVE_ROOT_FOLDER_ID"),
                        help="ID ของโฟลเดอร์ slips (หรือ env DRIVE_ROOT_FOLDER_ID)")
    parser.add_argument("--inbox-name", default=os.getenv("INBOX_FOLDER_NAME", "inbox"),
                        help="ชื่อโฟลเดอร์รับสลิปใหม่ใต้ slips (ค่าเริ่มต้น inbox)")
    parser.add_argument("--sheet-id", default=os.getenv("SHEET_ID"), help="ID ของ Google Sheet (หรือ env SHEET_ID)")
    parser.add_argument("--sheet-tab", default=os.getenv("SHEET_TAB", "Sheet1"), help="ชื่อแท็บ (ค่าเริ่มต้น Sheet1)")
    parser.add_argument("--mode", choices=["gemini-only", "ocr-gemini"],
                        default=os.getenv("SLIP_MODE", "gemini-only"),
                        help="gemini-only = Gemini อ่านรูปตรงๆ, ocr-gemini = Typhoon OCR + Gemini เทียบกัน")
    parser.add_argument("--gemini-model", help="ชื่อโมเดล Gemini (ค่าเริ่มต้นจาก GEMINI_MODEL)")
    parser.add_argument("--limit", type=int, help="ประมวลผลไม่เกิน N ไฟล์ในการรันนี้")
    parser.add_argument("--dry-run", action="store_true",
                        help="ไม่เขียน Sheet ไม่ย้ายไฟล์ แต่พิมพ์แถวที่จะเขียน (ยังเรียก Gemini จริง)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    if not args.root_folder_id or not args.sheet_id:
        parser.error("ต้องระบุ --root-folder-id และ --sheet-id (หรือ env DRIVE_ROOT_FOLDER_ID / SHEET_ID)")

    creds = get_credentials()
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)

    if not args.dry_run:
        ensure_header(sheets, args.sheet_id, args.sheet_tab)
    known = load_known(sheets, args.sheet_id, args.sheet_tab)
    log.info("มีชื่อไฟล์ที่บันทึกใน Sheet แล้ว %d รายการ", len(known))

    inbox_id = find_inbox(drive, args.root_folder_id, args.inbox_name)
    folder_cache: dict = {}
    processed = failed = duplicates = recovered = 0

    for f in walk_inbox(drive, inbox_id):
        key = dedup_key(f.bank_folder, f.name)
        where = f"{f.bank_folder}/{f.name}"  # ไม่ใส่ข้อมูลในสลิปลง log เพราะมีชื่อและเลขบัญชี
        try:
            if key in known:
                recorded_id, recorded_date = known[key]
                if recorded_id == f.id:
                    # เคยอ่านและเขียน Sheet แล้ว แต่ย้ายไฟล์ไม่สำเร็จ -> ย้ายใหม่ ไม่อ่านซ้ำ
                    if args.dry_run:
                        log.info("(dry-run) จะย้ายไฟล์ที่ค้างอยู่ใน inbox: %s", where)
                    else:
                        move_to_archive(drive, f, args.root_folder_id, archive_date(recorded_date), folder_cache)
                        log.info("ย้ายไฟล์ที่ค้างอยู่ใน inbox แล้ว: %s", where)
                    recovered += 1
                else:
                    log.warning("ชื่อไฟล์ซ้ำกับที่เคยประมวลผลแล้ว (ข้าม ไม่ย้าย): %s", where)
                    duplicates += 1
                continue

            if args.limit is not None and processed >= args.limit:
                break

            log.info("กำลังประมวลผล %s", where)
            transactions = read_slip(download(drive, f.id), f.mime, args.mode, args.gemini_model)
            rows = build_rows(f, transactions, args.mode)
            date_name = archive_date(rows[0][IDX_DATE] or None)  # วันที่ของรายการแรกในไฟล์

            if args.dry_run:
                print(json.dumps([dict(zip(COLUMNS, r)) for r in rows], ensure_ascii=False, indent=2))
                log.info("(dry-run) จะย้ายไปที่ %s/%s", date_name, f.bank_folder)
            else:
                append_rows(sheets, args.sheet_id, args.sheet_tab, rows)
                known[key] = (f.id, rows[0][IDX_DATE])  # กันไฟล์ชื่อซ้ำในรอบเดียวกัน
                try:
                    move_to_archive(drive, f, args.root_folder_id, date_name, folder_cache)
                except Exception:
                    log.exception("เขียน Sheet แล้วแต่ย้ายไฟล์ไม่สำเร็จ (รอบหน้าจะลองย้ายใหม่): %s", where)
                    failed += 1
            processed += 1
        except Exception:
            failed += 1
            log.exception("ประมวลผลไม่สำเร็จ: %s", where)

    log.info("เสร็จ: ประมวลผล %d, ย้ายไฟล์ที่ค้าง %d, ชื่อซ้ำ(ข้าม) %d, ล้มเหลว %d",
             processed, recovered, duplicates, failed)
    return 1 if failed else 0  # Cloud Run Job จะรายงานว่าล้มเหลวถ้ามีไฟล์ที่พลาด


if __name__ == "__main__":
    sys.exit(main())
