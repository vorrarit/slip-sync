"""เรียก Typhoon OCR ผ่าน REST endpoint /v1/ocr โดยตรง (อิงจาก example-from-playground.py)

ต่างจาก typhoon_ocr.ocr_document ตรงที่ปรับค่า sampling ได้ (temperature, top_p,
repetition_penalty, max_tokens) และส่งทั้งไฟล์ได้ในคำขอเดียว
หมายเหตุ: endpoint นี้ไม่มีพารามิเตอร์สำหรับใส่พรอมต์เอง มีแค่ task_type
"""
import json
import sys
from typing import Optional

import requests

OCR_URL = "https://api.opentyphoon.ai/v1/ocr"


def extract_text(
    file_path: str,
    api_key: str,
    model: str = "typhoon-ocr",
    task_type: str = "default",
    max_tokens: int = 16384,
    temperature: float = 0.1,
    top_p: float = 0.6,
    repetition_penalty: float = 1.2,
    pages: Optional[list[int]] = None,
    url: str = OCR_URL,
    timeout: int = 300,
) -> list[tuple[Optional[int], str]]:
    """คืนลิสต์ของ (หมายเลขหน้า หรือ None ถ้า API ไม่ระบุ, ข้อความ) ต่อหนึ่งผลลัพธ์"""
    data = {
        "model": model,
        "task_type": task_type,
        "max_tokens": str(max_tokens),
        "temperature": str(temperature),
        "top_p": str(top_p),
        "repetition_penalty": str(repetition_penalty),
    }
    if pages:
        data["pages"] = json.dumps(pages)

    with open(file_path, "rb") as f:
        response = requests.post(
            url,
            files={"file": f},
            data=data,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    if response.status_code != 200:
        raise RuntimeError(f"Typhoon OCR error {response.status_code}: {response.text}")

    texts: list[tuple[Optional[int], str]] = []
    for i, item in enumerate(response.json().get("results", [])):
        if not item.get("success") or not item.get("message"):
            print(f"[!] OCR ล้มเหลว {item.get('filename', 'unknown')}: "
                  f"{item.get('error', 'Unknown error')}", file=sys.stderr)
            continue
        content = item["message"]["choices"][0]["message"]["content"]
        try:  # default/structure ตอบเป็น JSON {"natural_text": ...}
            parsed = json.loads(content)
            text = parsed.get("natural_text", content) if isinstance(parsed, dict) else content
        except json.JSONDecodeError:
            text = content
        page = pages[i] if pages and i < len(pages) else None
        texts.append((page, text))
    return texts
