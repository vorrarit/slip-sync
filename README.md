# Slip OCR: Typhoon OCR + Gemini

โปรเจกต์นี้อ่านสลิปโอนเงินภาษาไทยแล้วสกัดเป็นข้อมูลรายการ (JSON) มี 2 โปรแกรม

| โปรแกรม | หน้าที่ |
|---|---|
| `demo.py` | ทดลองกับไฟล์ในเครื่อง: OCR ด้วย Typhoon และ/หรือให้ Gemini วิเคราะห์เป็น JSON |
| `slip_sync.py` | อ่านสลิปจาก Google Drive → เขียนลง Google Sheet → ย้ายไฟล์เก็บตามวันที่ (เตรียมไว้รันบน Cloud Run Job) |

## โครงสร้างไฟล์

| ไฟล์ | คำอธิบาย |
|---|---|
| `demo.py` | CLI สำหรับทดลอง |
| `ocr_api.py` | เรียก Typhoon OCR REST API (`/v1/ocr`) |
| `analyze.py` | เรียก Gemini สกัดรายการ, เทียบผลจากข้อความ OCR กับผลจากรูป, สร้างคอมเมนต์ตรวจสอบ |
| `slip_sync.py` | Drive → Sheet → archive |
| `.env.example` | ตัวอย่างค่าตั้งต้น (คัดลอกเป็น `.env`) |

## ติดตั้ง

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env     # แล้วแก้ค่าใน .env
```

ค่าใน `.env` ที่ต้องมี:

- `GEMINI_API_KEY` — สร้างที่ https://aistudio.google.com/apikey (วิธีง่ายสุด ไม่ต้อง `gcloud auth`)
  - หรือใช้ Vertex AI แทน: ตั้ง `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION` แล้วรัน `gcloud auth application-default login` (ใช้เมื่อไม่ได้ตั้ง `GEMINI_API_KEY`)
- `GEMINI_MODEL` — ค่าเริ่มต้น `gemini-3.5-flash-lite` (รุ่น 2.5 ปิดสำหรับผู้ใช้ใหม่แล้ว)
- `TYPHOON_API_KEY` — จำเป็นเมื่อใช้ Typhoon OCR (ไม่ต้องใช้ถ้าเลือกโหมด Gemini อย่างเดียว)

## วิธีทำงานของการสกัดข้อมูล

1. **Typhoon OCR** (ถ้าเปิดใช้) อ่านรูปเป็นข้อความ
2. **Gemini** สกัดรายการเป็น JSON 2 ชุดแบบขนาน: ชุดจากข้อความ OCR เท่านั้น และชุดจากรูปเท่านั้น
3. **โค้ดเทียบ 2 ชุด** (ไม่ได้ให้ LLM เทียบ) แล้วสร้าง `verification_comment` ที่บอกว่าฟิลด์ไหนต่างกัน ไม่สนตัวพิมพ์เล็ก/ใหญ่และช่องว่าง
4. ค่าสุดท้ายใช้จากชุดที่อ่านจากรูป

กฎการอ่านสลิปที่ใส่ไว้ใน prompt:

- กล่องบน (ก่อนลูกศร ↓) คือผู้โอน รวมธนาคารใต้ชื่อ กล่องล่างคือผู้รับ
- "K+", "MAKE by KBank", "by K Bank" เป็นแบรนด์ของแอป ไม่ใช่ธนาคารผู้รับ `recipient_bank` ใส่เมื่อเขียนไว้ในกล่องผู้รับเท่านั้น
- ปี พ.ศ. 2 หลักแปลงเป็น ค.ศ. (69 → 2569 → 2026)
- `reference_1/2` ใส่เมื่อมี label ชัดเจน
- รหัสต่าง ๆ (`transaction_id`, `merchant_id`, `reference_*`) ตัดคำนำหน้า เช่น "รหัสอ้างอิง" ออก เหลือแต่โค้ด

ฟิลด์ผลลัพธ์: `transaction_id`, `date`, `time`, `payer_name`, `payer_account`, `payer_bank`, `recipient_name`, `recipient_account`, `recipient_bank`, `merchant_id`, `reference_1`, `reference_2`, `amount`, `fee`, `currency`, `category`, `category_reason`, `memo`, `ocr_discrepancies`, `verification_comment`

## demo.py

```bash
python demo.py slip.png                          # OCR อย่างเดียว แสดงผลเป็น Markdown
python demo.py slip.png --analyze                # OCR + Gemini (แนบรูปไปตรวจเทียบ)
python demo.py slip.png --analyze --text-only    # ส่งให้ Gemini เฉพาะข้อความ OCR
python demo.py slip.png --gemini-only            # ไม่เรียก Typhoon ให้ Gemini อ่านรูปโดยตรง
python demo.py statement.pdf --pages 1 2 --analyze --json-out result.json
```

ตัวเลือกสำคัญ

| ตัวเลือก | ความหมาย |
|---|---|
| `--task {default,structure,v1.5}` | รูปแบบของ Typhoon OCR (ค่าเริ่มต้น `default` = Markdown; `v1.5` คืนข้อความ + แท็ก HTML ไม่ใช่ Markdown เต็มรูป) |
| `--temperature`, `--top-p`, `--repetition-penalty`, `--max-tokens` | พารามิเตอร์ของ OCR (ค่าเริ่มต้น 0.1 / 0.6 / 1.2 / 16384) |
| `--pages` | เลือกหน้า (เฉพาะ PDF และไม่ใช้กับ `--gemini-only`) |
| `--gemini-model` | เปลี่ยนโมเดล Gemini |
| `--out` | บันทึกข้อความ OCR |
| `--json-out` | บันทึกผลวิเคราะห์เป็น JSON |

## slip_sync.py

### โครงสร้างโฟลเดอร์ใน Google Drive

```
slips/
├── inbox/               ← อัปโหลดสลิปใหม่ที่นี่
│   ├── kbank/
│   ├── make/
│   ├── ktb/
│   └── krungsri/
├── 2026-12-16/          ← โปรแกรมสร้างและย้ายไฟล์มาเก็บให้เอง (ตามวันที่ในสลิป)
│   ├── kbank/
│   └── make/
└── unknown-date/        ← กรณีอ่านวันที่ไม่ได้
```

ชื่อโฟลเดอร์ย่อยใต้ `inbox` จะถูกบันทึกในคอลัมน์ `bank_folder`

### ลำดับการทำงานต่อไฟล์

1. สแกนเฉพาะ `slips/inbox/<bank>/` (ไฟล์ที่ประมวลผลแล้วถูกย้ายออก จึงไม่ถูกอ่านซ้ำ)
2. ตรวจซ้ำด้วย **โฟลเดอร์ธนาคาร + ชื่อไฟล์** (ไม่สนตัวพิมพ์) เทียบกับที่มีใน Sheet
   - ซ้ำและเป็นไฟล์เดิม (file ID เดียวกัน): ข้ามการอ่าน แล้วลองย้ายไฟล์อีกครั้ง
   - ซ้ำแต่เป็นไฟล์ใหม่ที่ชื่อชนกัน: แจ้งเตือน ข้าม และปล่อยไว้ใน inbox ให้คนตรวจ
3. ดาวน์โหลด → ให้ Gemini อ่าน → เขียนแถวลง Sheet (`RAW` จึงไม่ทำให้เลขศูนย์นำหน้าหาย)
4. ย้ายไฟล์ไป `slips/yyyy-mm-dd/<bank>/` ตามวันที่ของรายการ ถ้าย้ายไม่สำเร็จจะนับเป็น failed และลองใหม่รอบถัดไป โดยไม่เขียน Sheet ซ้ำ

ไฟล์ที่ไม่พบรายการจะได้แถวหนึ่งแถวพร้อมคอมเมนต์ "ไม่พบรายการในไฟล์" ถ้าไฟล์เดียวได้หลายรายการ จะเขียนทุกรายการเป็นแถวแยก แต่ใช้วันที่ของรายการแรกในการเลือกโฟลเดอร์

### คอลัมน์ใน Sheet

`source_file_id`, `source_file_name`, `bank_folder`, `drive_url` (ลิงก์ไปไฟล์ต้นฉบับไว้กดตรวจ), `processed_at`, `mode` ตามด้วยฟิลด์ผลลัพธ์ทั้งหมดข้างบน (ยกเว้น `ocr_discrepancies`)

แถวหัวตารางสร้างให้อัตโนมัติถ้า Sheet ว่าง ถ้าหัวตารางไม่ตรง โปรแกรมจะหยุดเพื่อไม่เขียนผิดคอลัมน์ (เพิ่มคอลัมน์ทางขวาได้)

### รัน

```bash
# ตั้ง DRIVE_ROOT_FOLDER_ID และ SHEET_ID ใน .env ก่อน (หรือส่งผ่าน --root-folder-id / --sheet-id)
python slip_sync.py --dry-run --limit 3   # ทดลอง: เรียก Gemini แต่ไม่เขียน Sheet ไม่ย้ายไฟล์
python slip_sync.py                       # รันจริง
```

| ตัวเลือก / env | ความหมาย |
|---|---|
| `--root-folder-id` / `DRIVE_ROOT_FOLDER_ID` | ID โฟลเดอร์ `slips` |
| `--sheet-id` / `SHEET_ID` | ID ของ Google Sheet |
| `--sheet-tab` / `SHEET_TAB` | ชื่อแท็บ (ค่าเริ่มต้น `Sheet1`) |
| `--inbox-name` / `INBOX_FOLDER_NAME` | ชื่อโฟลเดอร์รับไฟล์ (ค่าเริ่มต้น `inbox`) |
| `--mode` / `SLIP_MODE` | `gemini-only` (ค่าเริ่มต้น) หรือ `ocr-gemini` |
| `--gemini-model` | เปลี่ยนโมเดล Gemini |
| `--limit` | ประมวลผลไม่เกิน N ไฟล์ |
| `--dry-run` | ไม่เขียน Sheet และไม่ย้ายไฟล์ |

ไฟล์ที่รองรับ: JPEG, PNG, WebP, HEIC/HEIF, PDF โปรแกรมจบด้วย exit code 1 ถ้ามีไฟล์ที่ล้มเหลว และ log เฉพาะ `bank/filename` ไม่มีเนื้อหาสลิป

### การยืนยันตัวตน (Auth)

Scope ที่ใช้คือ `drive` และ `spreadsheets` (ต้องใช้ `drive` เพื่อย้ายไฟล์)

**A. ทดลองในเครื่องโดยไม่มี service account (OAuth)**

1. Google Cloud Console → เปิด Google Drive API และ Google Sheets API
2. สร้าง OAuth client ชนิด **Desktop app** ดาวน์โหลดเป็น `client_secret.json`
3. ตั้ง `OAUTH_CLIENT_SECRET_FILE=client_secret.json` ใน `.env` (ถ้าไม่ตั้ง `OAUTH_TOKEN_FILE` จะใช้ `token.json`)
4. รันครั้งแรกจะเปิดเบราว์เซอร์ให้อนุญาต แล้วเก็บ token ไว้ใน `token.json`

ข้อควรรู้: OAuth ให้สิทธิ์ทั้งบัญชี (อ่าน Drive และแก้ Sheet ทุกไฟล์ของบัญชีนั้น) หน้าขอสิทธิ์จึงดูน่ากลัว ถ้าไม่สบายใจให้ใช้บัญชีทดสอบ หรือใช้แบบ B แทน ถ้า OAuth consent screen อยู่ในโหมด Testing token จะหมดอายุประมาณ 7 วัน `client_secret.json` และ `token.json` อยู่ใน `.gitignore` แล้ว อย่า commit

**B. Service account (แนะนำสำหรับใช้งานจริง / Cloud Run)**

1. สร้าง service account แล้วแชร์โฟลเดอร์ `slips` และ Google Sheet ให้อีเมลของมันเป็น **Editor**: สิทธิ์จะจำกัดเฉพาะสองรายการนี้
2. ในเครื่อง: `gcloud auth application-default login --impersonate-service-account=<SA_EMAIL>` หรือตั้ง `IMPERSONATE_SERVICE_ACCOUNT=<SA_EMAIL>`
3. บน Cloud Run: ผูก service account กับ Job ตรง ๆ (ไม่ต้องมีไฟล์ key)

## ขึ้น Cloud Run Job (แนวทาง)

โปรแกรมออกแบบให้ไม่เก็บสถานะในเครื่อง: สถานะอยู่ที่ Drive (ไฟล์ที่อยู่ใน inbox) และ Sheet (ชื่อไฟล์ที่ทำแล้ว) จึงรันซ้ำได้อย่างปลอดภัย

- ตั้ง `parallelism=1` เพื่อกันไม่ให้ 2 งานเขียนแถวซ้ำกัน
- ใส่ค่า `GEMINI_API_KEY` ผ่าน Secret Manager
- ตั้ง Cloud Scheduler ให้ trigger เป็นรอบ ๆ
- ยังไม่มี Dockerfile ในโปรเจกต์

## สถานะการทดสอบ / ข้อจำกัด

- `demo.py` และ `analyze.py` ทดสอบกับสลิปจริง 2 แบบ (K PLUS และ MAKE by KBank) เท่านั้น ยังไม่ได้ทดสอบรูปแบบสลิปของ ktb / krungsri
- `slip_sync.py` ทดสอบด้วย Drive/Sheets จำลองเท่านั้น ยังไม่ได้รันกับ Drive/Sheet จริง แนะนำให้เริ่มด้วย `--dry-run --limit 3`
- ยังไม่ได้ยืนยันว่า scope บน Cloud Run ใช้ได้โดยตรง ถ้า token ไม่มี scope ของ Drive/Sheets ให้ตั้ง `IMPERSONATE_SERVICE_ACCOUNT`
- ถ้ารันพร้อมกันหลายตัวอาจเกิดแถวซ้ำ
- OCR ของ Typhoon อาจอ่านเลขยาวหรือตัวเลขผิด (เคยเจอเลขบัญชี 20 หลักตกเลข 0) จึงใช้ค่าจากรูปเป็นหลักและมีคอมเมนต์เทียบ แต่การอ่านจากรูปก็ไม่ใช่ว่าถูกเสมอไป ควรสุ่มตรวจผ่านลิงก์ `drive_url`
- `requirements.txt` ยังมี `typhoon-ocr` แต่โค้ดไม่ได้ import แล้ว (เรียก REST ผ่าน `requests` เอง) ลบออกได้
