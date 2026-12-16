"""ส่งข้อมูลให้ Gemini บน Google AI Studio / Vertex AI เพื่อดึงรายการเงินเป็น JSON และจัดหมวดหมู่

โหมดแนบรูป (ค่าเริ่มต้นของ --analyze) ทำงาน 3 ขั้น:
  1) ให้ Gemini สกัด JSON จาก "ข้อความ OCR" อย่างเดียว
  2) ให้ Gemini สกัด JSON จาก "รูปต้นฉบับ" อย่างเดียว (ไม่เห็นข้อความ OCR) — 2 ขั้นนี้รันพร้อมกัน
  3) โค้ดเทียบ JSON สองชุดทีละฟิลด์ แล้วสร้างคอมเมนต์จากความต่างที่พบจริง
ค่าที่ใช้เป็นผลลัพธ์สุดท้ายมาจากชุดที่อ่านจากรูป
"""
import mimetypes
import os
import re
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from typing import Any, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field


class Category(str, Enum):
    food = "อาหารและเครื่องดื่ม"
    transport = "เดินทาง/ขนส่ง"
    utilities = "ค่าสาธารณูปโภค/โทรศัพท์/อินเทอร์เน็ต"
    shopping = "ช้อปปิ้ง"
    health = "สุขภาพ/การแพทย์"
    entertainment = "บันเทิง/สันทนาการ"
    education = "การศึกษา"
    housing = "ที่พัก/ค่าเช่า/ผ่อนชำระ"
    investment = "ลงทุน/ออม"
    personal_transfer = "โอนให้บุคคล"
    other = "อื่นๆ"


class ExtractedTransaction(BaseModel):
    """โครงสร้างที่ให้ Gemini สกัด (ใช้เป็น response_schema)"""
    transaction_id: Optional[str] = Field(None, description="เฉพาะตัวโค้ดของเลขที่รายการ/เลขอ้างอิง ไม่รวมป้ายกำกับ เช่น 202612161234ABC")
    date: Optional[str] = Field(None, description="วันที่ทำรายการ รูปแบบ YYYY-MM-DD (ค.ศ.)")
    time: Optional[str] = Field(None, description="เวลา 24 ชม. รูปแบบ HH:MM หรือ HH:MM:SS ตามที่สลิปแสดง (ไม่มีวินาทีบนสลิปห้ามเติมเอง)")
    payer_name: Optional[str] = Field(None, description="ชื่อผู้จ่าย/ผู้โอน")
    payer_account: Optional[str] = Field(None, description="เลขบัญชีต้นทาง ตามที่ปรากฏ (อาจถูกปิดบางส่วน)")
    payer_bank: Optional[str] = Field(None, description="ชื่อธนาคาร/ผู้ให้บริการของผู้จ่าย ถ้ามี (เช่น ธ.กสิกรไทย)")
    recipient_name: Optional[str] = Field(None, description="ชื่อผู้รับ/ร้านค้า")
    recipient_account: Optional[str] = Field(None, description="เลขบัญชีปลายทาง ตามที่ปรากฏ")
    recipient_bank: Optional[str] = Field(None, description="ชื่อธนาคารของผู้รับ ถ้ามี (เช่น กสิกรไทย, ไทยพาณิชย์)")
    merchant_id: Optional[str] = Field(None, description="เฉพาะตัวโค้ด Merchant ID ไม่รวมป้ายกำกับ ถ้ามี")
    reference_1: Optional[str] = Field(None, description="เฉพาะตัวโค้ดของ Reference 1 ไม่รวมป้ายกำกับ ถ้ามี")
    reference_2: Optional[str] = Field(None, description="เฉพาะตัวโค้ดของ Reference 2 ไม่รวมป้ายกำกับ ถ้ามี")
    amount: Optional[float] = Field(None, description="จำนวนเงิน เป็นตัวเลข ไม่มีคอมมา")
    fee: Optional[float] = Field(None, description="ค่าธรรมเนียม (Fee) เป็นตัวเลข ถ้าระบุว่า ฟรี/Free ให้เป็น 0 ถ้าไม่ปรากฏให้เป็น null")
    currency: str = Field("THB", description="สกุลเงิน")
    category: Category = Field(Category.other, description="หมวดหมู่ของรายจ่าย")
    category_reason: Optional[str] = Field(None, description="เหตุผลสั้นๆ ที่เลือกหมวดนี้")
    memo: Optional[str] = Field(None, description="บันทึกช่วยจำที่ผู้โอนพิมพ์ ถ้ามี")


class Discrepancy(BaseModel):
    field: str = Field(description="ชื่อฟิลด์ที่ต่างกัน")
    ocr_value: Optional[str] = Field(None, description="ค่าจาก JSON ที่สกัดจากข้อความ OCR (null = ไม่พบ)")
    image_value: Optional[str] = Field(None, description="ค่าจาก JSON ที่สกัดจากรูป (null = ไม่พบ)")


class Transaction(ExtractedTransaction):
    """ผลลัพธ์สุดท้าย = ฟิลด์ที่สกัดได้ + ผลการเทียบ (สร้างด้วยโค้ด ไม่ได้ให้ Gemini กรอก)"""
    ocr_discrepancies: list[Discrepancy] = Field(default_factory=list)
    verification_comment: Optional[str] = None


FIELD_RULES = """- ดึงเฉพาะข้อมูลที่ปรากฏจริง ห้ามเดา ถ้าไม่มีให้ใส่ null
- เอกสารหนึ่งหน้าอาจมีหลายรายการ ให้คืนเป็นลิสต์ รายการละหนึ่ง object เรียงตามลำดับที่ปรากฏ
- วันที่ถ้าเป็นปี พ.ศ. ให้แปลงเป็น ค.ศ. (ลบ 543) และเดือนไทยเป็นตัวเลข ปี พ.ศ. แบบย่อ 2 หลัก (เช่น "69") คือ 2569 ซึ่งเท่ากับ ค.ศ. 2026
- เวลาให้ตามที่สลิปแสดง ถ้าไม่มีวินาทีให้ใช้รูปแบบ HH:MM ห้ามเติมวินาทีเอง
- เลขบัญชีให้คงรูปแบบตามที่ปรากฏ รวมถึงตัวอักษร x หรือ * ที่ปิดไว้
- จำนวนเงินเป็นตัวเลขล้วน ไม่ใส่คอมมาหรือสัญลักษณ์สกุลเงิน
- transaction_id คือเลขที่รายการ/เลขอ้างอิงหลักของสลิป (เช่น "รหัสอ้างอิง", "เลขที่รายการ", "Transaction ID", "Ref") ให้ใส่เฉพาะตัวโค้ดเท่านั้น ห้ามรวมป้ายกำกับหรือคำนำหน้า (เช่น "รหัสอ้างอิง:", "Ref:", "เลขที่รายการ") คงตัวอักษรและตัวเลขตามที่ปรากฏ ห้ามเดา
- โครงสร้างสลิปโอนเงิน (เช่น K PLUS, MAKE by KBank): มีสองบล็อกคั่นด้วยลูกศร (↓) บล็อกบน (ก่อนลูกศร) คือ "ผู้จ่าย" บล็อกล่าง (หลังลูกศร) คือ "ผู้รับ" ชื่อธนาคาร (เช่น "ธ.กสิกรไทย") และโลโก้ธนาคารที่อยู่ในบล็อกบนเป็นของผู้จ่าย ให้ใส่ใน payer_bank
- ข้อความหรือโลโก้ที่เป็นแบรนด์ของแอป/ผู้ออกสลิป (เช่น "K+", "MAKE by KBank", "by K Bank" ที่หัวหรือท้ายสลิป) ไม่ใช่ธนาคารของผู้รับและไม่ใช่ข้อมูลรายการ
- recipient_bank ใส่เฉพาะเมื่อมีชื่อธนาคารเขียนไว้ในบล็อกผู้รับ (หลังลูกศร) เท่านั้น ถ้าสลิปไม่ได้ระบุธนาคารของผู้รับ ให้เป็น null ห้ามเดา ห้ามอนุมานจากเลขบัญชี จากแบรนด์แอป หรือจากธนาคารของผู้จ่าย
- merchant_id คือรหัสร้านค้า (Merchant ID / MID / รหัสร้านค้า) ใส่เฉพาะตัวโค้ด ไม่รวมป้ายกำกับ ถ้าไม่ปรากฏให้เป็น null
- reference_1 และ reference_2 คือค่าที่ป้ายกำกับระบุว่า "Reference 1" / "Ref 1" / "อ้างอิง 1" และ "Reference 2" / "Ref 2" / "อ้างอิง 2" (มักพบในบิล/QR payment) ใส่เฉพาะตัวโค้ด ไม่รวมป้ายกำกับ ถ้าไม่ปรากฏให้เป็น null ต้องมีป้ายกำกับ Reference/Ref เขียนกำกับไว้ชัดเจนเท่านั้น บรรทัดตัวเลข/รหัสที่ไม่มีป้ายกำกับ (เช่น บรรทัดที่ซ้ำกับเลขบัญชีใต้ชื่อผู้รับ) ห้ามนำมาใส่ และห้ามนำไปปนกับ transaction_id
- fee คือค่าธรรมเนียม (ค่าธรรมเนียม / Fee) เป็นตัวเลขล้วน ถ้าสลิประบุว่า "ฟรี" หรือ "Free" ให้เป็น 0 ถ้าไม่ปรากฏเลยให้เป็น null และห้ามรวมเข้ากับ amount
- memo ใช้เก็บบันทึกช่วยจำที่ผู้โอนพิมพ์เท่านั้น ไม่ใช่เลขอ้างอิง
- เลือก category จากรายการที่กำหนด โดยดูจากชื่อผู้รับ/ร้านค้าและบริบท
"""

TEXT_PROMPT = (
    "คุณเป็นผู้ช่วยดึงข้อมูลรายการเงินจากข้อความที่ได้จาก OCR ของสลิปโอนเงิน/ใบเสร็จ/statement\n"
    "ข้อความ OCR อาจผิดพลาดหรือมีคำที่ไม่ได้อยู่ในเอกสารจริง ให้ดึงตามที่เห็นในข้อความ\n"
    "กติกา:\n" + FIELD_RULES
)

IMAGE_PROMPT = (
    "คุณเป็นผู้ช่วยดึงข้อมูลรายการเงินจากรูปภาพ/PDF ของสลิปโอนเงิน/ใบเสร็จ/statement\n"
    "ให้อ่านจากเอกสารที่แนบมาโดยตรงเท่านั้น\n"
    "กติกา:\n" + FIELD_RULES
)


def _load_document_part(path) -> types.Part:
    """รับพาธไฟล์ หรือ types.Part ที่เตรียมไว้แล้ว (เช่น ไฟล์ที่ดาวน์โหลดจาก Google Drive)"""
    if isinstance(path, types.Part):
        return path
    mime, _ = mimetypes.guess_type(path)
    if mime is None:
        raise ValueError(f"ไม่รู้จักชนิดไฟล์: {path}")
    with open(path, "rb") as f:
        return types.Part.from_bytes(data=f.read(), mime_type=mime)


def get_client() -> genai.Client:
    # วิธีที่ 1: Google AI Studio (API key) — ตั้งค่าง่ายที่สุด
    api_key = os.getenv("GEMINI_API_KEY")
    if api_key:
        return genai.Client(api_key=api_key)

    # วิธีที่ 2: Vertex AI บน Google Cloud
    project = os.getenv("GOOGLE_CLOUD_PROJECT")
    if not project:
        raise RuntimeError("ตั้งค่า GEMINI_API_KEY (AI Studio) หรือ GOOGLE_CLOUD_PROJECT (Vertex AI) ใน .env")
    # ใช้ Application Default Credentials: gcloud auth application-default login
    return genai.Client(
        vertexai=True,
        project=project,
        location=os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1"),
    )


def _extract(client: genai.Client, model: str, system: str, contents: list) -> list[ExtractedTransaction]:
    response = client.models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_schema=list[ExtractedTransaction],
            temperature=0,
        ),
    )
    items = response.parsed or []
    for t in items:
        t.transaction_id = _clean_code(t.transaction_id)
        t.merchant_id = _clean_code(t.merchant_id)
        t.reference_1 = _clean_code(t.reference_1)
        t.reference_2 = _clean_code(t.reference_2)
    return items


def analyze_text(
    ocr_markdown: str,
    model: Optional[str] = None,
    image_path: Optional[str] = None,
) -> list[Transaction]:
    """ถ้าระบุ image_path จะสกัด JSON 2 ชุด (จากข้อความ OCR / จากรูป) แล้วเทียบกัน"""
    model = model or os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = get_client()  # ต้องเก็บไว้ในตัวแปร ไม่งั้น client ถูก GC แล้วปิดการเชื่อมต่อ
    text_contents = [f"ข้อความจาก OCR:\n\n{ocr_markdown}"]

    if not image_path:
        items = _extract(client, model, TEXT_PROMPT, text_contents)
        return [Transaction(**t.model_dump()) for t in items]

    image_contents = [_load_document_part(image_path), "อ่านเอกสารนี้แล้วดึงข้อมูลรายการเงินทั้งหมด"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_text = pool.submit(_extract, client, model, TEXT_PROMPT, text_contents)
        f_image = pool.submit(_extract, client, model, IMAGE_PROMPT, image_contents)
        from_text, from_image = f_text.result(), f_image.result()
    return compare_extractions(from_text, from_image)


def analyze_image(image_path: str, model: Optional[str] = None) -> list[Transaction]:
    """โหมด Gemini อย่างเดียว: อ่านจากรูป/PDF โดยตรง ไม่ผ่าน OCR และไม่มีการเทียบ"""
    model = model or os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = get_client()
    contents = [_load_document_part(image_path), "อ่านเอกสารนี้แล้วดึงข้อมูลรายการเงินทั้งหมด"]
    items = _extract(client, model, IMAGE_PROMPT, contents)
    return [Transaction(**t.model_dump()) for t in items]


# ---------- เทียบ JSON สองชุด ----------

# ฟิลด์ที่เทียบกัน (ไม่รวม category/category_reason เพราะเป็นดุลยพินิจของโมเดล ไม่ใช่ข้อมูลที่อ่านจากเอกสาร)
COMPARE_FIELDS = [
    "transaction_id", "date", "time", "payer_name", "payer_account", "payer_bank", "recipient_name",
    "recipient_account", "recipient_bank", "merchant_id", "reference_1", "reference_2",
    "amount", "fee", "currency", "memo",
]


def _norm(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float):
        return round(value, 2)
    return " ".join(str(value).casefold().split())  # ไม่สนตัวพิมพ์เล็ก/ใหญ่และช่องว่างส่วนเกิน


def _show(value: Any) -> Optional[str]:
    return None if value is None else str(value)


def compare_extractions(
    from_text: list[ExtractedTransaction],
    from_image: list[ExtractedTransaction],
) -> list[Transaction]:
    """จับคู่รายการตามลำดับ เทียบทีละฟิลด์ ผลลัพธ์ใช้ค่าจากรูปเป็นหลัก"""
    results: list[Transaction] = []
    for i in range(max(len(from_text), len(from_image))):
        a = from_text[i] if i < len(from_text) else None
        b = from_image[i] if i < len(from_image) else None
        base = b or a
        t = Transaction(**base.model_dump())
        if a is None or b is None:
            missing = "ข้อความ OCR" if a is None else "รูป"
            t.ocr_discrepancies = [Discrepancy(
                field="รายการ",
                ocr_value=None if a is None else "มีรายการนี้",
                image_value=None if b is None else "มีรายการนี้",
            )]
            t.verification_comment = f"รายการที่ {i + 1} ไม่พบจาก{missing}"
            results.append(t)
            continue
        diffs = [
            Discrepancy(field=f, ocr_value=_show(getattr(a, f)), image_value=_show(getattr(b, f)))
            for f in COMPARE_FIELDS
            if _norm(getattr(a, f)) != _norm(getattr(b, f))
        ]
        t.ocr_discrepancies = diffs
        t.verification_comment = _comment(diffs)
        results.append(t)
    return results


def _comment(diffs: list[Discrepancy]) -> str:
    if not diffs:
        return "ไม่พบความแตกต่าง"
    lines = []
    for d in diffs:
        if d.ocr_value is None:
            lines.append(f"[{d.field}] จากข้อความ OCR: ไม่พบ | จากรูป: '{d.image_value}'")
        elif d.image_value is None:
            lines.append(f"[{d.field}] จากข้อความ OCR: '{d.ocr_value}' | จากรูป: ไม่พบ")
        else:
            lines.append(f"[{d.field}] จากข้อความ OCR: '{d.ocr_value}' | จากรูป: '{d.image_value}'")
    return "\n".join(lines)


_LABEL_RE = re.compile(
    r"^\s*(รหัสอ้างอิง|เลขที่อ้างอิง|เลขที่รายการ|เลขอ้างอิง|หมายเลขอ้างอิง|"
    r"รหัสร้านค้า|merchant\s*(?:id|no\.?|code)|mid|"
    r"transaction\s*(?:id|no\.?)|ref(?:erence)?\.?\s*(?:no\.?|id|code)?|อ้างอิง)(?:\s*[12])?(?:[:：#.\-]+\s*|\s+|$)",
    re.IGNORECASE,
)


def _clean_code(value: Optional[str]) -> Optional[str]:
    """กันพลาด: ตัดป้ายกำกับที่โมเดลอาจติดมาหน้าเลขอ้างอิง"""
    if not value:
        return None
    return _LABEL_RE.sub("", value).strip() or None
