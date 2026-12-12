import os
import io
import re
import sys
import json
import time
import requests
from datetime import datetime
from PIL import Image
from playwright.sync_api import sync_playwright

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

# ======================================================================
#  CONFIG (must match AutoApp.py)
# ======================================================================
DRIVE_FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "1edCJklkyUp4UtZl3zOh-HNsYOMmw8hsc")
SHEET_NAME = "general_applications"
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/spreadsheets",
]
DOWNLOAD_DIR = "downloads"

# Sheet columns written by AutoApp.py (0-based list index -> column letter)
COL_STATUS = "AH"   # OAS Status  (PENDING / IN PROGRESS / DRAFT SAVED / FAILED ...)
COL_UPDATED = "AI"  # OAS Updated (timestamp + detail)
EXTRA_HEADERS = [
    "Bahagian A Maklumat (JSON)", "Bahagian B Maklumat (JSON)", "Bahagian D Maklumat (JSON)",
    "OAS Status", "OAS Updated",
]  # written to AE1:AI1 if the header row does not have them yet


# ======================================================================
#  SCREENSHOT HELPER (unchanged)
# ======================================================================
def resize_screenshot_to_limit(image_path, max_size_kb=600):
    """Resizes and compresses an image until it is under max_size_kb (600KB)."""
    if not os.path.exists(image_path):
        return

    max_bytes = max_size_kb * 1024
    if os.path.getsize(image_path) <= max_bytes:
        return

    print(f"Compressing {image_path} to be under {max_size_kb}KB...")
    try:
        with Image.open(image_path) as img:
            # Convert RGBA to RGB if saving as JPEG
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")

            quality = 95
            img.save(image_path, "JPEG", quality=quality)

            while os.path.getsize(image_path) > max_bytes and quality > 10:
                quality -= 10
                img.save(image_path, "JPEG", quality=quality)

            # If still too large, downscale dimensions
            scale = 0.9
            while os.path.getsize(image_path) > max_bytes and scale > 0.1:
                new_width = int(img.width * scale)
                new_height = int(img.height * scale)
                resized_img = img.resize((new_width, new_height), Image.Resampling.LANCZOS)
                resized_img.save(image_path, "JPEG", quality=quality)
                scale -= 0.1

        print(f"Successfully compressed {image_path} to {os.path.getsize(image_path) / 1024:.2f}KB")
    except Exception as e:
        print(f"Error compressing screenshot {image_path}: {e}")


# ======================================================================
#  CAPTCHA (unchanged)
# ======================================================================
def ask_ollama_to_solve_captcha(image_path):
    print("Sending CAPTCHA image to lightweight Ollama vision model (moondream)...")
    url = "http://localhost:11434/api/generate"

    payload = {
        "model": "moondream",
        "prompt": "Read the numbers in this image. Output only the digits, with no extra text or spaces.",
        "images": [get_base64_image(image_path)],
        "stream": False,
        "options": {
            "temperature": 0.0,
            "num_predict": 10
        }
    }

    try:
        response = requests.post(url, json=payload, timeout=60)
        if response.status_code == 200:
            result = response.json().get("response", "").strip()
            clean_text = "".join(c for c in result if c.isalnum())
            print(f"Ollama successfully read CAPTCHA: '{clean_text}'")
            return clean_text
        else:
            print(f"Ollama API error: {response.text}")
            return ""
    except Exception as e:
        print(f"Failed to connect to local Ollama: {e}")
        return ""

def get_base64_image(image_path):
    import base64
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode('utf-8')


# ======================================================================
#  GOOGLE DRIVE / SHEETS  (reads the application submitted from Streamlit)
# ======================================================================
def get_google_services():
    """Uses the SAME OAuth client as the Streamlit app (needed for the drive.file scope)."""
    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    refresh_token = os.environ.get("GOOGLE_REFRESH_TOKEN")
    if not (client_id and client_secret and refresh_token):
        raise ValueError("GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN must be set.")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=GOOGLE_SCOPES,
    )
    creds.refresh(Request())
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    return drive, sheets

def find_sheet_id(drive):
    sheet_id = (os.environ.get("SHEET_ID") or "").strip()
    if sheet_id:
        return sheet_id
    query = (f"'{DRIVE_FOLDER_ID}' in parents and name = '{SHEET_NAME}' and "
             "mimeType = 'application/vnd.google-apps.spreadsheet' and trashed = false")
    resp = drive.files().list(q=query, fields="files(id, name)",
                              includeItemsFromAllDrives=True, supportsAllDrives=True).execute()
    files = resp.get("files", [])
    return files[0]["id"] if files else None

def parse_json_cell(cell, default=None):
    if default is None:
        default = {}
    try:
        return json.loads(cell) if cell else default
    except Exception:
        return default

def load_application(sheets, sheet_id, row_number):
    """Returns (row_number, application dict). If row_number is empty (scheduled run),
    picks the first row whose OAS Status is PENDING."""
    result = sheets.spreadsheets().values().get(spreadsheetId=sheet_id, range="A:AI").execute()
    rows = result.get("values", [])
    if len(rows) <= 1:
        return None, None

    if row_number:
        idx = int(row_number) - 1
        if idx < 1 or idx >= len(rows):
            print(f"Row {row_number} does not exist in the sheet.")
            return None, None
    else:
        idx = None
        for i, r in enumerate(rows[1:], start=1):
            status = r[33].strip().upper() if len(r) > 33 and r[33] else ""
            if status == "PENDING":
                idx = i
                break
        if idx is None:
            print("No PENDING application found.")
            return None, None

    r = rows[idx] + [""] * (35 - len(rows[idx]))
    app = {
        "project_name": r[1], "negeri": r[2], "pbt": r[3], "poskod": r[4], "daerah": r[5],
        "mukim": r[6], "kawasan": r[7], "taman_tempat": r[8], "jalan": r[9], "no_lot": r[10],
        "hak_milik": r[11], "kedudukan_premis": r[12],
        "evcs_models": parse_json_cell(r[23], []),
        "summary_pdf_link": r[24],
        "bahagian_c": parse_json_cell(r[25]),
        "bahagian_c_kompeten": parse_json_cell(r[26]),
        "bahagian_e": parse_json_cell(r[27]),
        "bahagian_f": parse_json_cell(r[28]),
        "bahagian_g": parse_json_cell(r[29]),
        "bahagian_a": parse_json_cell(r[30]),
        "bahagian_b": parse_json_cell(r[31]),
        "bahagian_d": parse_json_cell(r[32]),
    }
    return idx + 1, app

def set_status(sheets, sheet_id, row_number, status, detail=""):
    """Writes the result back to the sheet so you can see what happened."""
    if not (sheets and sheet_id and row_number):
        return
    stamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    try:
        sheets.spreadsheets().values().update(
            spreadsheetId=sheet_id, range=f"{COL_STATUS}{row_number}:{COL_UPDATED}{row_number}",
            valueInputOption="RAW", body={"values": [[status, f"{stamp} {detail}".strip()]]},
        ).execute()
        sheets.spreadsheets().values().update(
            spreadsheetId=sheet_id, range="AE1:AI1",
            valueInputOption="RAW", body={"values": [EXTRA_HEADERS]},
        ).execute()
        print(f"Sheet status row {row_number}: {status}")
    except Exception as e:
        print(f"Could not write status to sheet: {e}")

def drive_id_from_link(link):
    if not link:
        return None
    m = re.search(r"/d/([A-Za-z0-9_-]+)", link) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", link)
    return m.group(1) if m else None

def download_drive_file(drive, link, dest_dir=DOWNLOAD_DIR):
    file_id = drive_id_from_link(link)
    if not file_id:
        return None
    os.makedirs(dest_dir, exist_ok=True)
    try:
        meta = drive.files().get(fileId=file_id, fields="name", supportsAllDrives=True).execute()
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", meta.get("name", file_id))
        path = os.path.join(dest_dir, f"{file_id[:8]}_{safe}")
        request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
        with io.FileIO(path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        return path
    except Exception as e:
        print(f"Could not download {link}: {e}")
        return None

def prepare_documents(drive, app):
    """Downloads every Bahagian C document from Google Drive. Returns {doc_key: local_path}."""
    docs = {}
    for key, info in (app.get("bahagian_c") or {}).items():
        link = (info or {}).get("file_link")
        if link and link != "Tiada":
            path = download_drive_file(drive, link)
            if path:
                docs[key] = path
    comp = app.get("bahagian_c_kompeten") or {}
    for key in ("surat_jurutera", "surat_penjaga"):
        link = comp.get(key)
        if link and link != "Tiada":
            path = download_drive_file(drive, link)
            if path:
                docs[f"kompeten_{key}"] = path
    print(f"Downloaded {len(docs)} document(s) from Google Drive.")
    return docs


# ======================================================================
#  FORM-FILLING HELPERS (label based, so they survive layout changes)
# ======================================================================
def _xp(text):
    return text.replace('"', "'")

def _visible_matches(loc, limit=12):
    out = []
    try:
        total = min(loc.count(), limit)
        for i in range(total):
            item = loc.nth(i)
            try:
                if item.is_visible():
                    out.append(item)
            except Exception:
                pass
    except Exception:
        pass
    return out

def _find_field(page, label, tail, index=0):
    """Finds a form control for a label: first via accessible label, then the first matching
    control that FOLLOWS the label text in the page. `index` picks the n-th visible match."""
    strategies = []
    try:
        strategies.append(page.get_by_label(label, exact=False))
    except Exception:
        pass
    strategies.append(page.locator(f'xpath=//*[contains(normalize-space(text()), "{_xp(label)}")]/following::{tail}[1]'))
    for loc in strategies:
        matches = _visible_matches(loc)
        if len(matches) > index:
            return matches[index]
    return None

TEXT_INPUT = 'input[not(@type="hidden") and not(@type="file") and not(@type="checkbox") and not(@type="radio") and not(@type="button") and not(@type="submit")]'

def fill_by_label(page, label, value, index=0):
    if value is None or str(value).strip() == "":
        return False
    field = _find_field(page, label, f"*[self::textarea or self::{TEXT_INPUT}]", index)
    if not field:
        print(f"  [skip] field not found: {label}")
        return False
    try:
        field.fill(str(value), timeout=4000)
        print(f"  [ok] {label} = {str(value)[:40]}")
        return True
    except Exception as e:
        print(f"  [fail] {label}: {e}")
        return False

def fill_date_by_label(page, label, iso_value, index=0):
    """AutoApp stores YYYY-MM-DD, the portal normally expects DD/MM/YYYY."""
    if not iso_value:
        return False
    try:
        value = datetime.strptime(str(iso_value)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except Exception:
        value = str(iso_value)
    return fill_by_label(page, label, value, index)

def select_by_label(page, label, value, index=0):
    if not value or str(value).startswith("---"):
        return False
    field = _find_field(page, label, "select", index)
    if not field:
        print(f"  [skip] dropdown not found: {label}")
        return False
    for kwargs in ({"label": str(value)}, {"value": str(value)}):
        try:
            field.select_option(timeout=3000, **kwargs)
            print(f"  [ok] {label} = {value}")
            return True
        except Exception:
            continue
    try:  # partial text match as a last resort
        options = field.locator("option").all_inner_texts()
        for opt in options:
            if str(value).lower() in opt.lower():
                field.select_option(label=opt, timeout=3000)
                print(f"  [ok] {label} = {opt}")
                return True
    except Exception:
        pass
    print(f"  [fail] option '{value}' not found in {label}")
    return False

def check_by_text(page, text, state=True):
    """Ticks a checkbox/radio whose label text contains `text` (works for the box before or after the text)."""
    candidates = [
        page.get_by_label(text, exact=False),
        page.locator(f'xpath=//*[contains(normalize-space(text()), "{_xp(text)}")]/preceding::input[@type="checkbox" or @type="radio"][1]'),
        page.locator(f'xpath=//*[contains(normalize-space(text()), "{_xp(text)}")]/following::input[@type="checkbox" or @type="radio"][1]'),
    ]
    for loc in candidates:
        matches = _visible_matches(loc)
        if matches:
            try:
                if state:
                    matches[0].check(force=True, timeout=3000)
                else:
                    matches[0].uncheck(force=True, timeout=3000)
                print(f"  [ok] tick: {text[:50]}")
                return True
            except Exception:
                continue
    print(f"  [skip] checkbox/radio not found: {text[:50]}")
    return False

def upload_by_label(page, label, path, index=0):
    if not path or not os.path.exists(path):
        return False
    label = label.lstrip("*").strip()[:60]
    loc = page.locator(f'xpath=//*[contains(normalize-space(text()), "{_xp(label)}")]/following::input[@type="file"][1]')
    try:
        if loc.count() == 0:
            print(f"  [skip] upload box not found: {label}")
            return False
        loc.nth(index).set_input_files(path, timeout=15000)
        print(f"  [ok] uploaded {os.path.basename(path)} -> {label}")
        time.sleep(1)
        return True
    except Exception as e:
        print(f"  [fail] upload {label}: {e}")
        return False

def fill_table_row(page, row_label, values):
    """For the Pembekalan table: finds the row by its description and fills its inputs in order."""
    row = page.locator(f'tr:has-text("{_xp(row_label.lstrip("*"))}")').first
    try:
        if row.count() == 0:
            print(f"  [skip] table row not found: {row_label}")
            return
        inputs = row.locator('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])')
        for i, v in enumerate(values):
            if v not in (None, "") and i < inputs.count():
                inputs.nth(i).fill(str(v), timeout=3000)
        print(f"  [ok] table row: {row_label[:40]}")
    except Exception as e:
        print(f"  [fail] table row {row_label[:40]}: {e}")


# ======================================================================
#  PER-SECTION FILLERS  (Bahagian A - G)
# ======================================================================
def fill_bahagian_a(page, app, docs):
    info = (app.get("bahagian_a") or {}).get("maklumat_pemohon", "")
    if info:
        fill_by_label(page, "Maklumat Pemohon", info)

def fill_bahagian_b(page, app, docs):
    b = app.get("bahagian_b") or {}
    if not b:
        print("  No Bahagian B data saved.")
        return
    if b.get("pengagihan"):
        check_by_text(page, "Pengagihan")
    fill_by_label(page, "Jumlah keupayaan sistem pengagihan", b.get("jumlah_keupayaan_kw"))
    fill_by_label(page, "Kehendak Maksimum", b.get("kehendak_maksimum_kw"))

    punca = b.get("punca_bekalan", "")
    if punca.startswith("Lain-lain"):
        check_by_text(page, "Lain-lain")
        fill_by_label(page, "Nyatakan", b.get("punca_bekalan_lain"))
    elif punca:
        check_by_text(page, punca)

    fill_by_label(page, "Caj kehendak maksimum", b.get("tarif_kehendak_max"))
    fill_by_label(page, "Caj bekalan puncak", b.get("tarif_puncak"))
    fill_by_label(page, "Caj bekalan luar puncak", b.get("tarif_luar_puncak"))
    fill_by_label(page, "Jumlah tenaga elektrik dibeli sebulan", b.get("jumlah_tenaga_sebulan"))
    fill_by_label(page, "Bilangan Incomers", b.get("bilangan_incomers"))
    fill_by_label(page, "Nama Pencawang", b.get("nama_pencawang"))
    fill_by_label(page, "Voltan punca bekalan", b.get("voltan_punca_bekalan"))
    fill_by_label(page, "Voltan pengagihan", b.get("voltan_pengagihan"))

    for item in b.get("sistem_agihan", []):
        check_by_text(page, "Lain-lain" if item.startswith("Lain-lain") else item)

    fill_by_label(page, "Loji Janakuasa Tunggusedia", b.get("loji_janakuasa"))
    fill_by_label(page, "Caj sambungan", b.get("caj_sambungan"))

    for row in b.get("pembekalan", []):
        fill_table_row(page, row.get("Butiran", ""), [row.get("Industri"), row.get("Komersial"), row.get("Domestik")])

# Documents whose portal text differs from the key saved by AutoApp
DOC_LABEL_OVERRIDES = {
    "Ringkasan_1_Maklumat_Aktiviti": "Merangkumi maklumat aktiviti",
    "Ringkasan_2_Justifikasi_Pindaan": "Bagi permohonan pindaan lesen",
    "Kewangan_4_Project_Financial_Run": "Project Financial Run",
    "Kewangan_5_Simple_Financial_Analysis": "Simple Financial Analysis",
}

def fill_bahagian_c(page, app, docs):
    # 1) uploaded documents + "Salinan Fotokopi" tick
    for key, info in (app.get("bahagian_c") or {}).items():
        path = docs.get(key)
        if not path:
            continue
        label = DOC_LABEL_OVERRIDES.get(key)
        if not label:
            parts = key.split("_", 2)
            label = parts[2] if len(parts) == 3 else key
        if upload_by_label(page, label, path) and (info or {}).get("salinan_fotokopi"):
            check_by_text(page, "Salinan Fotokopi")

    # 2) competent persons (1st visible set = Jurutera, 2nd = Penjaga Jentera)
    comp = app.get("bahagian_c_kompeten") or {}
    for idx, person in enumerate(("jurutera", "penjaga")):
        p = comp.get(person) or {}
        if not any(p.values()):
            continue
        print(f"  Competent person: {person}")
        fill_by_label(page, "No. MyKad", p.get("mykad"), idx)
        fill_by_label(page, "Nama", p.get("nama"), idx)
        fill_by_label(page, "No. Perakuan", p.get("perakuan"), idx)
        fill_by_label(page, "Kategori/Sekatan", p.get("kategori"), idx)
        fill_date_by_label(page, "Tarikh Tamat", p.get("tarikh_tamat"), idx)
        fill_by_label(page, "Alamat", p.get("alamat"), idx)

    # 3) appointment letters
    upload_by_label(page, "Surat Pelantikan Jurutera Elektrik Kompeten", docs.get("kompeten_surat_jurutera"))
    upload_by_label(page, "Surat Pelantikan Penjaga Jentera", docs.get("kompeten_surat_penjaga"))

def fill_bahagian_d(page, app, docs):
    info = (app.get("bahagian_d") or {}).get("maklumat", "")
    if info:
        fill_by_label(page, "Maklumat Bahagian D", info)

def fill_bahagian_e(page, app, docs):
    e = app.get("bahagian_e") or {}
    if not e:
        print("  No Bahagian E data saved.")
        return
    fill_by_label(page, "No. Lot", e.get("no_lot"))
    if e.get("lot_status"):
        check_by_text(page, e["lot_status"])
    fill_by_label(page, "Mukim", e.get("mukim"))
    fill_by_label(page, "Daerah", e.get("daerah"))
    fill_by_label(page, "Poskod", e.get("poskod"))
    select_by_label(page, "Negeri", e.get("negeri"))
    select_by_label(page, "Jenis Projek", e.get("jenis_projek"))

    for item in e.get("kategori_penggunaan", []):
        check_by_text(page, "Lain-lain" if item.startswith("Lain-lain") else item)
    for item in e.get("sebab_penjanaan_sendiri", []):
        check_by_text(page, "Lain-lain" if item.startswith("Lain-lain") else item)

    select_by_label(page, "Status pepasangan", e.get("status_pepasangan"))
    fill_by_label(page, "Tempoh", e.get("tempoh_lesen_tahun"))
    fill_date_by_label(page, "Mulai", e.get("tarikh_mulai"))
    fill_date_by_label(page, "Tarikh Pentauliahan Pepasangan", e.get("tarikh_pentauliahan"))

    # Tarikh Mulatugas: one date per unit, click "Tambah" for every extra unit
    for i, entry in enumerate(e.get("tarikh_mulatugas", [])):
        if i > 0:
            try:
                page.locator('button:has-text("Tambah"), input[value*="Tambah"], a:has-text("Tambah")').first.click(force=True, timeout=3000)
                time.sleep(1)
            except Exception as ex:
                print(f"  [skip] could not add Tarikh Mulatugas row {i + 1}: {ex}")
                break
        fill_date_by_label(page, "Tarikh Mulatugas", entry.get("tarikh"), i)

def fill_bahagian_f(page, app, docs):
    f = app.get("bahagian_f") or {}
    if f.get("pengakuan_maklumat_benar"):
        check_by_text(page, "mengaku bahawa maklumat-maklumat")
    if f.get("pengakuan_lantik_orang_kompeten"):
        check_by_text(page, "melantik orang kompeten")
    if f.get("pengakuan_patuh_syarat_lesen"):
        check_by_text(page, "mematuhi terma-terma")

def fill_bahagian_g(page, app, docs):
    g = app.get("bahagian_g") or {}
    option = g.get("aktiviti_pengesahan", "")
    if option:
        check_by_text(page, option[:40])
    fill_by_label(page, "Nama", g.get("nama"))
    fill_by_label(page, "No. Perakuan", g.get("no_perakuan"))
    fill_by_label(page, "Alamat", g.get("alamat"))

SECTION_FILLERS = {
    "Bahagian A": fill_bahagian_a,
    "Bahagian B": fill_bahagian_b,
    "Bahagian C": fill_bahagian_c,
    "Bahagian D": fill_bahagian_d,
    "Bahagian E": fill_bahagian_e,
    "Bahagian F": fill_bahagian_f,
    "Bahagian G": fill_bahagian_g,
}


# ======================================================================
#  PORTAL NAVIGATION (unchanged)
# ======================================================================
def navigate_to_e_application(page):
    """Searches for e-Application in the top navigation bar, clicks it, and takes a screenshot."""
    print("Searching for e-Application...")
    try:
        # Dynamically wait for the top navigation menu link to appear
        e_app_element = page.locator("a:has-text('e-Application')").first
        e_app_element.wait_for(state="visible", timeout=10000)
        e_app_element.click(force=True)
        print("Clicked e-Application successfully.")

        # Wait for content load dynamically
        page.wait_for_load_state("domcontentloaded")

        # Take screenshot for e-Application verification
        page.screenshot(path="e-application.png")
        resize_screenshot_to_limit("e-application.png", 600)
        print("Saved e-application.png successfully.")

    except Exception as e:
        print(f"Error navigating to e-Application: {e}")
        page.screenshot(path="e-application.png")
        resize_screenshot_to_limit("e-application.png", 600)

def navigate_to_evcs_application(page):
    """Searches for and clicks the 'LE2EVCS - Lesen Awam Pengagihan EV Charging Station' link and takes a screenshot."""
    print("Searching for LE2EVCS - Lesen Awam Pengagihan EV Charging Station link...")
    link_text = "LE2EVCS - Lesen Awam Pengagihan EV Charging Station"
    screenshot_name = f"Click_{link_text}.png"

    try:
        # Dynamically wait for the specific link to appear
        evcs_link = page.locator(f"a:has-text('{link_text}')").first
        evcs_link.wait_for(state="visible", timeout=10000)
        evcs_link.click(force=True)
        print(f"Clicked '{link_text}' successfully.")

        # Wait for load state
        page.wait_for_load_state("domcontentloaded")

        # Take screenshot after link click
        page.screenshot(path=screenshot_name)
        resize_screenshot_to_limit(screenshot_name, 600)
        print(f"Saved '{screenshot_name}' successfully.")

    except Exception as e:
        print(f"Error clicking LE2EVCS link: {e}")
        page.screenshot(path=screenshot_name)
        resize_screenshot_to_limit(screenshot_name, 600)

def search_after_hantar(page):
    """Searches for the button/element containing 'Hantar', clicks it, takes a screenshot, and saves another screenshot afterwards."""
    print("Searching for 'Hantar' button/element to click...")
    try:
        hantar_element = page.locator("button:has-text('Hantar'), input[type='submit'][value*='Hantar'], a:has-text('Hantar')").first
        hantar_element.wait_for(state="visible", timeout=10000)

        # Take screenshot before or right as we locate/interact with Hantar
        page.screenshot(path="before_hantar.png")
        resize_screenshot_to_limit("before_hantar.png", 600)
        print("Saved before_hantar.png successfully.")

        hantar_element.click(force=True)
        print("Clicked 'Hantar' successfully.")

        page.wait_for_load_state("domcontentloaded")

        # Take screenshot after Hantar click
        page.screenshot(path="after_hantar.png")
        resize_screenshot_to_limit("after_hantar.png", 600)
        print("Saved after_hantar.png successfully.")

    except Exception as e:
        print(f"Error clicking 'Hantar': {e}")
        page.screenshot(path="after_hantar.png")
        resize_screenshot_to_limit("after_hantar.png", 600)

def process_bahagian_sections(page, app=None, docs=None):
    """Iterates through Bahagian A to Bahagian G, fills each section from the Streamlit data,
    takes screenshots and clicks 'Simpan Draf' in Bahagian G. Returns True if the draft was saved."""
    sections = ['Bahagian A', 'Bahagian B', 'Bahagian C', 'Bahagian D', 'Bahagian E', 'Bahagian F', 'Bahagian G']
    docs = docs or {}
    draft_saved = False

    for section in sections:
        print(f"Processing {section}...")
        try:
            # Click the tab for the current Bahagian
            tab_element = page.locator(f"a:has-text('{section}'), button:has-text('{section}'), td:has-text('{section}')").first
            if tab_element.count() > 0 and tab_element.is_visible():
                tab_element.click(force=True)
                print(f"Clicked tab for {section}.")
            else:
                print(f"Tab for {section} not directly clickable by text, trying generic locator...")

            page.wait_for_load_state("domcontentloaded")

            # Buffer so the section is fully rendered before filling
            print(f"Buffer active for {section}: waiting for section to load...")
            time.sleep(3)

            # --- FILL TEXT / TICKS / DOCUMENT UPLOADS FROM THE STREAMLIT SUBMISSION ---
            if app:
                filler = SECTION_FILLERS.get(section)
                if filler:
                    try:
                        filler(page, app, docs)
                    except Exception as fill_err:
                        print(f"Error while filling {section}: {fill_err}")

            # Take screenshot for the current Bahagian
            safe_name = section.replace(" ", "_").lower()
            screenshot_filename = f"{safe_name}.png"
            page.screenshot(path=screenshot_filename)
            resize_screenshot_to_limit(screenshot_filename, 600)
            print(f"Saved {screenshot_filename} successfully.")

            # Special check for Bahagian G to search and click "Simpan Draf" with adjusted delay buffer
            if section == 'Bahagian G':
                print("Adjusted delay buffer before searching for 'Simpan Draf' in Bahagian G...")
                time.sleep(4)  # Adjusted delay buffer before clicking Simpan Draf
                try:
                    simpan_draf_btn = page.locator("input[value*='Simpan Draf'], button:has-text('Simpan Draf'), input[type='button'][value*='Simpan Draf'], a:has-text('Simpan Draf')").first
                    simpan_draf_btn.wait_for(state="visible", timeout=10000)
                    simpan_draf_btn.click(force=True)
                    print("Clicked 'Simpan Draf' successfully in Bahagian G.")
                    draft_saved = True

                    page.wait_for_load_state("domcontentloaded")
                    time.sleep(3) # Buffer after saving draft

                    page.screenshot(path="bahagian_g_simpan_draf.png")
                    resize_screenshot_to_limit("bahagian_g_simpan_draf.png", 600)
                    print("Saved bahagian_g_simpan_draf.png successfully.")
                except Exception as ex_draft:
                    print(f"Could not find or click 'Simpan Draf': {ex_draft}")
                    draft_saved = False
                    page.screenshot(path="bahagian_g_simpan_draf.png")
                    resize_screenshot_to_limit("bahagian_g_simpan_draf.png", 600)

        except Exception as e:
            print(f"Error processing {section}: {e}")
            safe_name = section.replace(" ", "_").lower()
            page.screenshot(path=f"{safe_name}.png")
            resize_screenshot_to_limit(f"{safe_name}.png", 600)

    return draft_saved

def upload_files(page):
    """Document uploads are now done per section (see fill_bahagian_c). Kept for compatibility."""
    print("Document uploads were handled inside Bahagian C.")


# ======================================================================
#  LOGIN (same steps as before, now retried because the CAPTCHA reader can misread)
# ======================================================================
def attempt_login(page, email, password):
    print("Navigating to OAS login page...")
    page.goto("https://oas.st.gov.my/en/home", timeout=60000)

    # 1. Quick check for the popup notification element without a long static sleep
    try:
        print("Checking and removing popup notification element via JavaScript...")
        xpath_popup = "/html/body/div[2]/div"
        page.evaluate(f"""
            const element = document.evaluate("{xpath_popup}", document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
            if (element) {{
                element.remove();
                console.log("Popup element successfully removed.");
            }}
        """)
    except Exception as e:
        print(f"Error removing popup element: {e}")

    # 2. Fill credentials immediately
    print("Filling Email Address and Password...")
    page.get_by_text("Email Address", exact=False).locator("..").locator("input").fill(email)
    page.get_by_text("Password", exact=True).locator("..").locator("input").fill(password)

    # 3. Locate and screenshot the CAPTCHA image
    captcha_code = ""
    try:
        print("Capturing CAPTCHA image...")
        captcha_img = page.locator("form img, fieldset img, img[src*='captcha'], img[src*='Captcha'], img[src*='servlet']").first

        if captcha_img.count() > 0 and captcha_img.is_visible():
            captcha_img.screenshot(path="captcha.png")
            resize_screenshot_to_limit("captcha.png", 600)
            print("Saved captcha.png successfully from element.")
        else:
            print("Element locator failed. Saving full page snapshot as captcha.png fallback...")
            page.screenshot(path="captcha.png")
            resize_screenshot_to_limit("captcha.png", 600)

        if os.path.exists("captcha.png"):
            captcha_code = ask_ollama_to_solve_captcha("captcha.png")
        else:
            print("Error: captcha.png could not be written to disk.")

    except Exception as e:
        print(f"Error handling CAPTCHA screenshot: {e}")
        page.screenshot(path="captcha.png")
        resize_screenshot_to_limit("captcha.png", 600)

    # 4. Paste the number into the verification box
    if captcha_code:
        print(f"Pasting CAPTCHA text into verification box: {captcha_code}")
        verification_input = page.locator("input[name*='captcha'], input[id*='captcha'], input[placeholder*='Verification'], tr:has-text('Text Verification') input")
        verification_input.fill(captcha_code)
    else:
        print("Warning: Ollama could not extract a code.")

    # 5. Click Sign In
    print("Clicking Sign In...")
    submit_button = page.locator("input[type='submit'], button[type='submit']")
    submit_button.click(force=True)

    # Fast load state trigger instead of static sleeping
    page.wait_for_load_state("domcontentloaded")

    current_url = page.url
    print(f"Current page URL after submission: {current_url}")

    # Take screenshot for login verification
    page.screenshot(path="success_login.png")
    resize_screenshot_to_limit("success_login.png", 600)
    print("success login...")

    logged_in_indicator = page.locator("a:has-text('Logout'), a:has-text('Log Keluar'), .user-avatar, .dashboard")
    return logged_in_indicator.count() > 0 or "home" not in current_url


def login_oas():
    email = os.environ.get("OAS_EMAIL")
    password = os.environ.get("OAS_PASSWORD")

    if not email or not password:
        raise ValueError("OAS_EMAIL and OAS_PASSWORD environment variables must be set.")

    # ---- 1. Load the submitted application from Google Sheets / Drive ----
    drive = sheets = sheet_id = None
    row_number = None
    app = None
    docs = {}
    try:
        drive, sheets = get_google_services()
        sheet_id = find_sheet_id(drive)
        if not sheet_id:
            print("Google Sheet 'general_applications' not found.")
            sys.exit(1)
        row_number, app = load_application(sheets, sheet_id, os.environ.get("ROW_NUMBER", "").strip())
        if not app:
            print("Nothing to process. Exiting.")
            return
        print(f"Processing application '{app.get('project_name')}' (sheet row {row_number}).")
        set_status(sheets, sheet_id, row_number, "IN PROGRESS")
        docs = prepare_documents(drive, app)
    except SystemExit:
        raise
    except Exception as e:
        print(f"Could not load application data from Google: {e}")
        set_status(sheets, sheet_id, row_number, "FAILED", f"Google load error: {e}")
        sys.exit(1)

    # ---- 2. Log in to OAS and fill the form ----
    final_status, detail = "FAILED", "Unknown error"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()

        try:
            logged_in = False
            for attempt in range(1, 4):
                print(f"Login attempt {attempt}/3...")
                try:
                    logged_in = attempt_login(page, email, password)
                except Exception as login_err:
                    print(f"Login attempt {attempt} error: {login_err}")
                    logged_in = False
                if logged_in:
                    break
                time.sleep(2)

            if logged_in:
                print("VERIFICATION SUCCESSFUL: Login was completed successfully!")

                # --- NAVIGATE TO E-APPLICATION AND TAKE SCREENSHOT ---
                navigate_to_e_application(page)

                # --- NAVIGATE TO EVCS APPLICATION AND TAKE SCREENSHOT ---
                navigate_to_evcs_application(page)

                # --- SEARCH AFTER HANTAR, TAKE SCREENSHOTS, AND CLICK IT ---
                search_after_hantar(page)

                # --- FILL BAHAGIAN A TO G FROM THE STREAMLIT DATA, THEN SIMPAN DRAF ---
                draft_saved = process_bahagian_sections(page, app, docs)

                # --- (document uploads are done inside Bahagian C) ---
                upload_files(page)

                if draft_saved:
                    final_status, detail = "DRAFT SAVED", "Auto-filled and saved as draft on OAS"
                else:
                    final_status, detail = "FAILED", "Form filled but 'Simpan Draf' was not clicked - check screenshots"
            else:
                print("VERIFICATION WARNING: Could not explicitly confirm login element after 3 attempts.")
                final_status, detail = "FAILED", "Login failed after 3 attempts (CAPTCHA?)"
        except Exception as e:
            print(f"Unexpected error: {e}")
            final_status, detail = "FAILED", f"Unexpected error: {e}"
        finally:
            browser.close()

    set_status(sheets, sheet_id, row_number, final_status, detail)
    if final_status != "DRAFT SAVED":
        sys.exit(1)

if __name__ == "__main__":
    login_oas()
