import requests
import urllib3
import os
import argparse
import json
from datetime import datetime, timedelta
from requests.adapters import HTTPAdapter
from urllib3.util.ssl_ import create_urllib3_context
import pdfplumber
import re
import shutil

from pdf2image import convert_from_path
import pytesseract
import mysql.connector

# ======================================================
# SAFETY CHECK
# ======================================================
if not shutil.which("tesseract"):
    raise RuntimeError("Install OCR first: sudo apt install tesseract-ocr poppler-utils")

# ======================================================
# DATABASE CONFIG
# ======================================================
DB_CONFIG = {
    "host": "localhost",
    "user": "tamil",
    "password": "password",
    "database": "srldc_db"
}

# ======================================================
# COLUMN DEFINITIONS
# ======================================================
COLUMNS_3B_OLD = [
    "station",
    "installed_capacity_mw",
    "peak_1900_mw",
    "offpeak_0300_mw",
    "day_peak_mw",
    "day_peak_hrs",
    "day_energy_mu",
    "avg_mw"
]

COLUMNS_3B_NEW = [
    "station",
    "installed_capacity_mw",
    "peak_1900_mw",
    "offpeak_0300_mw",
    "day_peak_mw",
    "day_peak_hrs",
    "min_generation_mw",
    "min_generation_hrs",
    "day_energy_gross_mu",
    "day_energy_net_mu",
    "avg_mw"
]

# ======================================================
# CLEAN VALUE
# ======================================================
def clean_value(v):
    if v in ("", "--", None):
        return None
    return v

# ======================================================
# SSL FIX
# ======================================================
class LegacySSLAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        ctx = create_urllib3_context()
        ctx.load_default_certs()
        ctx.options |= 0x4
        ctx.check_hostname = False
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ======================================================
# DOWNLOAD PDFs
# ======================================================
def download_psp_reports(start_date_str, end_date_str=None):
    start_date = datetime.strptime(start_date_str, "%d-%m-%Y")
    end_date = datetime.strptime(end_date_str, "%d-%m-%Y") if end_date_str else start_date

    os.makedirs("downloads", exist_ok=True)
    session = requests.Session()
    session.mount("https://", LegacySSLAdapter())

    downloaded = []
    current_date = start_date

    while current_date <= end_date:
        day = current_date.strftime("%d-%m-%Y")
        year = current_date.strftime("%Y")
        month_folder = current_date.strftime("%b%y")

        url = f"https://www.srldc.in/var/ftp/reports/psp/{year}/{month_folder}/{day}-psp.pdf"
        path = f"downloads/{day}-psp.pdf"

        print(f"Fetching {day} ... ", end="")
        try:
            r = session.get(url, verify=False, timeout=20)
            if r.status_code == 200:
                with open(path, "wb") as f:
                    f.write(r.content)
                downloaded.append(path)
                print("✅")
            else:
                print(f"❌ ({r.status_code})")
        except Exception as e:
            print(f"⚠️ {e}")

        current_date += timedelta(days=1)

    return downloaded

# ======================================================
# OLD PATTERN (FIXED HEADER CONDITION ONLY)
# ======================================================
def extract_table_3B_old(pdf_path):
    central, jv = [], []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        section = None
        central_done = False
        jv_done = False

        for table in tables:
            for row in table:
                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row).upper()

                # -------------------------------
                # HEADER NORMALIZATION FIX
                # -------------------------------
                if ("19:00HRS" in joined or "20:00HRS" in joined) and "PEAK" in joined:
                    continue

                # START SECTIONS
                if not central_done and "CENTRAL SECTOR" in joined and "ISGS" in joined:
                    section = "CENTRAL"
                    continue

                if not jv_done and "JOINT VENTURE" in joined:
                    section = "JV"
                    continue

                # END CENTRAL
                if section == "CENTRAL" and "TOTAL ISGS" in joined:
                    data = dict(zip(COLUMNS_3B_OLD, row))
                    data["day_energy_net_mu"] = data.pop("day_energy_mu")
                    central.append(data)
                    central_done = True
                    section = None
                    continue

                # END JV
                if section == "JV" and "TOTAL JV" in joined:
                    data = dict(zip(COLUMNS_3B_OLD, row))
                    data["day_energy_net_mu"] = data.pop("day_energy_mu")
                    jv.append(data)
                    jv_done = True
                    section = None
                    continue

                # COLLECT ROWS
                if section == "CENTRAL" and not central_done and len(row) == len(COLUMNS_3B_OLD):
                    data = dict(zip(COLUMNS_3B_OLD, row))
                    data["day_energy_net_mu"] = data.pop("day_energy_mu")
                    central.append(data)

                elif section == "JV" and not jv_done and len(row) == len(COLUMNS_3B_OLD):
                    data = dict(zip(COLUMNS_3B_OLD, row))
                    data["day_energy_net_mu"] = data.pop("day_energy_mu")
                    jv.append(data)

                if central_done and jv_done:
                    return central, jv

    return central, jv

# ======================================================
# OCR + NEW PATTERN (UNCHANGED)
# ======================================================
def ocr_pages_4_to_6(pdf_path):
    lines = []
    images = convert_from_path(pdf_path, dpi=300, first_page=4, last_page=6)
    for img in images:
        text = pytesseract.image_to_string(img, config="--psm 6")
        for l in text.splitlines():
            if l.strip():
                lines.append(l.strip())
    return lines

def extract_block(lines, start_keys, end_keys):
    block, grab = [], False
    for line in lines:
        norm = re.sub(r"[^A-Z0-9]", "", line.upper())
        if not grab and any(k in norm for k in start_keys):
            grab = True
            continue
        if grab:
            block.append(line)
        if grab and any(k in norm for k in end_keys):
            break
    return block

def extract_table_3B_new(pdf_path):
    lines = ocr_pages_4_to_6(pdf_path)

    central_lines = extract_block(lines, ["3B", "ISGS"], ["TOTALISGS"])
    jv_lines = extract_block(lines, ["JOINTVENTURE"], ["TOTALJV"])

    def parse(lines):
        rows = []
        for l in lines:
            nums = re.findall(r"\d+:\d+|\d+\.\d+|\d+", l)
            if len(nums) < 10:
                continue
            station = l.split(nums[0])[0].strip()
            rows.append({
                "station": station,
                "installed_capacity_mw": nums[0],
                "peak_1900_mw": nums[1],
                "offpeak_0300_mw": nums[2],
                "day_peak_mw": nums[3],
                "day_peak_hrs": nums[4],
                "min_generation_mw": nums[5],
                "min_generation_hrs": nums[6],
                "day_energy_gross_mu": nums[7],
                "day_energy_net_mu": nums[8],
                "avg_mw": nums[9],
            })
        return rows

    return parse(central_lines), parse(jv_lines)

# ======================================================
# AUTO DETECT
# ======================================================
def auto_extract(pdf_path):
    print("🔍 Trying OLD pattern ...")
    central, jv = extract_table_3B_old(pdf_path)
    if central or jv:
        print("📄 OLD pattern detected")
        return central, jv

    print("❌ OLD pattern failed")
    print("🔍 Trying NEW pattern (OCR) ...")
    return extract_table_3B_new(pdf_path)

# ======================================================
# SAVE JSON
# ======================================================
def save_json(pdf_file, central, jv):
    os.makedirs("json_output", exist_ok=True)
    key = os.path.basename(pdf_file).replace("-psp.pdf", "")
    with open(f"json_output/{key}_3B.json", "w") as f:
        json.dump({"srldc3B": {"central_sector": central, "joint_venture": jv}}, f, indent=2)
    print("📁 JSON saved")

# ======================================================
# PUSH TO MYSQL
# ======================================================
def push_to_mysql(report_date, central, jv):
    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor()

    sql = """
    INSERT INTO {table} (
        report_date, station,
        installed_capacity_mw,
        peak_1900_mw,
        offpeak_0300_mw,
        day_peak_mw,
        day_peak_hrs,
        min_generation_mw,
        min_generation_hrs,
        day_energy_gross_mu,
        day_energy_net_mu,
        avg_mw
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON DUPLICATE KEY UPDATE
        installed_capacity_mw = VALUES(installed_capacity_mw),
        peak_1900_mw = VALUES(peak_1900_mw),
        offpeak_0300_mw = VALUES(offpeak_0300_mw),
        day_peak_mw = VALUES(day_peak_mw),
        day_peak_hrs = VALUES(day_peak_hrs),
        min_generation_mw = VALUES(min_generation_mw),
        min_generation_hrs = VALUES(min_generation_hrs),
        day_energy_gross_mu = VALUES(day_energy_gross_mu),
        day_energy_net_mu = VALUES(day_energy_net_mu),
        avg_mw = VALUES(avg_mw)
    """

    def insert_rows(table, rows):
        for r in rows:
            cursor.execute(sql.format(table=table), (
                report_date,
                r.get("station"),
                clean_value(r.get("installed_capacity_mw")),
                clean_value(r.get("peak_1900_mw")),
                clean_value(r.get("offpeak_0300_mw")),
                clean_value(r.get("day_peak_mw")),
                clean_value(r.get("day_peak_hrs")),
                clean_value(r.get("min_generation_mw")),
                clean_value(r.get("min_generation_hrs")),
                clean_value(r.get("day_energy_gross_mu")),
                clean_value(r.get("day_energy_net_mu")),
                clean_value(r.get("avg_mw")),
            ))

    insert_rows("srldc_3b_central", central)
    insert_rows("srldc_3b_jv", jv)

    conn.commit()
    cursor.close()
    conn.close()

# ======================================================
# MAIN
# ======================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("start")
    parser.add_argument("end", nargs="?", default=None)
    args = parser.parse_args()

    for pdf in download_psp_reports(args.start, args.end):
        print(f"\n📄 Processing {pdf}")
        central, jv = auto_extract(pdf)
        save_json(pdf, central, jv)

        report_date = datetime.strptime(
            os.path.basename(pdf).replace("-psp.pdf", ""),
            "%d-%m-%Y"
        ).date()

        push_to_mysql(report_date, central, jv)
        print("✅ JSON + DB insert completed")
