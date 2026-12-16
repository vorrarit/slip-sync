"""เดโม Typhoon OCR + Gemini Flash-Lite: อ่านสลิป/เอกสาร แล้วสกัดรายการเงินพร้อมจัดหมวดหมู่

วิธีใช้:
    pip install -r requirements.txt
    cp .env.example .env   # ใส่ TYPHOON_API_KEY และ GOOGLE_CLOUD_PROJECT
    gcloud auth application-default login
    python demo.py slip.png                       # OCR อย่างเดียว
    python demo.py slip.png --analyze             # OCR + วิเคราะห์ด้วย Gemini
    python demo.py statement.pdf --pages 1 2 --analyze --json-out result.json
"""
import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from ocr_api import extract_text

load_dotenv()


def main() -> None:
    parser = argparse.ArgumentParser(description="Typhoon OCR + Gemini demo")
    parser.add_argument("file", help="พาธไฟล์รูปภาพ (png/jpg) หรือ PDF")
    parser.add_argument("--pages", type=int, nargs="+", default=None,
                        help="หมายเลขหน้าที่ต้องการ (เฉพาะ PDF) ไม่ระบุ = ให้ API ตัดสินใจ")
    parser.add_argument("--task", choices=["v1.5", "default", "structure"], default="default",
                        help="รูปแบบพรอมต์ของ Typhoon OCR (ค่าเริ่มต้น default = Markdown, "
                             "structure = ตารางเป็น HTML, v1.5 = ข้อความ+แท็ก HTML ไม่มี Markdown เต็มรูป)")
    parser.add_argument("--model", default=os.getenv("TYPHOON_OCR_MODEL", "typhoon-ocr"),
                        help="ชื่อโมเดล Typhoon OCR")
    parser.add_argument("--temperature", type=float, default=0.1, help="ค่า temperature ของ OCR (ต่ำ = นิ่งกว่า)")
    parser.add_argument("--top-p", type=float, default=0.6, help="ค่า top_p ของ OCR")
    parser.add_argument("--repetition-penalty", type=float, default=1.2, help="ค่า repetition_penalty ของ OCR")
    parser.add_argument("--max-tokens", type=int, default=16384, help="จำนวน token สูงสุดของ OCR")
    parser.add_argument("--out", help="บันทึกข้อความ OCR (Markdown) ลงไฟล์")
    parser.add_argument("--analyze", action="store_true",
                        help="ส่งผล OCR ให้ Gemini วิเคราะห์เป็นรายการเงิน")
    parser.add_argument("--text-only", action="store_true",
                        help="ส่งให้ Gemini เฉพาะข้อความ OCR (ไม่แนบรูปต้นฉบับไปตรวจเทียบ)")
    parser.add_argument("--gemini-only", action="store_true",
                        help="ใช้ Gemini อย่างเดียว: อ่านรูป/PDF โดยตรง ไม่เรียก Typhoon OCR (ไม่ต้องมี TYPHOON_API_KEY)")
    parser.add_argument("--gemini-model", help="ชื่อโมเดล Gemini (ค่าเริ่มต้นจาก GEMINI_MODEL)")
    parser.add_argument("--json-out", help="บันทึกผลวิเคราะห์เป็น JSON")
    args = parser.parse_args()

    if not Path(args.file).is_file():
        sys.exit(f"ไม่พบไฟล์: {args.file}")

    if args.gemini_only:
        from analyze import analyze_image

        if args.pages:
            print("[!] --pages ใช้ไม่ได้กับ --gemini-only: Gemini จะอ่านทั้งไฟล์", file=sys.stderr)
        print("[*] กำลังให้ Gemini อ่านรูปโดยตรง (ไม่ใช้ Typhoon OCR) ...", file=sys.stderr)
        data = [t.model_dump(mode="json") for t in analyze_image(args.file, model=args.gemini_model)]
        text = json.dumps(data, ensure_ascii=False, indent=2)
        if args.json_out:
            Path(args.json_out).write_text(text, encoding="utf-8")
            print(f"[✓] บันทึกผลวิเคราะห์ที่ {args.json_out}", file=sys.stderr)
        else:
            print(text)
        return

    api_key = os.getenv("TYPHOON_API_KEY")
    if not api_key:
        sys.exit("ไม่พบ TYPHOON_API_KEY — ตั้งค่าใน .env หรือ environment variable")

    print("[*] กำลัง OCR ...", file=sys.stderr)
    pages = extract_text(
        args.file,
        api_key=api_key,
        model=args.model,
        task_type=args.task,
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        top_p=args.top_p,
        repetition_penalty=args.repetition_penalty,
        pages=args.pages,
    )
    if not pages:
        sys.exit("OCR ไม่ได้ผลลัพธ์ใดๆ")
    results = [f"<!-- page {n} -->\n{t}" if n else t for n, t in pages]

    output = "\n\n".join(results)
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
        print(f"[✓] บันทึก OCR ที่ {args.out}", file=sys.stderr)
    if args.analyze:
        print("===== OCR Markdown =====")
    print(output)

    if args.analyze:
        from analyze import analyze_text  # import ตอนใช้ เพื่อให้ OCR อย่างเดียวไม่ต้องตั้งค่า GCP

        print("[*] กำลังส่งให้ Gemini วิเคราะห์" + ("" if args.text_only else " (แนบรูปต้นฉบับตรวจเทียบ)") + " ...", file=sys.stderr)
        transactions = analyze_text(
            output,
            model=args.gemini_model,
            image_path=None if args.text_only else args.file,
        )
        data = [t.model_dump(mode="json") for t in transactions]
        text = json.dumps(data, ensure_ascii=False, indent=2)
        if args.json_out:
            Path(args.json_out).write_text(text, encoding="utf-8")
            print(f"[✓] บันทึกผลวิเคราะห์ที่ {args.json_out}", file=sys.stderr)
        else:
            print("\n===== Analysis JSON =====")
            print(text)


if __name__ == "__main__":
    main()
