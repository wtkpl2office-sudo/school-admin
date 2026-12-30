#!/usr/bin/env python3
"""
District Watcher Script (เฉพาะโรงเรียนบ้านควนโคกยา)
เฝ้าดูและลงรับหนังสืออัตโนมัติจากเว็บเขต สพป.พัทลุง เขต 2 (My Office V9)
ผ่าน Chrome CDP Port 9223 + Supabase Queue + Telegram Bot
"""

import argparse
import base64
import glob
import html
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
import urllib3
from playwright.sync_api import sync_playwright

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ─── Configuration ──────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent
THAI_TZ = timezone(timedelta(hours=7))
OFFICE_ORIGIN = "https://office.phatthalung2.go.th"
OFFICE_YEAR_CFG = ""
_ACTIVE_OFFICE_YEAR = ""


def now_bkk() -> datetime:
    """เวลาปัจจุบันตามเขตเวลาประเทศไทย (UTC+7) ใช้ได้ตรงกันทั้ง Windows และ GitHub Actions Linux"""
    return datetime.now(THAI_TZ)


def get_office_year() -> str:
    """คืนค่าปี พ.ศ. ปัจจุบันของเว็บเขต (รีเซ็ต 1 ม.ค. อัตโนมัติ หรือ override ด้วย OFFICE_YEAR)"""
    if OFFICE_YEAR_CFG and OFFICE_YEAR_CFG.isdigit():
        return OFFICE_YEAR_CFG
    return str(now_bkk().year + 543)


def get_base_office_url(year: Optional[str] = None) -> str:
    yr = str(year).strip() if (year and str(year).strip().isdigit()) else get_office_year()
    return f"{OFFICE_ORIGIN}/{yr}/"


def get_home_office_url(year: Optional[str] = None) -> str:
    return f"{get_base_office_url(year)}index.php"


def _sync_office_year_rollover() -> str:
    """หากเครื่องรันค้างข้ามปี พ.ศ. ให้รีเซ็ตสถานะยืนยัน category เพื่อตรวจใหม่บนเว็บเขตปีใหม่"""
    global _ACTIVE_OFFICE_YEAR, DETECTED_CATEGORY_CONFIRMED
    yr = get_office_year()
    if _ACTIVE_OFFICE_YEAR and _ACTIVE_OFFICE_YEAR != yr:
        log.info("ตรวจพบการเปลี่ยนปี พ.ศ. เว็บเขต %s -> %s กำลังรีเซ็ตสถานะ category เพื่อตรวจใหม่", _ACTIVE_OFFICE_YEAR, yr)
        DETECTED_CATEGORY_CONFIRMED = False
    _ACTIVE_OFFICE_YEAR = yr
    return yr


BASE_OFFICE_URL = get_base_office_url()
HOME_OFFICE_URL = get_home_office_url()
DETECTED_CATEGORY = "20"
DETECTED_CATEGORY_CONFIRMED = False
OFFICE_USERNAME_CFG = ""
OFFICE_PASSWORD_CFG = ""
OFFICE_CATEGORY_CFG = ""
_LAST_LOGIN_ALERT_TS = 0.0
TARGET_MODULES = [
    {"mod": "tkk4", "label": "หนังสือราชการเขต"},
    {"mod": "tkk8", "label": "ข่าวสาร/หนังสือเวียนเขต"},
    {"mod": "tkk7", "label": "หนังสือจากโรงเรียน"},
]
CDP_PORT = 9223
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
USER_DATA_DIR = r"C:\Users\bkky9\.myoffice_browser_data"

FLASH_FIRST_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-2.5-flash",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("district_watcher")


# ─── Env Loader ─────────────────────────────────────────────────────────
def _extract_supabase_ref(sb_url: str) -> str:
    m = re.match(r"^https?://([a-z0-9-]+)\.supabase\.co\b", (sb_url or "").strip().lower())
    return m.group(1) if m else ""


def _jwt_matches_supabase_url(token: str, sb_url: str) -> bool:
    expected_ref = _extract_supabase_ref(sb_url)
    if not expected_ref or not token or not token.startswith("eyJ") or token.count(".") != 2:
        return True
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        token_ref = str(data.get("ref") or "").strip().lower()
        if token_ref and token_ref != expected_ref:
            return False
    except Exception:
        return True
    return True


def load_supabase_config(custom_env_file: Optional[str] = None) -> Dict[str, str]:
    sb_url = os.getenv("SUPABASE_URL") or os.getenv("VITE_SUPABASE_URL") or ""
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or ""
    anon_key = os.getenv("VITE_SUPABASE_ANON_KEY") or os.getenv("SUPABASE_ANON_KEY") or ""
    gas_url = os.getenv("VITE_GAS_URL") or os.getenv("GAS_URL") or ""
    allowed_env_chats = os.getenv("ALLOWED_TELEGRAM_CHATS") or ""
    office_user = os.getenv("OFFICE_USERNAME") or ""
    office_pass = os.getenv("OFFICE_PASSWORD") or ""
    office_category = os.getenv("OFFICE_CATEGORY") or ""
    office_year = os.getenv("OFFICE_YEAR") or ""

    if custom_env_file:
        env_files = [str(Path(custom_env_file) if Path(custom_env_file).is_absolute() else (PROJECT_ROOT / custom_env_file))]
    else:
        raw_files = [str(PROJECT_ROOT / ".env.watcher.local")] + sorted(glob.glob(str(PROJECT_ROOT / ".env*")))
        env_files = [
            f
            for f in raw_files
            if not re.search(r"\.env\.school\d+", Path(f).name.lower())
            and Path(f).name.lower() not in (".env.example", ".env.preview.local", ".env.test")
        ]
    for f in env_files:
        if not Path(f).exists():
            continue
        try:
            text = Path(f).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        file_sb_url = ""
        for k in ("SUPABASE_URL", "VITE_SUPABASE_URL"):
            m = re.search(rf"^{k}\s*=\s*([^\r\n]+)", text, re.M)
            if m:
                val = m.group(1).strip().strip('"').strip("'")
                if val.startswith("http"):
                    file_sb_url = val
                    break
        # ป้องกันการดึง key / gas_url / allowed_chats ข้ามโรงเรียนจากไฟล์ env ของโปรเจกต์อื่น
        if file_sb_url and sb_url and file_sb_url.rstrip("/") != sb_url.rstrip("/"):
            log.warning("ข้ามไฟล์ %s เนื่องจาก SUPABASE_URL ไม่ตรงกับโปรเจกต์หลัก", Path(f).name)
            continue
        if not sb_url and file_sb_url:
            sb_url = file_sb_url
        if not gas_url:
            m_gas = re.search(r"^(?:VITE_GAS_URL|GAS_URL)\s*=\s*([^\r\n]+)", text, re.M)
            if m_gas:
                gas_url = m_gas.group(1).strip().strip('"').strip("'")
        if not allowed_env_chats:
            m_ac = re.search(r"^ALLOWED_TELEGRAM_CHATS\s*=\s*([^\r\n]+)", text, re.M)
            if m_ac:
                allowed_env_chats = m_ac.group(1).strip().strip('"').strip("'")
        if not office_user:
            m_ou = re.search(r"^OFFICE_USERNAME\s*=\s*([^\r\n]+)", text, re.M)
            if m_ou:
                office_user = m_ou.group(1).strip().strip('"').strip("'")
        if not office_pass:
            m_op = re.search(r"^OFFICE_PASSWORD\s*=\s*([^\r\n]+)", text, re.M)
            if m_op:
                office_pass = m_op.group(1).strip().strip('"').strip("'")
        if not office_category:
            m_oc = re.search(r"^OFFICE_CATEGORY\s*=\s*([^\r\n]+)", text, re.M)
            if m_oc:
                val_oc = m_oc.group(1).strip().strip('"').strip("'")
                if val_oc.isdigit():
                    office_category = val_oc
        if not office_year:
            m_oy = re.search(r"^OFFICE_YEAR\s*=\s*([^\r\n]+)", text, re.M)
            if m_oy:
                val_oy = m_oy.group(1).strip().strip('"').strip("'")
                if val_oy.isdigit():
                    office_year = val_oy
        if not service_key:
            m_srv = re.search(r"^SUPABASE_SERVICE_ROLE_KEY\s*=\s*([^\r\n]+)", text, re.M)
            if m_srv:
                val = m_srv.group(1).strip().strip('"').strip("'")
                if len(val) > 20:
                    if _jwt_matches_supabase_url(val, sb_url):
                        service_key = val
                    else:
                        log.warning("ข้าม SUPABASE_SERVICE_ROLE_KEY ใน %s เนื่องจาก ref ไม่ตรงกับ %s", Path(f).name, sb_url)
        if not anon_key:
            for k in ("VITE_SUPABASE_ANON_KEY", "SUPABASE_ANON_KEY"):
                m = re.search(rf"^{k}\s*=\s*([^\r\n]+)", text, re.M)
                if m:
                    val = m.group(1).strip().strip('"').strip("'")
                    if len(val) > 20 and _jwt_matches_supabase_url(val, sb_url):
                        anon_key = val
                        break

    if service_key and not _jwt_matches_supabase_url(service_key, sb_url):
        log.warning("ไม่ใช้ SUPABASE_SERVICE_ROLE_KEY เนื่องจาก ref ไม่ตรงกับ %s", sb_url)
        service_key = ""

    sb_key = service_key or anon_key
    return {
        "url": sb_url.rstrip("/"),
        "key": sb_key,
        "gas_url": gas_url,
        "allowed_env_chats": allowed_env_chats,
        "office_user": office_user,
        "office_pass": office_pass,
        "office_category": office_category,
        "office_year": office_year,
    }


# ─── Supabase REST Helper ───────────────────────────────────────────────
class SupabaseRest:
    def __init__(self, url: str, key: str, default_gas_url: str = "", allowed_env_chats: str = ""):
        self.url = url.rstrip("/")
        self.default_gas_url = default_gas_url
        self.allowed_env_chats = [c.strip() for c in allowed_env_chats.split(",") if c.strip()]
        self.headers = {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        }

    def select(self, table: str, query: str = "") -> List[Dict[str, Any]]:
        resp = requests.get(f"{self.url}/rest/v1/{table}?{query}", headers=self.headers, timeout=15)
        resp.raise_for_status()
        return resp.json()

    def insert(self, table: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        resp = requests.post(f"{self.url}/rest/v1/{table}", headers=self.headers, json=payload, timeout=15)
        resp.raise_for_status()
        return resp.json()

    def update(self, table: str, match_query: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        resp = requests.patch(f"{self.url}/rest/v1/{table}?{match_query}", headers=self.headers, json=payload, timeout=15)
        resp.raise_for_status()
        return resp.json()

    def delete(self, table: str, match_query: str) -> None:
        resp = requests.delete(f"{self.url}/rest/v1/{table}?{match_query}", headers=self.headers, timeout=15)
        resp.raise_for_status()


# ─── Chrome CDP Helper ──────────────────────────────────────────────────
def is_cdp_alive() -> bool:
    try:
        with urllib.request.urlopen(f"{CDP_URL}/json/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def ensure_chrome_running() -> None:
    if is_cdp_alive():
        return
    log.info("Chrome CDP port %s ยังไม่เปิด กำลังเปิด My Office Browser...", CDP_PORT)
    cmd = [
        CHROME_PATH,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={USER_DATA_DIR}",
        get_home_office_url(),
    ]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(15):
        if is_cdp_alive():
            time.sleep(2)
            return
        time.sleep(1)
    raise RuntimeError("ไม่สามารถเชื่อมต่อ Chrome CDP Port 9223 ได้")


def _is_login_html(html_text: str) -> bool:
    return bool(
        re.search(r'<input[^>]*type=["\']?password["\']?', html_text, re.I)
        or re.search(r'action=["\'][^"\']*file=login', html_text, re.I)
    )


def _is_login_page(page) -> bool:
    """ตรวจหน้าล็อกอิน My Office V9 จาก DOM/HTML (input[type=password] / form file=login) ป้องกันพลาดเมื่อปุ่มเป็น <input value='เข้าสู่ระบบ'>"""
    try:
        if page.locator('input[type="password"]').count() > 0:
            return True
        if page.locator('form[action*="file=login"]').count() > 0:
            return True
        return _is_login_html(page.content())
    except Exception:
        return False


def ensure_logged_in(page, office_user: str = "", office_pass: str = "", goto_home: bool = True) -> None:
    if goto_home:
        page.goto(get_home_office_url(), wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(800)
    if not _is_login_page(page):
        return

    user = (office_user or OFFICE_USERNAME_CFG or "").strip()
    pw = (office_pass or OFFICE_PASSWORD_CFG or "").strip()
    if not user or not pw:
        raise RuntimeError("🔐 Session เว็บเขตหมดอายุ กรุณาล็อกอินในหน้าต่าง Chrome (My Office เขต 2) อีกครั้ง")

    log.info("ตรวจพบ Session เว็บเขตหมดอายุ กำลังเข้าสู่ระบบ My Office เขต 2 อัตโนมัติ...")
    user_loc = page.locator('input[name*="user"], input[name*="login"], input[type="text"]').first
    pass_loc = page.locator('input[type="password"]').first
    user_loc.fill(user)
    pass_loc.fill(pw)
    submit_loc = page.locator('button[type="submit"], input[type="submit"]').first
    submit_loc.click()
    page.wait_for_load_state("domcontentloaded", timeout=30000)
    page.wait_for_timeout(1200)
    if _is_login_page(page):
        raise RuntimeError("เข้าสู่ระบบเว็บเขตอัตโนมัติไม่สำเร็จ (ตรวจสอบรหัสผ่านหรืออาจติด CAPTCHA)")


def get_active_page(p, headless: bool = False, office_user: str = "", office_pass: str = ""):
    if headless:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = browser.new_context(ignore_https_errors=True)
        page = context.new_page()
        ensure_logged_in(page, office_user, office_pass)
        return browser, context, page

    ensure_chrome_running()
    browser = p.chromium.connect_over_cdp(CDP_URL)
    context = browser.contexts[0]
    office_pages = [pg for pg in context.pages if not pg.is_closed() and "office.phatthalung2.go.th" in (pg.url or "")]
    page = office_pages[0] if office_pages else (context.pages[0] if context.pages else context.new_page())
    # ปิดแท็บส่วนเกินหากสะสมเกิน 3 แท็บในการรัน 24 ชม.
    for extra_pg in [pg for pg in context.pages if pg != page and not pg.is_closed()][2:]:
        try:
            extra_pg.close()
        except Exception:
            pass
    return browser, context, page


# ─── Telegram Helpers ───────────────────────────────────────────────────
def send_telegram_message(bot_token: str, chat_id: str, text: str, reply_markup: Optional[Dict] = None) -> None:
    if not bot_token or not chat_id:
        return
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": text[:4000],
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        r = requests.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", json=payload, timeout=15)
        if not r.ok:
            log.warning("Telegram sendMessage warning: %s", r.text[:200])
            if "can't parse entities" in r.text.lower():
                plain_payload = {"chat_id": chat_id, "text": re.sub(r"<[^>]+>", "", text)[:4000]}
                if reply_markup:
                    plain_payload["reply_markup"] = reply_markup
                requests.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", json=plain_payload, timeout=15)
    except Exception as e:
        log.warning("Telegram sendMessage error: %s", e)


def send_telegram_document(bot_token: str, chat_id: str, filename: str, content_bytes: bytes, caption: str = "", mime_type: str = "application/pdf") -> None:
    if not bot_token or not chat_id:
        return
    if len(content_bytes) > 45 * 1024 * 1024:
        send_telegram_message(bot_token, chat_id, f"⚠️ ไฟล์ <b>{html.escape(filename)}</b> มีขนาดใหญ่เกินขีดจำกัดของ Telegram กรุณาเปิดอ่านจากระบบเว็บครับ")
        return
    files = {"document": (filename, content_bytes, mime_type)}
    data = {"chat_id": chat_id, "caption": caption[:1000]}
    r = requests.post(f"https://api.telegram.org/bot{bot_token}/sendDocument", data=data, files=files, timeout=30)
    if not r.ok:
        log.warning("Telegram sendDocument error: %s", r.text[:200])


def guess_ext_and_mime(url: str) -> tuple[str, str]:
    clean = url.split("?")[0].lower()
    if clean.endswith(".docx"):
        return "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if clean.endswith(".doc"):
        return "doc", "application/msword"
    if clean.endswith(".xlsx"):
        return "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if clean.endswith(".jpg") or clean.endswith(".jpeg"):
        return "jpg", "image/jpeg"
    if clean.endswith(".png"):
        return "png", "image/png"
    return "pdf", "application/pdf"


# ─── Gemini AI Summary (Flash-First) ────────────────────────────────────
META_CACHE_PATH = PROJECT_ROOT / "scripts" / "district_meta_cache.json"


def save_cover_end_page(external_id: str, cover_end_page: int) -> None:
    try:
        data = json.loads(META_CACHE_PATH.read_text(encoding="utf-8")) if META_CACHE_PATH.exists() else {}
        data[external_id] = {"cover_end_page": int(cover_end_page)}
        META_CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def save_cached_category(cat_id: str, office_year: Optional[str] = None) -> None:
    cat_clean = str(cat_id or "").strip()
    if not cat_clean.isdigit():
        return
    yr = office_year or get_office_year()
    try:
        data = json.loads(META_CACHE_PATH.read_text(encoding="utf-8")) if META_CACHE_PATH.exists() else {}
        key_yr = f"__school_category_{yr}__"
        if data.get(key_yr) != cat_clean or data.get("__school_category__") != cat_clean:
            data[key_yr] = cat_clean
            data["__school_category__"] = cat_clean
            META_CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def load_cached_category(office_year: Optional[str] = None) -> Optional[str]:
    yr = office_year or get_office_year()
    try:
        if META_CACHE_PATH.exists():
            data = json.loads(META_CACHE_PATH.read_text(encoding="utf-8"))
            val = str(data.get(f"__school_category_{yr}__") or data.get("__school_category__") or "").strip()
            if val.isdigit():
                return val
    except Exception:
        pass
    return None


def detect_cover_end_page_from_pdf(pdf_bytes: bytes) -> Optional[int]:
    """ตรวจหาหน้าจบของหนังสือนำจากคำลงท้ายหนังสือราชการไทย (แม่นยำ 100%)"""
    try:
        import fitz

        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            if len(doc) <= 1:
                return 1
            end_markers = ("ขอแสดงความนับถือ", "จึงเรียนมาเพื่อ", "ปฏิบัติราชการแทน", "ผู้อำนวยการสำนักงานเขต")
            max_scan = min(len(doc), 4)
            for idx in range(max_scan):
                txt = (doc[idx].get_text("text") or "").strip()
                if any(m in txt for m in end_markers):
                    return idx + 1
    except Exception:
        pass
    return None


def get_cover_end_page(external_id: str, pdf_bytes: Optional[bytes] = None) -> int:
    # 1. ตรวจจากข้อความจริงใน PDF ก่อน (แม่นยำกว่า และไม่เพี้ยนจาก cache)
    if pdf_bytes:
        detected = detect_cover_end_page_from_pdf(pdf_bytes)
        if detected:
            return detected

    # 2. ใช้ค่าที่ AI วิเคราะห์ไว้ (รองรับกรณี PDF เป็นไฟล์สแกนรูปภาพล้วนไม่มี Text)
    try:
        if META_CACHE_PATH.exists():
            data = json.loads(META_CACHE_PATH.read_text(encoding="utf-8"))
            if external_id in data and data[external_id].get("cover_end_page"):
                return max(1, int(data[external_id]["cover_end_page"]))
    except Exception:
        pass
    return 1


def extract_first_n_pages_pdf(pdf_bytes: bytes, max_pages: int = 2) -> bytes:
    """ตัดเฉพาะ N หน้าแรกของ PDF เพื่อส่ง Gemini แบบประหยัดโทเคนสูงสุด"""
    try:
        import fitz
        with fitz.open(stream=pdf_bytes, filetype="pdf") as src:
            if len(src) <= max_pages:
                return pdf_bytes
            with fitz.open() as dst:
                dst.insert_pdf(src, from_page=0, to_page=max_pages - 1)
                return dst.tobytes(garbage=3, deflate=True)
    except Exception:
        return pdf_bytes


def summarize_pdf_with_gemini(
    pdf_bytes: bytes,
    subject: str,
    api_key_raw: str,
    teachers: List[Dict[str, Any]],
) -> Dict[str, Any]:
    keys = [k.strip() for k in re.split(r"[\n,;\s]+", api_key_raw or "") if k.strip()]
    if not keys or not pdf_bytes:
        return {"summary": subject[:160], "teacher_id": None, "teacher_name": None, "cover_end_page": 1}

    teachers_str = "\n".join(
        f"{t.get('id')}|{t.get('prefix','')}{t.get('first_name','')} {t.get('last_name','')}|{t.get('department','-')}"
        for t in teachers
    )

    prompt = (
        "วิเคราะห์หนังสือราชการนี้แบบสั้นกระชับ ตอบเป็น JSON เท่านั้น:\n"
        '{"summary":"สรุปสาระสำคัญและสิ่งที่ต้องทำ 1-2 ประโยค","suggested_teacher_id":"ID ครูที่เหมาะสมหรือ null","suggested_teacher_name":"ชื่อครูหรือ null","cover_end_page":1}\n'
        "หมายเหตุ cover_end_page: ระบุเลขหน้าสุดท้ายของตัวหนังสือนำ/สั่งการ (1 หรือ 2) ที่มีลงชื่อผู้ส่ง หากหน้า 2 เป็นสิ่งที่ส่งมาด้วย/กำหนดการ/รายชื่อ/ตาราง ให้ตอบ 1\n"
        f"หัวข้อ: {subject}\n"
        f"รายชื่อครู:\n{teachers_str}"
    )

    sliced_pdf = extract_first_n_pages_pdf(pdf_bytes, max_pages=2)
    b64_pdf = base64.b64encode(sliced_pdf).decode("ascii")
    payload_contents = [{"parts": [{"inline_data": {"mime_type": "application/pdf", "data": b64_pdf}}, {"text": prompt}]}]

    for model in FLASH_FIRST_MODELS:
        gen_cfg: Dict[str, Any] = {
            "temperature": 0.1,
            "maxOutputTokens": 450,
            "response_mime_type": "application/json",
        }
        if model.startswith("gemini-2.5"):
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={keys[0]}"
            resp = requests.post(url, json={"contents": payload_contents, "generationConfig": gen_cfg}, timeout=15)
            if resp.ok:
                data = resp.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                m = re.search(r"\{[\s\S]*\}", text)
                if m:
                    parsed = json.loads(m.group(0))
                    try:
                        cep = int(parsed.get("cover_end_page") or 1)
                        cep = 1 if cep < 1 else (2 if cep > 2 else cep)
                    except Exception:
                        cep = 1
                    return {
                        "summary": (parsed.get("summary") or subject)[:350],
                        "teacher_id": parsed.get("suggested_teacher_id"),
                        "teacher_name": parsed.get("suggested_teacher_name"),
                        "cover_end_page": cep,
                    }
        except Exception as e:
            log.warning("Gemini fallback from %s: %s", model, e)

    return {"summary": subject[:160], "teacher_id": None, "teacher_name": None, "cover_end_page": 1}


def parse_external_id(external_id: str) -> tuple[str, str, str]:
    """แปลง external_id เป็น (module, year, doc_id) รองรับทั้ง tkk4 เดิม (2569_3948) และ tkk7/tkk8"""
    parts = str(external_id or "").split("_")
    if len(parts) >= 3 and parts[0] in ("tkk4", "tkk7", "tkk8"):
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return "tkk4", parts[0], parts[1]
    return "tkk4", get_office_year(), parts[-1]


def fetch_tkk8_popup_links(context, popup_href: str, office_year: Optional[str] = None) -> List[Dict[str, str]]:
    """ดึงลิงก์ไฟล์แนบจากหน้า popup.php ของแฟ้ม tkk8 โดยไม่รบกวนแท็บหลัก"""
    base_url = get_base_office_url(office_year)
    full_url = popup_href if popup_href.startswith("http") else f"{base_url}{popup_href.lstrip('/')}"
    try:
        cookies = {c["name"]: c["value"] for c in context.cookies()}
        resp = requests.get(full_url.strip(), cookies=cookies, headers={"User-Agent": "Mozilla/5.0"}, verify=False, timeout=15)
        if not resp.ok:
            return []
        html = resp.text
        hrefs = re.findall(r'href=["\']([^"\']*(?:data/tkk8|\.pdf|\.docx?)[^"\']*)["\']', html, re.I)
        out = []
        seen = set()
        for idx, h in enumerate(hrefs):
            u = h if h.startswith("http") else f"{base_url}{h.lstrip('/')}"
            if u not in seen:
                seen.add(u)
                out.append({"name": "หนังสือนำ" if idx == 0 else f"ไฟล์แนบ_{idx}", "url": u})
        return out
    except Exception as e:
        log.warning("ดึงลิงก์จาก popup tkk8 ไม่สำเร็จ: %s", e)
        return []


# ─── Web Scraping & Archiving on My Office ──────────────────────────────
THAI_DIGITS_TRANS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")


def normalize_doc_no(val: Any) -> str:
    s = str(val or "").translate(THAI_DIGITS_TRANS)
    return re.sub(r"\s+", "", s).lower()


def collect_active_external_ids_on_page(page, mod: str) -> tuple[set[str], bool]:
    """เก็บ external_id ทั้งหมดที่ยังค้างอยู่บนหน้าเว็บเขตของแฟ้ม mod (ไม่จำกัด 10 แถว) พร้อมเช็กการแบ่งหน้า"""
    office_year = get_office_year()
    if _is_login_page(page):
        ensure_logged_in(page, goto_home=False)
        if DETECTED_CATEGORY_CONFIRMED and DETECTED_CATEGORY:
            page.goto(f"{get_base_office_url(office_year)}index.php?name={mod}&category={DETECTED_CATEGORY}", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(500)
        if _is_login_page(page):
            raise RuntimeError("🔐 Session เว็บเขตหมดอายุ กรุณาล็อกอินในหน้าต่าง Chrome (My Office เขต 2) อีกครั้ง")

    data = page.evaluate(
        """([mod, defaultYear]) => {
            const ids = [];
            const forms = document.querySelectorAll(`form[action*="name=${mod}"][action*="file=comment"]`);
            for (const form of Array.from(forms)) {
                const action = form.getAttribute('action') || '';
                const idMatch = action.match(/id=(\\d+)/);
                if (!idMatch) continue;
                const yearInput = form.querySelector('input[name="YEAR"]');
                const yearVal = (yearInput && yearInput.value ? yearInput.value.trim() : '') || defaultYear;
                ids.push(mod === 'tkk4' ? `${yearVal}_${idMatch[1]}` : `${mod}_${yearVal}_${idMatch[1]}`);
            }
            const hasMorePages = Array.from(document.querySelectorAll('a')).some(a => {
                const href = a.getAttribute('href') || '';
                const txt = (a.innerText || '').trim();
                return /[?&](?:page|start|p)=([2-9]|\\d{2,})/i.test(href) || /^(ถัดไป|next|»|>>)$/i.test(txt);
            });
            return { ids, hasMorePages };
        }""",
        [mod, office_year],
    )
    return set(data.get("ids") or []), bool(data.get("hasMorePages"))


def find_matching_incoming_docs(sb: SupabaseRest, rows: List[Dict[str, Any]]) -> Dict[str, str]:
    """จับคู่แถวใน district_doc_queue กับ incoming_docs ที่ลงรับไว้แล้ว (เช็ก external_id และ sender_doc_number)"""
    if not rows:
        return {}
    inc_rows = sb.select("incoming_docs", "select=id,remark&order=created_at.desc&limit=500")
    by_ext_id: Dict[str, str] = {}
    by_sender_no: Dict[str, str] = {}
    for inc in inc_rows:
        inc_id = inc.get("id")
        rem_raw = inc.get("remark")
        if not inc_id or not rem_raw:
            continue
        try:
            rem = json.loads(rem_raw) if isinstance(rem_raw, str) else rem_raw
            if not isinstance(rem, dict):
                continue
        except Exception:
            continue
        ext_id = str(rem.get("external_id") or "").strip()
        if ext_id and ext_id not in by_ext_id:
            by_ext_id[ext_id] = inc_id
        s_no = normalize_doc_no(rem.get("sender_doc_number"))
        if len(s_no) >= 4 and "/" in s_no and s_no not in by_sender_no:
            by_sender_no[s_no] = inc_id

    matches: Dict[str, str] = {}
    for r in rows:
        ext_id = str(r.get("external_id") or "").strip()
        if ext_id and ext_id in by_ext_id:
            matches[r["id"]] = by_ext_id[ext_id]
            continue
        d_no = normalize_doc_no(r.get("doc_number"))
        if len(d_no) >= 4 and "/" in d_no and d_no in by_sender_no:
            matches[r["id"]] = by_sender_no[d_no]
    return matches


def detect_school_category_and_pending(page) -> tuple[str, set[str]]:
    """อ่านหน้าแรก index.php เพื่อตรวจรหัส category ของโรงเรียนและแฟ้มที่มีหนังสือรอดำเนินการจริง"""
    global DETECTED_CATEGORY, DETECTED_CATEGORY_CONFIRMED
    office_year = _sync_office_year_rollover()
    home_url = get_home_office_url(office_year)
    page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(500)

    if _is_login_page(page):
        ensure_logged_in(page, goto_home=False)
        page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(500)
        if _is_login_page(page):
            raise RuntimeError("🔐 Session เว็บเขตหมดอายุ กรุณาล็อกอินในหน้าต่าง Chrome (My Office เขต 2) อีกครั้ง")

    info = page.evaluate(
        """() => {
            let cat = '';
            const pendingMods = [];
            const links = Array.from(document.querySelectorAll('a[href*="category="]'));
            for (const a of links) {
                const href = a.getAttribute('href') || '';
                const m = href.match(/category=(\\d+)/);
                if (m && !cat) cat = m[1];
                if (href.includes('name=tkk4') && !href.includes('file=')) pendingMods.push('tkk4');
                if (href.includes('name=tkk8') && !href.includes('file=')) pendingMods.push('tkk8');
                if (href.includes('name=tkk7') && !href.includes('file=')) pendingMods.push('tkk7');
            }
            return { cat, pendingMods: Array.from(new Set(pendingMods)) };
        }"""
    )
    cat_found = str(info.get("cat") or "").strip()
    if not cat_found:
        m_html = re.search(r"category=(\d+)", page.content(), re.I)
        if m_html:
            cat_found = m_html.group(1)
    if not cat_found:
        cat_found = (OFFICE_CATEGORY_CFG or load_cached_category(office_year) or "").strip()

    if cat_found:
        DETECTED_CATEGORY = cat_found
        DETECTED_CATEGORY_CONFIRMED = True
        save_cached_category(DETECTED_CATEGORY, office_year)
    return DETECTED_CATEGORY, set(info.get("pendingMods") or [])


def scrape_district_docs_with_state(page, context=None) -> tuple[List[Dict[str, Any]], Dict[str, set[str]], set[str]]:
    all_items: List[Dict[str, Any]] = []
    active_ids_by_mod: Dict[str, set[str]] = {}
    truncated_mods: set[str] = set()
    office_year = _sync_office_year_rollover()
    base_url = get_base_office_url(office_year)
    cat_id, pending_mods = detect_school_category_and_pending(page)

    for m_cfg in TARGET_MODULES:
        mod = m_cfg["mod"]
        mod_label = m_cfg["label"]
        if mod not in pending_mods:
            continue
        mod_url = f"{base_url}index.php?name={mod}&category={cat_id}"
        page.goto(mod_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(600)

        active_ids, has_more_pages = collect_active_external_ids_on_page(page, mod)
        active_ids_by_mod[mod] = active_ids
        if has_more_pages:
            truncated_mods.add(mod)

        if mod == "tkk8":
            items = page.evaluate(
                """(defaultYear) => {
                    const out = [];
                    const forms = document.querySelectorAll('form[action*="name=tkk8"][action*="file=comment"]');
                    for (const form of Array.from(forms).slice(0, 10)) {
                        const tr = form.closest('tr');
                        if (!tr) continue;
                        const tds = tr.querySelectorAll('td');
                        if (tds.length < 4) continue;
                        const action = form.getAttribute('action') || '';
                        const idMatch = action.match(/id=(\\d+)/);
                        const yearInput = form.querySelector('input[name="YEAR"]');
                        const yearVal = (yearInput && yearInput.value ? yearInput.value.trim() : '') || defaultYear;
                        if (!idMatch) continue;

                        const subjectLine = (tds[0].innerText || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
                        const dateCol = (tds[1].innerText || '').replace(/\\s+/g, ' ').trim();
                        const senderInfo = (tds[2].innerText || '').replace(/\\s+/g, ' ').trim();
                        const popupAnchor = tr.querySelector('a[href*="readtkk8"]');
                        const popupHref = popupAnchor ? (popupAnchor.getAttribute('href') || '').trim() : '';

                        out.push({
                            doc_id: idMatch[1],
                            year: yearVal,
                            external_id: `tkk8_${yearVal}_${idMatch[1]}`,
                            doc_number: `ข่าวสาร/${idMatch[1]}`,
                            subject: subjectLine,
                            sender_info: `${senderInfo} (${dateCol})`.trim(),
                            from_agency: 'สพป.พัทลุง เขต 2',
                            popup_href: popupHref,
                            links: []
                        });
                    }
                    return out;
                }""",
                office_year,
            )
        else:
            items = page.evaluate(
                """([mod, defaultYear]) => {
                    const out = [];
                    const forms = document.querySelectorAll(`form[action*="name=${mod}"][action*="file=comment"]`);
                    for (const form of Array.from(forms).slice(0, 10)) {
                        const tr = form.closest('tr');
                        if (!tr) continue;
                        const tds = tr.querySelectorAll('td');
                        if (tds.length < 4) continue;
                        const action = form.getAttribute('action') || '';
                        const idMatch = action.match(/id=(\\d+)/);
                        const yearInput = form.querySelector('input[name="YEAR"]');
                        const yearVal = (yearInput && yearInput.value ? yearInput.value.trim() : '') || defaultYear;
                        if (!idMatch) continue;

                        const docNumber = (tds[0].innerText || '').replace(/\\u00a0/g, ' ').trim();
                        const col1Text = (tds[1].innerText || '').replace(/\\u00a0/g, ' ').trim();
                        const rawSubjectLine = col1Text.split('\\n')[0].split('เอกสาร :')[0].trim();
                        const subjectLine = rawSubjectLine
                            .replace(/\\s*(ลว\\.?|ลงวันที่)\\s*\\d{1,2}.*$/i, '')
                            .replace(/\\s+/g, ' ')
                            .trim();
                        const senderInfo = (tds[2].innerText || '').replace(/\\s+/g, ' ').trim();

                        const links = Array.from(tds[1].querySelectorAll('a')).map(a => ({
                            name: (a.innerText || '').trim(),
                            href: a.getAttribute('href') || ''
                        })).filter(x => x.href);

                        out.push({
                            doc_id: idMatch[1],
                            year: yearVal,
                            external_id: mod === 'tkk4' ? `${yearVal}_${idMatch[1]}` : `${mod}_${yearVal}_${idMatch[1]}`,
                            doc_number: docNumber,
                            subject: subjectLine,
                            sender_info: senderInfo,
                            from_agency: mod === 'tkk7' ? (senderInfo.split('\\n')[0].trim() || 'สถานศึกษา') : 'สพป.พัทลุง เขต 2',
                            popup_href: '',
                            links
                        });
                    }
                    return out;
                }""",
                [mod, office_year],
            )

        for it in items:
            it["module"] = mod
            it["module_label"] = mod_label
            popup_href = it.pop("popup_href", "")
            links = it.pop("links", [])
            if mod == "tkk8" and popup_href and context is not None:
                full_links = fetch_tkk8_popup_links(context, popup_href, office_year=office_year)
            else:
                full_links = [
                    {
                        "name": lk["name"] or f"ไฟล์_{idx+1}",
                        "url": lk["href"] if lk["href"].startswith("http") else f"{base_url}{lk['href'].lstrip('/')}",
                    }
                    for idx, lk in enumerate(links)
                ]
            it["main_pdf_url"] = full_links[0]["url"] if full_links else ""
            it["attachment_urls"] = full_links[1:] if len(full_links) > 1 else []
            all_items.append(it)

    return all_items, active_ids_by_mod, truncated_mods


def scrape_district_docs(page, context=None) -> List[Dict[str, Any]]:
    items, _, _ = scrape_district_docs_with_state(page, context)
    return items


def reconcile_pending_docs(
    sb: SupabaseRest,
    page=None,
    pre_scraped_active: Optional[Dict[str, set[str]]] = None,
    truncated_mods: Optional[set[str]] = None,
) -> tuple[int, int, Optional[str]]:
    """ซิงค์รายการ pending_review กับ incoming_docs และเว็บเขตจริง เพื่อตัดหนังสือที่ลงรับ/จัดเก็บเองหน้าเว็บแล้ว"""
    pending_rows = sb.select("district_doc_queue", "select=id,external_id,doc_number,subject&status=eq.pending_review")
    if not pending_rows:
        return 0, 0, None

    now_iso = datetime.now(timezone.utc).isoformat()
    db_matches = find_matching_incoming_docs(sb, pending_rows)
    matched_db_count = 0
    remaining: List[Dict[str, Any]] = []
    for row in pending_rows:
        inc_id = db_matches.get(row["id"])
        if inc_id:
            sb.update(
                "district_doc_queue",
                f"id=eq.{row['id']}",
                {"status": "proposed", "incoming_doc_id": inc_id, "error_message": None, "updated_at": now_iso},
            )
            log.info("ตัดรายการค้างรอตรวจ (%s) เนื่องจากพบลงรับไว้ใน incoming_docs แล้ว (%s)", row.get("external_id"), inc_id)
            matched_db_count += 1
        else:
            remaining.append(row)

    archived_web_count = 0
    web_warn: Optional[str] = None
    if not remaining:
        return matched_db_count, archived_web_count, web_warn

    active_by_mod: Dict[str, set[str]] = dict(pre_scraped_active or {})
    trunc: set[str] = set(truncated_mods or set())
    needed_mods = {parse_external_id(r.get("external_id", ""))[0] for r in remaining}
    missing_mods = sorted(m for m in needed_mods if m not in active_by_mod)

    if missing_mods and page is not None:
        try:
            office_year = _sync_office_year_rollover()
            cat_id = DETECTED_CATEGORY
            if not DETECTED_CATEGORY_CONFIRMED:
                cat_id, _ = detect_school_category_and_pending(page)
            if DETECTED_CATEGORY_CONFIRMED and cat_id:
                base_url = get_base_office_url(office_year)
                for mod in missing_mods:
                    mod_url = f"{base_url}index.php?name={mod}&category={cat_id}"
                    page.goto(mod_url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(500)
                    active_ids, has_more_pages = collect_active_external_ids_on_page(page, mod)
                    active_by_mod[mod] = active_ids
                    if has_more_pages:
                        trunc.add(mod)
            else:
                web_warn = "ยังไม่ทราบรหัส category ของโรงเรียนบนเว็บเขต จึงข้ามการตรวจลบจากเว็บเขตชั่วคราว"
        except Exception as e:
            log.warning("ซิงค์สถานะรายการค้างกับเว็บเขตไม่สำเร็จ: %s", e)
            web_warn = f"ไม่สามารถตรวจสถานะล่าสุดบนเว็บเขตได้ชั่วคราว ({e})"

    for row in remaining:
        ext_id = str(row.get("external_id") or "")
        mod, _, _ = parse_external_id(ext_id)
        if mod not in active_by_mod or mod in trunc:
            continue
        if ext_id not in active_by_mod[mod]:
            sb.update(
                "district_doc_queue",
                f"id=eq.{row['id']}",
                {"status": "ignored", "error_message": None, "updated_at": now_iso},
            )
            log.info("ตัดรายการค้างรอตรวจ (%s) เนื่องจากไม่พบบนเว็บเขตแล้ว (ถูกจัดเก็บบนหน้าเว็บ)", ext_id)
            archived_web_count += 1

    return matched_db_count, archived_web_count, web_warn


class _ArchiveFormParser(HTMLParser):
    """Parse <form> blocks including legacy HTML without spaces between attributes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: List[Dict[str, Any]] = []
        self._current: Optional[Dict[str, Any]] = None

    def handle_starttag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "form":
            self._current = {"action": attr_map.get("action", ""), "method": attr_map.get("method", "post").lower(), "inputs": []}
        elif t == "input" and self._current is not None:
            self._current["inputs"].append(attr_map)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form" and self._current is not None:
            self.forms.append(self._current)
            self._current = None


def _find_archive_form(html_text: str, mod: str, doc_id: str) -> tuple[Optional[Dict[str, Any]], int]:
    parser = _ArchiveFormParser()
    parser.feed(html_text)
    mod_re = re.compile(rf"(?:^|[?&])name={re.escape(mod)}(?:&|$)", re.I)
    id_re = re.compile(rf"(?:^|[?&])id={re.escape(doc_id)}(?:&|$)", re.I)
    for form in parser.forms:
        action = form.get("action") or ""
        if mod_re.search(action) and id_re.search(action):
            return form, len(parser.forms)
    return None, len(parser.forms)


def _detect_category_via_http(sess: requests.Session, office_year: Optional[str] = None) -> Optional[str]:
    global DETECTED_CATEGORY, DETECTED_CATEGORY_CONFIRMED
    yr = office_year or _sync_office_year_rollover()
    r = sess.get(get_home_office_url(yr), verify=False, timeout=20)
    r.raise_for_status()
    if _is_login_html(r.text):
        raise RuntimeError("🔐 Session เว็บเขตหมดอายุ กรุณาล็อกอินในหน้าต่าง Chrome (My Office เขต 2) อีกครั้ง")
    m = re.search(r"category=(\d+)", r.text, re.I)
    cat_found = m.group(1) if m else (OFFICE_CATEGORY_CFG or load_cached_category(yr) or "").strip()
    if cat_found:
        DETECTED_CATEGORY = cat_found
        DETECTED_CATEGORY_CONFIRMED = True
        save_cached_category(DETECTED_CATEGORY, yr)
        return DETECTED_CATEGORY
    return None


def click_archive_on_district_web(page, external_id: str, context=None) -> bool:
    mod, doc_year, doc_id = parse_external_id(external_id)
    target_year = doc_year if (doc_year and str(doc_year).isdigit()) else get_office_year()
    ctx = context or (page.context if page is not None else None)
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    if ctx is not None:
        for c in ctx.cookies():
            sess.cookies.set(c["name"], c["value"], domain=c.get("domain") or None, path=c.get("path") or "/")

    if not DETECTED_CATEGORY_CONFIRMED:
        try:
            _detect_category_via_http(sess, office_year=target_year)
        except Exception as cat_err:
            log.warning("ตรวจ category ผ่าน HTTP ไม่สำเร็จ: %s", cat_err)
            if page is not None:
                detect_school_category_and_pending(page)

    if not DETECTED_CATEGORY_CONFIRMED or not DETECTED_CATEGORY:
        raise RuntimeError("ไม่สามารถระบุรหัส category ของโรงเรียนบนเว็บเขตได้")

    mod_url = f"{get_base_office_url(target_year)}index.php?name={mod}&category={DETECTED_CATEGORY}"
    # 1) Primary path: HTTP GET -> POST form -> verify gone (fast, immune to Chrome renderer hangs/JS dialogs)
    try:
        r_get = sess.get(mod_url, verify=False, timeout=20)
        r_get.raise_for_status()
        if _is_login_html(r_get.text):
            raise RuntimeError("Session เว็บเขตหมดอายุ กรุณาล็อกอินในหน้าต่าง Chrome (My Office เขต 2) อีกครั้ง")

        form, total_forms = _find_archive_form(r_get.text, mod, doc_id)
        if form is None:
            log.warning(
                "ไม่พบปุ่มจัดเก็บสำหรับ %s ID %s บนเว็บเขต (cat=%s, html_len=%d, total_forms=%d)",
                mod,
                doc_id,
                DETECTED_CATEGORY,
                len(r_get.text),
                total_forms,
            )
            return False

        form_data: Dict[str, str] = {}
        submit_added = False
        for inp in form["inputs"]:
            i_type = (inp.get("type") or "text").lower()
            i_name = inp.get("name") or ""
            i_val = inp.get("value") or ""
            if not i_name:
                continue
            if i_type == "submit":
                if "จัดเก็บ" in i_val or not submit_added:
                    form_data[i_name] = i_val or "จัดเก็บ"
                    submit_added = True
            else:
                form_data[i_name] = i_val
        if not submit_added:
            form_data["submit"] = "จัดเก็บ"

        post_url = urllib.parse.urljoin(mod_url, form["action"])
        r_post = sess.post(post_url, data=form_data, headers={"Referer": mod_url}, verify=False, timeout=20)
        r_post.raise_for_status()

        # Verify that the item actually disappeared from the pending list
        r_verify = sess.get(mod_url, verify=False, timeout=20)
        r_verify.raise_for_status()
        still_there, _ = _find_archive_form(r_verify.text, mod, doc_id)
        if still_there is None:
            log.info("จัดเก็บบนเว็บเขตสำหรับ %s ID %s (cat=%s) สำเร็จและยืนยันผลแล้ว (HTTP)", mod, doc_id, DETECTED_CATEGORY)
            return True
        log.warning("HTTP POST จัดเก็บแล้วแต่ยังพบ %s ID %s (cat=%s) กำลังลองคลิกผ่าน Chrome สำรอง...", mod, doc_id, DETECTED_CATEGORY)
    except RuntimeError:
        raise
    except Exception as http_err:
        log.warning("จัดเก็บผ่าน HTTP ไม่สำเร็จ (%s) กำลังลองคลิกผ่าน Chrome สำรอง...", http_err)

    # 2) Fallback path: Playwright browser click + verify
    if page is None:
        raise RuntimeError(f"จัดเก็บบนเว็บเขตไม่สำเร็จสำหรับ {mod} ID {doc_id}")
    for attempt in range(2):
        try:
            page.goto(mod_url, wait_until="domcontentloaded", timeout=45000)
            break
        except Exception:
            if attempt == 1:
                raise
            time.sleep(2)

    selector = f'form[action*="name={mod}"][action*="id={doc_id}"] input[type="submit"][value="จัดเก็บ"]'
    btn = page.locator(selector).first
    try:
        btn.wait_for(state="attached", timeout=8000)
    except Exception:
        html_now = page.content()
        if _is_login_html(html_now):
            raise RuntimeError("Session เว็บเขตหมดอายุ กรุณาล็อกอินในหน้าต่าง Chrome (My Office เขต 2) อีกครั้ง")
        log.warning("ไม่พบปุ่มจัดเก็บสำหรับ %s ID %s บนเว็บเขต (cat=%s, url=%s, html_len=%d)", mod, doc_id, DETECTED_CATEGORY, page.url, len(html_now))
        return False

    btn.click()
    page.wait_for_load_state("domcontentloaded", timeout=15000)
    page.wait_for_timeout(700)

    r_verify2 = sess.get(mod_url, verify=False, timeout=20)
    if r_verify2.ok and not _is_login_html(r_verify2.text):
        still_there2, _ = _find_archive_form(r_verify2.text, mod, doc_id)
        if still_there2 is not None:
            raise RuntimeError(f"คลิกปุ่มจัดเก็บแล้วแต่ยังพบ {mod} ID {doc_id} ค้างบนเว็บเขต")

    log.info("คลิกปุ่ม 'จัดเก็บ' บนเว็บเขตสำหรับ %s ID %s (cat=%s) สำเร็จและยืนยันผลแล้ว", mod, doc_id, DETECTED_CATEGORY)
    return True


def download_via_browser(context, url: str) -> bytes:
    cookies = {c["name"]: c["value"] for c in context.cookies()}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    resp = requests.get(url, cookies=cookies, headers=headers, verify=False, timeout=30)
    if not resp.ok:
        raise RuntimeError(f"ดาวน์โหลดไฟล์ล้มเหลว HTTP {resp.status_code}: {url}")
    return resp.content


def strip_trailing_blank_pages(pdf_bytes: bytes) -> bytes:
    """ตัดหน้าเปล่าท้ายไฟล์ PDF ออกอัตโนมัติ (รองรับทั้ง PDF ข้อความและไฟล์สแกน)"""
    try:
        import fitz

        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            removed = 0
            while len(doc) > 1:
                last_idx = len(doc) - 1
                page = doc[last_idx]
                text = (page.get_text("text") or "").strip()
                if len(text) > 15:
                    break

                # ตรวจระดับพิกเซล (ลดสเกล 0.3 เพื่อความเร็ว)
                pix = page.get_pixmap(matrix=fitz.Matrix(0.3, 0.3), colorspace=fitz.csGRAY, alpha=False)
                samples = pix.samples
                total = len(samples)
                if total > 0:
                    dark_pixels = sum(1 for b in samples if b < 235)
                    ink_ratio = dark_pixels / total
                    if ink_ratio >= 0.002:
                        break

                doc.delete_page(last_idx)
                removed += 1

            if removed > 0:
                log.info("ตรวจพบและตัดหน้าเปล่าท้าย PDF ออก %d หน้า (เหลือ %d หน้า)", removed, len(doc))
                return doc.tobytes(garbage=3, deflate=True)
    except Exception as e:
        log.warning("ข้ามการตรวจหน้าเปล่า PDF: %s", e)
    return pdf_bytes


def stamp_pdf_bytes(pdf_bytes: bytes, meta: Dict[str, Any]) -> tuple[bytes, Dict[str, Any]]:
    import tempfile
    cleaned_pdf = strip_trailing_blank_pages(pdf_bytes)
    with tempfile.TemporaryDirectory() as tmpdir:
        in_pdf = Path(tmpdir) / "in.pdf"
        out_pdf = Path(tmpdir) / "out.pdf"
        meta_json = Path(tmpdir) / "meta.json"
        in_pdf.write_bytes(cleaned_pdf)
        meta_json.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

        proc = subprocess.run(
            ["node", str(PROJECT_ROOT / "scripts" / "stamp_pdf.ts"), str(in_pdf), str(out_pdf), str(meta_json)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0 or not out_pdf.exists():
            raise RuntimeError(f"Stamp PDF failed: {proc.stderr or proc.stdout}")
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        return out_pdf.read_bytes(), info


def upload_to_gas_drive(gas_url: str, filename: str, file_bytes: bytes, year_be: int, mime_type: str = "application/pdf") -> str:
    if not gas_url:
        raise RuntimeError("ไม่พบ gas_url ในตาราง settings")
    payload = {
        "folder": "incoming",
        "filename": filename,
        "mimeType": mime_type,
        "base64": base64.b64encode(file_bytes).decode("ascii"),
        "year": year_be,
        "doc_date": datetime.now().strftime("%Y-%m-%d"),
    }
    resp = requests.post(gas_url, json=payload, timeout=45)
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") == "success" and data.get("url"):
        return data["url"]
    raise RuntimeError(f"GAS Upload ไม่สำเร็จ: {data}")


# ─── Context & Permissions Fetcher ──────────────────────────────────────
def fetch_runtime_context(sb: SupabaseRest) -> Dict[str, Any]:
    settings_rows = sb.select("settings", "select=*&limit=1")
    settings = settings_rows[0] if settings_rows else {}

    teachers = sb.select("teachers", "select=id,prefix,first_name,last_name,position,department,telegram_chat_id&status=eq.active")
    profiles = sb.select("profiles", "select=id,display_name,role,telegram_chat_id,signature_url,extra_permissions")

    allowed_chats: List[str] = []
    director_chats: List[str] = []
    profiles_by_chat: Dict[str, Dict[str, Any]] = {}
    dir_ids = {str(settings.get("director_id") or ""), str(settings.get("acting_director_id") or "")} - {""}
    for prof in profiles:
        chat_id = str(prof.get("telegram_chat_id") or "").strip()
        if not chat_id:
            continue
        profiles_by_chat[chat_id] = prof
        role = (prof.get("role") or "").lower()
        extra = prof.get("extra_permissions") or {}
        if role in ("admin", "director") or extra.get("access_administrative") is True:
            if chat_id not in allowed_chats:
                allowed_chats.append(chat_id)
        if role == "director" or extra.get("is_acting_director") is True or str(prof.get("id") or "") in dir_ids:
            if chat_id not in director_chats:
                director_chats.append(chat_id)

    # Fallback กรณีตาราง profiles ติด RLS เมื่อใช้ anon key: ดึงจากตาราง teachers ที่มี telegram_chat_id
    for t in teachers:
        t_chat = str(t.get("telegram_chat_id") or "").strip()
        if not t_chat:
            continue
        t_name = f"{t.get('prefix') or ''}{t.get('first_name') or ''} {t.get('last_name') or ''}".strip()
        if t_chat not in profiles_by_chat:
            profiles_by_chat[t_chat] = {"display_name": t_name, "signature_url": ""}
        pos_dept = f"{t.get('position') or ''} {t.get('department') or ''}"
        if not allowed_chats or any(k in pos_dept for k in ("ผู้อำนวยการ", "ธุรการ", "สารบรรณ", "บริหารทั่วไป")):
            if t_chat not in allowed_chats:
                allowed_chats.append(t_chat)
        if "ผู้อำนวยการ" in pos_dept and t_chat not in director_chats:
            director_chats.append(t_chat)

    raw_group_id = settings.get("telegram_group_id") or ""
    group_parts = [p.strip() for p in raw_group_id.split("|")]
    proposal_group_id = (group_parts[1] if len(group_parts) > 1 and group_parts[1] else (group_parts[0] if group_parts else ""))

    proposal_targets: List[str] = []
    if proposal_group_id:
        proposal_targets.append(proposal_group_id)
    for dc in director_chats:
        if dc not in proposal_targets:
            proposal_targets.append(dc)

    if sb.allowed_env_chats:
        allowed_chats = list(sb.allowed_env_chats)

    return {
        "bot_token": settings.get("telegram_bot_token") or "",
        "gemini_key": settings.get("ai_cowork_api_key") or settings.get("gemini_api_key") or "",
        "gas_url": settings.get("gas_url") or settings.get("gas_webhook_url") or settings.get("google_script_url") or sb.default_gas_url,
        "teachers": teachers,
        "allowed_chats": allowed_chats,
        "director_chats": director_chats or allowed_chats,
        "proposal_targets": proposal_targets or allowed_chats,
        "profiles_by_chat": profiles_by_chat,
    }


def build_review_card(row: Dict[str, Any], mod_label: str = "หนังสือรอตรวจ") -> tuple[str, Dict[str, Any]]:
    att_count = len(row.get("attachment_urls") or [])
    att_note = f"📎 <b>ไฟล์แนบ:</b> {att_count} ไฟล์\n" if att_count > 0 else ""
    t_name = row.get("suggested_teacher_name")
    teacher_note = f"👤 <b>แนะผู้รับผิดชอบ:</b> {html.escape(str(t_name))}\n" if t_name else ""
    msg_text = (
        f"📥 <b>[{html.escape(str(mod_label))}] หนังสือเข้าใหม่</b>\n"
        f"🔢 <b>เลขหนังสือ:</b> {html.escape(str(row.get('doc_number') or '-'))}\n"
        f"📌 <b>เรื่อง:</b> {html.escape(str(row.get('subject') or '-'))}\n"
        f"🏢 <b>ผู้ส่ง:</b> {html.escape(str(row.get('sender_info') or '-'))}\n"
        f"{att_note}"
        f"🤖 <b>สรุปย่อ:</b> {html.escape(str(row.get('ai_summary') or '-'))}\n"
        f"{teacher_note}"
        f"\nกรุณาเลือกดำเนินการด้านล่างค่ะ 👇"
    )
    row_id = row["id"]
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ ลงรับเข้าระบบ", "callback_data": f"action=dist_accept&id={row_id}"},
                {"text": "⏭️ ไม่เกี่ยวข้อง (ข้าม)", "callback_data": f"action=dist_ignore&id={row_id}"},
            ],
            [{"text": "📄 ส่งไฟล์ให้อ่านในแชท", "callback_data": f"action=dist_files&id={row_id}"}],
        ]
    }
    return msg_text, keyboard


# ─── Core Sync & Queue Handlers ─────────────────────────────────────────
def sync_district_docs(sb: SupabaseRest, context, page, force_notify: bool = False, reply_chat_id: Optional[str] = None) -> None:
    ctx_data = fetch_runtime_context(sb)
    bot_token = ctx_data["bot_token"]
    target_chats = [reply_chat_id] if reply_chat_id else ctx_data["allowed_chats"]

    docs, active_ids_by_mod, truncated_mods = scrape_district_docs_with_state(page, context)
    reconcile_pending_docs(sb, page=page, pre_scraped_active=active_ids_by_mod, truncated_mods=truncated_mods)
    existing_rows = sb.select("district_doc_queue", "select=external_id")
    existing_ids = {r["external_id"] for r in existing_rows}

    new_count = 0
    sent_per_mod: Dict[str, int] = {}
    for d in docs:
        if d["external_id"] in existing_ids:
            continue
        mod_key = d.get("module", "tkk4")
        if sent_per_mod.get(mod_key, 0) >= 5:
            continue
        sent_per_mod[mod_key] = sent_per_mod.get(mod_key, 0) + 1

        ai_info = {"summary": d["subject"], "teacher_id": None, "teacher_name": None, "cover_end_page": 1}
        if d["main_pdf_url"] and d["main_pdf_url"].lower().endswith(".pdf"):
            try:
                pdf_bytes = download_via_browser(context, d["main_pdf_url"])
                ai_info = summarize_pdf_with_gemini(pdf_bytes, d["subject"], ctx_data["gemini_key"], ctx_data["teachers"])
                save_cover_end_page(d["external_id"], ai_info.get("cover_end_page", 1))
            except Exception as e:
                log.warning("อ่าน/สรุป PDF ไม่สำเร็จ (%s): %s", d["external_id"], e)

        inserted = sb.insert(
            "district_doc_queue",
            {
                "external_id": d["external_id"],
                "doc_number": d["doc_number"],
                "subject": d["subject"],
                "sender_info": d["sender_info"],
                "main_pdf_url": d["main_pdf_url"],
                "attachment_urls": d["attachment_urls"],
                "ai_summary": ai_info["summary"],
                "suggested_teacher_id": ai_info["teacher_id"],
                "suggested_teacher_name": ai_info["teacher_name"],
                "status": "pending_review",
            },
        )
        row = inserted[0]
        row_id = row["id"]
        new_count += 1

        mod_label = d.get("module_label", "หนังสือราชการเขต")
        msg_text, keyboard = build_review_card(row, mod_label)
        for cid in target_chats:
            send_telegram_message(bot_token, cid, msg_text, keyboard)

    if force_notify and new_count == 0 and target_chats:
        for cid in target_chats:
            send_telegram_message(bot_token, cid, "✅ ตรวจสอบเว็บเขตเรียบร้อยแล้ว ขณะนี้ไม่มีหนังสือเข้าใหม่เพิ่มเติมค่ะ")


def process_pending_actions(sb: SupabaseRest, context, page) -> None:
    ctx_data = fetch_runtime_context(sb)
    bot_token = ctx_data["bot_token"]

    # 1. check_now triggers from /check_docs
    checks = sb.select("district_doc_queue", "select=id,requested_by_chat_id&status=eq.check_now")
    for c in checks:
        sb.delete("district_doc_queue", f"id=eq.{c['id']}")
        try:
            sync_district_docs(sb, context, page, force_notify=True, reply_chat_id=c.get("requested_by_chat_id"))
        except Exception as e:
            if c.get("requested_by_chat_id"):
                send_telegram_message(bot_token, c["requested_by_chat_id"], f"❌ ตรวจสอบเว็บเขตไม่สำเร็จ: {e}")

    # 1.5 resend_pending_now triggers from /pending_docs
    resends = sb.select("district_doc_queue", "select=id,requested_by_chat_id&status=eq.resend_pending_now")
    for r_cmd in resends:
        sb.delete("district_doc_queue", f"id=eq.{r_cmd['id']}")
        cid = r_cmd.get("requested_by_chat_id")
        if not cid:
            continue
        matched_db, archived_web, web_warn = reconcile_pending_docs(sb, page=page)
        cleaned_total = matched_db + archived_web
        pending_rows = sb.select("district_doc_queue", "select=*&status=eq.pending_review&order=created_at.desc&limit=10")
        if not pending_rows:
            note = f" (ตัดรายการที่ลงรับ/จัดเก็บบนเว็บแล้ว {cleaned_total} ฉบับ)" if cleaned_total > 0 else ""
            warn_txt = f"\n⚠️ {html.escape(web_warn)}" if web_warn else ""
            send_telegram_message(bot_token, cid, f"✅ ขณะนี้ไม่มีหนังสือค้างรอตรวจในระบบค่ะ{note}{warn_txt}")
        else:
            if cleaned_total > 0 or web_warn:
                parts = []
                if cleaned_total > 0:
                    parts.append(f"🧹 ซิงค์สถานะแล้ว: ซ่อนรายการที่ลงรับ/จัดเก็บบนเว็บแล้ว <b>{cleaned_total}</b> ฉบับ (คงเหลือรอตรวจ {len(pending_rows)} ฉบับ)")
                if web_warn:
                    parts.append(f"⚠️ {html.escape(web_warn)}")
                send_telegram_message(bot_token, cid, "\n".join(parts))
            for p_row in pending_rows:
                msg_text, kb = build_review_card(p_row, "ค้างรอตรวจ")
                send_telegram_message(bot_token, cid, msg_text, kb)

    # 2. send_files_requested
    file_reqs = sb.select("district_doc_queue", "select=*&status=eq.send_files_requested")
    for row in file_reqs:
        cid = row.get("requested_by_chat_id")
        try:
            if row.get("main_pdf_url"):
                ext, mime = guess_ext_and_mime(row["main_pdf_url"])
                b = download_via_browser(context, row["main_pdf_url"])
                send_telegram_document(bot_token, cid, f"{row['external_id']}_main.{ext}", b, f"📄 หนังสือนำ: {row['doc_number']}", mime)
            for idx, att in enumerate(row.get("attachment_urls") or []):
                ext, mime = guess_ext_and_mime(att["url"])
                b = download_via_browser(context, att["url"])
                send_telegram_document(bot_token, cid, f"{row['external_id']}_att{idx+1}.{ext}", b, f"📎 {att.get('name', 'ไฟล์แนบ')}", mime)
            sb.update("district_doc_queue", f"id=eq.{row['id']}", {"status": "pending_review", "updated_at": datetime.now(timezone.utc).isoformat()})
        except Exception as e:
            log.error("ส่งไฟล์ล้มเหลว (%s): %s", row["id"], e)
            sb.update("district_doc_queue", f"id=eq.{row['id']}", {"status": "pending_review", "error_message": str(e)})
            send_telegram_message(bot_token, cid, f"❌ ส่งไฟล์ไม่สำเร็จ: {e}")

    # 3. accept_requested
    accept_reqs = sb.select("district_doc_queue", "select=*&status=eq.accept_requested")
    for row in accept_reqs:
        cid = row.get("requested_by_chat_id")
        try:
            existing_match = find_matching_incoming_docs(sb, [row]).get(row["id"])
            if existing_match:
                sb.update(
                    "district_doc_queue",
                    f"id=eq.{row['id']}",
                    {"status": "proposed", "incoming_doc_id": existing_match, "error_message": None, "updated_at": datetime.now(timezone.utc).isoformat()},
                )
                send_telegram_message(
                    bot_token,
                    cid,
                    f"ℹ️ หนังสือ <b>{html.escape(str(row.get('doc_number') or '-'))}</b> ถูกลงรับไว้ในระบบแล้วค่ะ ข้ามการลงรับซ้ำให้นะคะ",
                )
                continue

            now_th = now_bkk()
            now_be = now_th.year + 543
            now_date = now_th.strftime("%Y-%m-%d")
            now_time = now_th.strftime("%H:%M")

            # Next doc_sequence for current Buddhist year
            seq_rows = sb.select("incoming_docs", f"select=doc_sequence&doc_year=eq.{now_be}&order=doc_sequence.desc&limit=1")
            next_seq = (int(seq_rows[0]["doc_sequence"]) + 1) if seq_rows and seq_rows[0].get("doc_sequence") else 1

            # Download, stamp receipt + proposal, then upload main PDF to Google Drive
            main_drive_url = ""
            stamp_positions: Dict[str, Any] = {}
            if row.get("main_pdf_url"):
                raw_pdf = download_via_browser(context, row["main_pdf_url"])
                try:
                    stamped_pdf, stamp_positions = stamp_pdf_bytes(
                        raw_pdf,
                        {
                            "docNumber": str(next_seq),
                            "date": now_date,
                            "time": now_time,
                            "urgency": "ปกติ",
                            "summary": row.get("ai_summary") or row.get("subject") or "โปรดดูรายละเอียดตามหนังสือ",
                            "proposal": "เพื่อโปรดพิจารณาและมอบหมายผู้รับผิดชอบ",
                            "signer": "นายไพโรจน์ มากแก้ว",
                        },
                    )
                except Exception as stamp_err:
                    log.warning("ประทับตรา PDF ไม่สำเร็จ ใช้ไฟล์ต้นฉบับแทน: %s", stamp_err)
                    stamped_pdf = raw_pdf
                main_drive_url = upload_to_gas_drive(ctx_data["gas_url"], f"district_{row['external_id']}_main.pdf", stamped_pdf, now_be)

            att_drive_urls: List[str] = []
            for idx, att in enumerate(row.get("attachment_urls") or []):
                ext, mime = guess_ext_and_mime(att["url"])
                b = download_via_browser(context, att["url"])
                u = upload_to_gas_drive(ctx_data["gas_url"], f"district_{row['external_id']}_att{idx+1}.{ext}", b, now_be, mime)
                att_drive_urls.append(u)

            remark_obj = {
                "sender_doc_number": row.get("doc_number") or "",
                "proposal_summary": row.get("ai_summary") or "",
                "proposal_text": "เพื่อโปรดพิจารณาและมอบหมายผู้รับผิดชอบ",
                "stamp_page": 1,
                "receipt_pos": stamp_positions.get("receipt_pos"),
                "proposal_pos": stamp_positions.get("proposal_pos"),
                "suggested_teacher_id": row.get("suggested_teacher_id"),
                "suggested_teacher_name": row.get("suggested_teacher_name"),
                "source": "district_auto_sync",
                "stamped_proposal": False,
                "external_id": row.get("external_id"),
            }

            mod_name, _, _ = parse_external_id(row.get("external_id", ""))
            from_agency_val = (
                (row.get("sender_info") or "สถานศึกษา").split("โทร")[0].strip()
                if mod_name == "tkk7"
                else "สพป.พัทลุง เขต 2"
            )
            inc_rows = sb.insert(
                "incoming_docs",
                {
                    "doc_number": str(next_seq),
                    "from_agency": from_agency_val or "สพป.พัทลุง เขต 2",
                    "subject": row.get("subject") or "-",
                    "doc_date": now_date,
                    "urgency": "ปกติ",
                    "suggested_assignee_id": row.get("suggested_teacher_id"),
                    "remark": json.dumps(remark_obj, ensure_ascii=False),
                    "file_url": main_drive_url,
                    "attachment_urls": att_drive_urls,
                    "status": "waiting_proposal",
                    "doc_year": now_be,
                    "doc_sequence": next_seq,
                },
            )
            inc_id = inc_rows[0]["id"] if inc_rows else None

            archived = False
            archive_warn = ""
            try:
                archived = click_archive_on_district_web(page, row["external_id"], context=context)
            except Exception as arch_err:
                log.warning("กดจัดเก็บบนเว็บเขตไม่สำเร็จ: %s", arch_err)
                archive_warn = f"⚠️ ยังไม่ได้จัดเก็บบนเว็บเขตให้อัตโนมัติ ({html.escape(str(arch_err))})"

            sb.update(
                "district_doc_queue",
                f"id=eq.{row['id']}",
                {"status": "accepted", "incoming_doc_id": inc_id, "updated_at": datetime.now(timezone.utc).isoformat()},
            )
            arch_txt = archive_warn or ("และกดจัดเก็บบนเว็บเขตเรียบร้อยแล้ว" if archived else "(ไม่พบปุ่มจัดเก็บบนเว็บเขต อาจจัดเก็บไปแล้ว)")
            propose_kb = {
                "inline_keyboard": [
                    [
                        {"text": "📨 เสนอ ผอ. ทันที", "callback_data": f"action=dist_propose&id={row['id']}"},
                        {"text": "✏️ แก้ไขสรุปย่อ", "callback_data": f"action=dist_edit_sum&id={row['id']}"},
                    ]
                ]
            }
            send_telegram_message(
                bot_token,
                cid,
                f"✅ <b>ลงรับหนังสือเรียบร้อย!</b>\n🔢 เลขที่รับ: <b>{next_seq}/{now_be}</b>\n📌 เรื่อง: {row['subject']}\n📎 ไฟล์แนบ: {len(att_drive_urls)} ไฟล์\n🗂️ {arch_txt}\n\nต้องการส่งเสนอ ผอ. เกษียณสั่งการต่อเลยไหมคะ?",
                propose_kb,
            )
        except Exception as e:
            log.error("ลงรับหนังสือล้มเหลว (%s): %s", row["id"], e)
            sb.update("district_doc_queue", f"id=eq.{row['id']}", {"status": "error", "error_message": str(e)})
            send_telegram_message(bot_token, cid, f"❌ ลงรับหนังสือไม่สำเร็จ: {e}")

    # 4. propose_requested และ propose_all_now
    def execute_propose_for_row(row: Dict[str, Any], cid: Optional[str], notify_requester: bool = True) -> int:
        inc_id = row.get("incoming_doc_id")
        if not inc_id:
            raise RuntimeError("ไม่พบรหัสหนังสือรับ (incoming_doc_id)")
        inc_list = sb.select("incoming_docs", f"select=*&id=eq.{inc_id}&limit=1")
        if not inc_list:
            raise RuntimeError("ไม่พบข้อมูลหนังสือใน incoming_docs")
        inc = inc_list[0]

        now_th = now_bkk()
        now_be = inc.get("doc_year") or (now_th.year + 543)
        now_date = inc.get("doc_date") or now_th.strftime("%Y-%m-%d")
        now_time = now_th.strftime("%H:%M")

        proposer = ctx_data["profiles_by_chat"].get(str(cid or ""), {})
        proposer_name = proposer.get("display_name") or "นายไพโรจน์ มากแก้ว"
        proposer_sig_url = proposer.get("signature_url") or ""

        raw_pdf = download_via_browser(context, row["main_pdf_url"])
        cleaned_pdf_for_detect = strip_trailing_blank_pages(raw_pdf)
        cover_end_page = get_cover_end_page(row["external_id"], cleaned_pdf_for_detect)

        stamped_pdf, stamp_positions = stamp_pdf_bytes(
            cleaned_pdf_for_detect,
            {
                "docNumber": str(inc.get("doc_number") or "1"),
                "date": now_date,
                "time": now_time,
                "urgency": inc.get("urgency") or "ปกติ",
                "summary": row.get("ai_summary") or inc.get("subject") or "โปรดดูรายละเอียดตามหนังสือ",
                "proposal": "เพื่อโปรดพิจารณาและมอบหมายผู้รับผิดชอบ",
                "signer": proposer_name,
                "signatureUrl": proposer_sig_url,
                "includeProposal": True,
                "proposalPage": cover_end_page,
            },
        )
        proposed_url = upload_to_gas_drive(
            ctx_data["gas_url"],
            f"district_{row['external_id']}_proposed.pdf",
            stamped_pdf,
            int(now_be),
        )

        remark_obj: Dict[str, Any] = {}
        try:
            if inc.get("remark"):
                remark_obj = json.loads(inc["remark"]) if isinstance(inc["remark"], str) else inc["remark"]
        except Exception:
            remark_obj = {}

        prop_page = stamp_positions.get("proposalPage", 1)
        remark_obj.update(
            {
                "stamp_page": prop_page,
                "director_stamp_page": prop_page,
                "receipt_pos": stamp_positions.get("receipt_pos"),
                "proposal_pos": stamp_positions.get("proposal_pos"),
                "director_pos": stamp_positions.get("director_pos"),
                "stamped_proposal": True,
            }
        )

        sb.update(
            "incoming_docs",
            f"id=eq.{inc_id}",
            {
                "file_url": proposed_url,
                "status": "pending",
                "remark": json.dumps(remark_obj, ensure_ascii=False),
            },
        )
        sb.update(
            "district_doc_queue",
            f"id=eq.{row['id']}",
            {"status": "proposed", "updated_at": datetime.now(timezone.utc).isoformat()},
        )

        dir_buttons = []
        if row.get("suggested_teacher_id") and row.get("suggested_teacher_name"):
            dir_buttons.append(
                [{"text": f"✅ มอบหมาย {row['suggested_teacher_name']} ทันที", "callback_data": f"action=sm_asg&id={inc_id}"}]
            )
        dir_buttons.append([{"text": "✍️ เกษียณสั่งการ / มอบหมาย", "callback_data": f"action=start_assign&id={inc_id}"}])

        att_urls = inc.get("attachment_urls") or []
        att_lines = "".join(f"\n   🔹 <a href=\"{u}\">ไฟล์แนบที่ {i+1}</a>" for i, u in enumerate(att_urls))
        dir_msg = (
            f"🟢 <b>[ปกติ] เสนอหนังสือรอเกษียณ</b>\n"
            f"🔢 <b>เลขที่รับ:</b> {html.escape(str(inc.get('doc_number')))}/{now_be}\n"
            f"🏢 <b>จาก:</b> {html.escape(str(inc.get('from_agency')))}\n"
            f"📌 <b>เรื่อง:</b> {html.escape(str(inc.get('subject')))}\n"
            f"📝 <b>สรุป:</b> {html.escape(str(row.get('ai_summary') or '-'))}\n"
            f"📄 <a href=\"{proposed_url}\">เปิดดูหนังสือ (ประทับตราเสนอแล้ว)</a>"
            f"{att_lines}"
        )
        for d_cid in ctx_data["proposal_targets"]:
            send_telegram_message(bot_token, d_cid, dir_msg, {"inline_keyboard": dir_buttons})

        if notify_requester and cid:
            send_telegram_message(
                bot_token,
                cid,
                f"📨 <b>เสนอ ผอ. เรียบร้อยแล้วค่ะ!</b>\nประทับตราเสนอที่หน้า {prop_page} (มุมซ้ายล่าง) และส่งแจ้งเตือน ผอ. เกษียณสั่งการใน Telegram แล้ว",
            )
        return prop_page

    propose_reqs = sb.select("district_doc_queue", "select=*&status=eq.propose_requested")
    for row in propose_reqs:
        cid = row.get("requested_by_chat_id")
        try:
            execute_propose_for_row(row, cid, notify_requester=True)
        except Exception as e:
            log.error("เสนอ ผอ. ล้มเหลว (%s): %s", row["id"], e)
            sb.update("district_doc_queue", f"id=eq.{row['id']}", {"status": "error", "error_message": str(e)})
            send_telegram_message(bot_token, cid, f"❌ เสนอ ผอ. ไม่สำเร็จ: {e}")

    propose_all_cmds = sb.select("district_doc_queue", "select=id,requested_by_chat_id&status=eq.propose_all_now")
    for p_cmd in propose_all_cmds:
        sb.delete("district_doc_queue", f"id=eq.{p_cmd['id']}")
        cid = p_cmd.get("requested_by_chat_id")
        accepted_rows = sb.select("district_doc_queue", "select=*&status=eq.accepted&order=created_at.asc")
        if not accepted_rows:
            send_telegram_message(bot_token, cid, "✅ ขณะนี้ไม่มีหนังสือที่ลงรับไว้รอเสนอ ผอ. ค่ะ")
            continue
        ok_count = 0
        fail_count = 0
        for a_row in accepted_rows:
            try:
                execute_propose_for_row(a_row, cid, notify_requester=False)
                ok_count += 1
            except Exception as e:
                fail_count += 1
                log.error("เสนอ ผอ. หลายฉบับล้มเหลว (%s): %s", a_row["id"], e)
                sb.update("district_doc_queue", f"id=eq.{a_row['id']}", {"status": "error", "error_message": str(e)})
        send_telegram_message(
            bot_token,
            cid,
            f"📨 <b>เสนอ ผอ. พร้อมกันเรียบร้อยแล้วค่ะ!</b>\n✅ สำเร็จ: <b>{ok_count}</b> ฉบับ"
            + (f"\n❌ ล้มเหลว: <b>{fail_count}</b> ฉบับ" if fail_count else ""),
        )

    # 5. ignore_requested
    ignore_reqs = sb.select("district_doc_queue", "select=*&status=eq.ignore_requested")
    for row in ignore_reqs:
        cid = row.get("requested_by_chat_id")
        try:
            archived = click_archive_on_district_web(page, row["external_id"], context=context)
            sb.update(
                "district_doc_queue",
                f"id=eq.{row['id']}",
                {"status": "ignored", "updated_at": datetime.now(timezone.utc).isoformat()},
            )
            arch_txt = "และกดจัดเก็บบนเว็บเขตเรียบร้อยแล้ว" if archived else "(ไม่พบปุ่มจัดเก็บบนเว็บเขต)"
            send_telegram_message(bot_token, cid, f"⏭️ <b>ข้ามเรื่องนี้แล้ว:</b> {row['subject']}\n🗂️ {arch_txt}")
        except Exception as e:
            log.error("ข้าม/จัดเก็บล้มเหลว (%s): %s", row["id"], e)
            sb.update("district_doc_queue", f"id=eq.{row['id']}", {"status": "error", "error_message": str(e)})
            send_telegram_message(bot_token, cid, f"❌ กดจัดเก็บไม่สำเร็จ: {e}")


HEARTBEAT_EXTERNAL_ID = "__watcher_heartbeat__"


def touch_heartbeat(sb: SupabaseRest, source: str = "local") -> None:
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = sb.select("district_doc_queue", f"select=id&external_id=eq.{HEARTBEAT_EXTERNAL_ID}")
        if rows:
            sb.update("district_doc_queue", f"id=eq.{rows[0]['id']}", {"status": "heartbeat", "subject": source, "updated_at": now_iso})
        else:
            sb.insert(
                "district_doc_queue",
                {
                    "external_id": HEARTBEAT_EXTERNAL_ID,
                    "doc_number": "-",
                    "subject": source,
                    "sender_info": "system",
                    "status": "heartbeat",
                    "updated_at": now_iso,
                },
            )
    except Exception as e:
        log.warning("Heartbeat update warning: %s", e)


def is_primary_alive(sb: SupabaseRest, max_age_sec: int = 300) -> bool:
    try:
        rows = sb.select("district_doc_queue", f"select=subject,updated_at&external_id=eq.{HEARTBEAT_EXTERNAL_ID}")
        if not rows:
            return False
        row = rows[0]
        if row.get("subject") != "local":
            return False
        updated_str = (row.get("updated_at") or "").replace("Z", "+00:00")
        if not updated_str:
            return False
        dt = datetime.fromisoformat(updated_str)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
        return age <= max_age_sec
    except Exception as e:
        log.warning("Heartbeat check warning: %s", e)
        return False


# ─── Entrypoint ─────────────────────────────────────────────────────────
def main():
    global CDP_PORT, CDP_URL, USER_DATA_DIR, META_CACHE_PATH
    global OFFICE_USERNAME_CFG, OFFICE_PASSWORD_CFG, OFFICE_CATEGORY_CFG, OFFICE_YEAR_CFG, _LAST_LOGIN_ALERT_TS
    parser = argparse.ArgumentParser(description="District Watcher (Multi-School)")
    parser.add_argument("--once", action="store_true", help="เช็ก 1 รอบแล้วจบ")
    parser.add_argument("--headless", action="store_true", help="รัน Headless Chromium + Auto-Login (สำหรับ Cloud Backup)")
    parser.add_argument("--backup-only", action="store_true", help="ทำงานเฉพาะเมื่อเครื่องหลักออฟไลน์เกิน 5 นาที")
    parser.add_argument("--office-user", type=str, default=os.getenv("OFFICE_USERNAME", ""), help="Username เว็บเขต")
    parser.add_argument("--office-pass", type=str, default=os.getenv("OFFICE_PASSWORD", ""), help="Password เว็บเขต")
    parser.add_argument("--port", type=int, default=9223, help="Chrome CDP Port (default: 9223)")
    parser.add_argument("--profile-dir", type=str, default=USER_DATA_DIR, help="Chrome user-data-dir path")
    parser.add_argument("--env-file", type=str, default="", help="Path to school .env file")
    parser.add_argument("--school-name", type=str, default="บ้านควนโคกยา", help="School label for logs")
    args = parser.parse_args()

    CDP_PORT = args.port
    CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
    USER_DATA_DIR = args.profile_dir
    if CDP_PORT != 9223:
        META_CACHE_PATH = PROJECT_ROOT / "scripts" / f"district_meta_cache_{CDP_PORT}.json"

    cfg = load_supabase_config(args.env_file or None)
    OFFICE_USERNAME_CFG = (args.office_user or cfg.get("office_user") or "").strip()
    OFFICE_PASSWORD_CFG = (args.office_pass or cfg.get("office_pass") or "").strip()
    OFFICE_CATEGORY_CFG = (cfg.get("office_category") or "").strip()
    OFFICE_YEAR_CFG = (cfg.get("office_year") or "").strip()
    if not cfg["url"] or not cfg["key"]:
        log.error("[%s] ไม่พบ SUPABASE_URL หรือ Key ใน .env*", args.school_name)
        sys.exit(1)

    sb = SupabaseRest(cfg["url"], cfg["key"], cfg.get("gas_url", ""), cfg.get("allowed_env_chats", ""))

    if args.backup_only and is_primary_alive(sb, max_age_sec=300):
        log.info("[%s] เครื่องหลักยังออนไลน์อยู่ (Heartbeat <= 5 นาที) ข้ามโหมดสำรองค่ะ", args.school_name)
        return

    last_auto_sync = 0.0
    last_heartbeat = 0.0
    AUTO_SYNC_INTERVAL_SEC = 900  # 15 นาที
    HEARTBEAT_INTERVAL_SEC = 60   # 1 นาที

    with sync_playwright() as p:
        browser, context, page = get_active_page(p, headless=args.headless, office_user=OFFICE_USERNAME_CFG, office_pass=OFFICE_PASSWORD_CFG)
        try:
            if args.once:
                if not args.headless:
                    touch_heartbeat(sb, "local")
                process_pending_actions(sb, context, page)
                sync_district_docs(sb, context, page, force_notify=False)
                return

            log.info("เริ่มทำงาน District Watcher (เช็กคิวทุก 5 วิ / เช็กเว็บเขตทุก 15 นาที)...")
            while True:
                try:
                    now = time.time()
                    if not args.headless and now - last_heartbeat >= HEARTBEAT_INTERVAL_SEC:
                        touch_heartbeat(sb, "local")
                        last_heartbeat = now
                    process_pending_actions(sb, context, page)
                    if now - last_auto_sync >= AUTO_SYNC_INTERVAL_SEC:
                        sync_district_docs(sb, context, page, force_notify=False)
                        last_auto_sync = now
                        _LAST_LOGIN_ALERT_TS = 0.0
                except Exception as e:
                    err_str = str(e)
                    log.error("Loop warning: %s", err_str)
                    if "Session เว็บเขตหมดอายุ" in err_str:
                        now_ts = time.time()
                        last_auto_sync = now_ts
                        if now_ts - _LAST_LOGIN_ALERT_TS >= 3600:
                            try:
                                ctx_alert = fetch_runtime_context(sb)
                                for cid in ctx_alert.get("allowed_chats") or []:
                                    send_telegram_message(
                                        ctx_alert.get("bot_token", ""),
                                        cid,
                                        f"🔐 <b>Session เว็บเขตหมดอายุ ({html.escape(args.school_name)})</b>\n"
                                        "กรุณาล็อกอินในหน้าต่าง Chrome (My Office เขต 2) อีกครั้ง เพื่อให้บอทเช็กหนังสือเข้าอัตโนมัติได้ต่อค่ะ",
                                    )
                                _LAST_LOGIN_ALERT_TS = now_ts
                            except Exception as alert_err:
                                log.warning("ส่งแจ้งเตือน Session หมดอายุไม่สำเร็จ: %s", alert_err)
                    else:
                        try:
                            browser, context, page = get_active_page(p, headless=args.headless, office_user=OFFICE_USERNAME_CFG, office_pass=OFFICE_PASSWORD_CFG)
                        except Exception:
                            pass
                time.sleep(5)
        finally:
            if args.headless:
                try:
                    browser.close()
                except Exception:
                    pass


if __name__ == "__main__":
    main()
