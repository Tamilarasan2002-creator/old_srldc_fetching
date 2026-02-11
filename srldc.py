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

# ======================================================
# CLEAN VALUE (FIXED)
# ======================================================
def clean_value(v):
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if v in ("", "-", "--"):
            return None
        v = v.replace(",", "")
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
# OLD PATTERN (UNCHANGED)
# ======================================================
def extract_table_3B_old(pdf_path):
    central, jv = [], []
    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv
        page = pdf.pages[2]
        tables = page.extract_tables()
        section = None
        for table in tables:
            for row in table:
                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row).upper()

                if ("19:00HRS" in joined or "20:00HRS" in joined) and "PEAK" in joined:
                    continue

                if "CENTRAL SECTOR" in joined and "ISGS" in joined:
                    section = "CENTRAL"
                    continue

                if "JOINT VENTURE" in joined:
                    section = "JV"
                    continue

                if "TOTAL ISGS" in joined:
                    section = None
                    continue

                if "TOTAL JV" in joined:
                    section = None
                    continue

                if section == "CENTRAL" and len(row) == len(COLUMNS_3B_OLD):
                    data = dict(zip(COLUMNS_3B_OLD, row))
                    data["day_energy_net_mu"] = data.pop("day_energy_mu")
                    central.append(data)

                elif section == "JV" and len(row) == len(COLUMNS_3B_OLD):
                    data = dict(zip(COLUMNS_3B_OLD, row))
                    data["day_energy_net_mu"] = data.pop("day_energy_mu")
                    jv.append(data)

    return central, jv

def extract_table_3B_pattern3(pdf_path):
    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        inside_3b = False
        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                text = " ".join(row).strip()
                upper = text.upper()
                normalized = upper.replace(" ", "").replace("_", "")

                # --------------------------------------------------
                # ENTER 3(B)
                # --------------------------------------------------
                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                # --------------------------------------------------
                # STOP BEFORE IPP SECTION
                # --------------------------------------------------
                if "IPPUNDEROPENACCESS" in normalized:
                    return central, jv

                # --------------------------------------------------
                # SECTION SWITCH
                # --------------------------------------------------
                if normalized == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINTVENTURE" in normalized:
                    current_section = "JV"
                    continue

                # --------------------------------------------------
                # SKIP HEADER ROWS
                # --------------------------------------------------
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                ):
                    continue

                if current_section not in ("CENTRAL", "JV"):
                    continue

                # --------------------------------------------------
                # CLEAN EMPTY CELLS
                # --------------------------------------------------
                row = [r for r in row if r != ""]

                if not row or not row[0]:
                    continue

                # --------------------------------------------------
                # HANDLE TOTAL JOINT_VENTURE (IMPORTANT FIX)
                # --------------------------------------------------
                if "TOTALJOINTVENTURE" in normalized:
                    day_energy_net = row[-2] if len(row) >= 2 else ""
                    avg_mw = row[-1] if len(row) >= 1 else ""

                    data = {
                        "station": row[0],
                        "installed_capacity_mw": row[1] if len(row) > 1 else "",
                        "peak_1900_mw": row[2] if len(row) > 2 else "",
                        "offpeak_0300_mw": row[3] if len(row) > 3 else "",
                        "day_peak_mw": row[4] if len(row) > 4 else "",
                        "day_peak_hrs": row[5] if len(row) > 5 else "",
                        "day_energy_net_mu": day_energy_net,
                        "avg_mw": avg_mw,
                    }

                    jv.append(data)
                    return central, jv  # STOP AFTER THIS

                # --------------------------------------------------
                # REQUIRE MINIMUM COLUMNS
                # --------------------------------------------------
                if len(row) < 8:
                    continue

                # --------------------------------------------------
                # HANDLE BOTH COLUMN FORMATS
                # --------------------------------------------------
                if len(row) == 8:
                    day_energy_net = row[6]
                    avg_mw = row[7]
                else:
                    day_energy_net = row[-2]
                    avg_mw = row[-1]

                data = {
                    "station": row[0],
                    "installed_capacity_mw": row[1],
                    "peak_1900_mw": row[2],
                    "offpeak_0300_mw": row[3],
                    "day_peak_mw": row[4],
                    "day_peak_hrs": row[5],
                    "day_energy_net_mu": day_energy_net,
                    "avg_mw": avg_mw,
                }

                if current_section == "CENTRAL":
                    central.append(data)

                elif current_section == "JV":
                    jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        inside_3b = False
        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                text = " ".join(row).strip()
                upper = text.upper()
                normalized = upper.replace(" ", "").replace("_", "")

                # --------------------------------------------------
                # ENTER 3(B)
                # --------------------------------------------------
                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                # --------------------------------------------------
                # STOP BEFORE IPP
                # --------------------------------------------------
                if "IPPUNDEROPENACCESS" in normalized:
                    return central, jv

                # --------------------------------------------------
                # SECTION SWITCHING
                # --------------------------------------------------
                if normalized == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINTVENTURE" in normalized:
                    current_section = "JV"
                    continue

                # --------------------------------------------------
                # HANDLE TOTAL STOP FOR JV
                # --------------------------------------------------
                if "TOTALJOINTVENTURE" in normalized:
                    # include this row before stopping
                    include_total = True
                else:
                    include_total = False

                # --------------------------------------------------
                # SKIP HEADERS
                # --------------------------------------------------
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                ):
                    continue

                if current_section not in ("CENTRAL", "JV"):
                    continue

                # --------------------------------------------------
                # CLEAN EMPTY CELLS
                # --------------------------------------------------
                row = [r for r in row if r != ""]

                if len(row) < 8:
                    continue

                if not row[0]:
                    continue

                # --------------------------------------------------
                # HANDLE BOTH 8 & 9 COLUMN FORMATS
                # --------------------------------------------------
                if len(row) == 8:
                    day_energy_net = row[6]
                    avg_mw = row[7]
                else:
                    day_energy_net = row[-2]
                    avg_mw = row[-1]

                data = {
                    "station": row[0],
                    "installed_capacity_mw": row[1],
                    "peak_1900_mw": row[2],
                    "offpeak_0300_mw": row[3],
                    "day_peak_mw": row[4],
                    "day_peak_hrs": row[5],
                    "day_energy_net_mu": day_energy_net,
                    "avg_mw": avg_mw,
                }

                # --------------------------------------------------
                # ADD DATA
                # --------------------------------------------------
                if current_section == "CENTRAL":
                    central.append(data)

                elif current_section == "JV":
                    jv.append(data)

                # --------------------------------------------------
                # STOP AFTER TOTAL JOINT_VENTURE
                # --------------------------------------------------
                if include_total:
                    return central, jv

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        inside_3b = False
        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                text = " ".join(row).strip()
                upper = text.upper()
                normalized = upper.replace(" ", "").replace("_", "")

                # --------------------------------------------------
                # ENTER 3(B) SECTION
                # --------------------------------------------------
                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                # --------------------------------------------------
                # STOP BEFORE IPP SECTION
                # --------------------------------------------------
                if "IPPUNDEROPENACCESS" in normalized:
                    return central, jv

                # --------------------------------------------------
                # SECTION SWITCHING (ROBUST)
                # --------------------------------------------------
                if normalized == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINTVENTURE" in normalized:
                    current_section = "JV"
                    continue

                # --------------------------------------------------
                # STRICT STOP CONDITIONS
                # --------------------------------------------------
                if "TOTALISGS" in normalized:
                    current_section = None
                    continue

                if "TOTALJOINTVENTURE" in normalized or "TOTALJOINT" in normalized:
                    return central, jv

                # --------------------------------------------------
                # SKIP HEADERS & TOTAL ROWS
                # --------------------------------------------------
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                    or normalized.startswith("TOTAL")
                ):
                    continue

                if current_section not in ("CENTRAL", "JV"):
                    continue

                # --------------------------------------------------
                # CLEAN EMPTY CELLS
                # --------------------------------------------------
                row = [r for r in row if r != ""]

                if len(row) < 8:
                    continue

                if not row[0]:
                    continue

                # --------------------------------------------------
                # HANDLE BOTH 8 & 9 COLUMN FORMATS
                # --------------------------------------------------
                if len(row) == 8:
                    day_energy_net = row[6]
                    avg_mw = row[7]
                else:
                    day_energy_net = row[-2]
                    avg_mw = row[-1]

                data = {
                    "station": row[0],
                    "installed_capacity_mw": row[1],
                    "peak_1900_mw": row[2],
                    "offpeak_0300_mw": row[3],
                    "day_peak_mw": row[4],
                    "day_peak_hrs": row[5],
                    "day_energy_net_mu": day_energy_net,
                    "avg_mw": avg_mw,
                }

                if current_section == "CENTRAL":
                    central.append(data)

                elif current_section == "JV":
                    jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        inside_3b = False
        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                text = " ".join(row).strip()
                upper = text.upper()

                # --------------------------------------------------
                # ENTER ONLY 3(B) SECTION
                # --------------------------------------------------
                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                # --------------------------------------------------
                # STOP COMPLETELY BEFORE IPP SECTION
                # --------------------------------------------------
                if "IPP UNDER OPEN ACCESS" in upper:
                    return central, jv

                # --------------------------------------------------
                # SECTION SWITCHING
                # --------------------------------------------------
                if upper == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINT VENTURE" in upper:
                    current_section = "JV"
                    continue

                # --------------------------------------------------
                # STRICT STOP CONDITIONS
                # --------------------------------------------------
                if "TOTAL ISGS" in upper:
                    current_section = None
                    continue

                if "TOTAL JOINT_VENTURE" in upper or "TOTAL JOINT VENTURE" in upper:
                    return central, jv  # HARD STOP

                # --------------------------------------------------
                # SKIP HEADERS
                # --------------------------------------------------
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                    or upper.startswith("TOTAL")
                ):
                    continue

                # --------------------------------------------------
                # MUST BE INSIDE VALID SECTION
                # --------------------------------------------------
                if current_section not in ("CENTRAL", "JV"):
                    continue

                # --------------------------------------------------
                # CLEAN EMPTY CELLS
                # --------------------------------------------------
                row = [r for r in row if r != ""]

                # Require at least 8 columns
                if len(row) < 8:
                    continue

                if not row[0]:
                    continue

                # --------------------------------------------------
                # HANDLE BOTH FORMATS (8 or 9 columns)
                # --------------------------------------------------
                if len(row) == 8:
                    day_energy_net = row[6]
                    avg_mw = row[7]
                else:
                    day_energy_net = row[-2]
                    avg_mw = row[-1]

                data = {
                    "station": row[0],
                    "installed_capacity_mw": row[1],
                    "peak_1900_mw": row[2],
                    "offpeak_0300_mw": row[3],
                    "day_peak_mw": row[4],
                    "day_peak_hrs": row[5],
                    "day_energy_net_mu": day_energy_net,
                    "avg_mw": avg_mw,
                }

                if current_section == "CENTRAL":
                    central.append(data)

                elif current_section == "JV":
                    jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        inside_3b = False
        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row)
                upper = joined.upper()

                # ------------------------------------------------
                # ENTER 3(B) SECTION
                # ------------------------------------------------
                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                # ------------------------------------------------
                # HARD STOP BEFORE IPP SECTION
                # ------------------------------------------------
                if "IPP UNDER OPEN ACCESS" in upper:
                    return central, jv

                # ------------------------------------------------
                # SECTION SWITCHING
                # ------------------------------------------------
                if upper.strip() == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINT VENTURE" in upper:
                    current_section = "JV"
                    continue

                # ------------------------------------------------
                # STRICT STOP CONDITIONS
                # ------------------------------------------------
                if "TOTAL ISGS" in upper:
                    current_section = None
                    continue

                if "TOTAL JOINT" in upper:
                    return central, jv  # STOP COMPLETELY

                # ------------------------------------------------
                # SKIP HEADERS & TOTAL ROWS
                # ------------------------------------------------
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                    or upper.startswith("TOTAL")
                ):
                    continue

                if current_section not in ("CENTRAL", "JV"):
                    continue

                # ------------------------------------------------
                # REMOVE EMPTY CELLS
                # ------------------------------------------------
                row = [r for r in row if r != ""]

                if len(row) < 8:
                    continue

                if not row[0]:
                    continue

                # ------------------------------------------------
                # HANDLE BOTH 8 & 9 COLUMN FORMATS
                # ------------------------------------------------
                if len(row) == 8:
                    day_energy_net = row[6]
                    avg_mw = row[7]
                else:
                    day_energy_net = row[-2]
                    avg_mw = row[-1]

                data = {
                    "station": row[0],
                    "installed_capacity_mw": row[1],
                    "peak_1900_mw": row[2],
                    "offpeak_0300_mw": row[3],
                    "day_peak_mw": row[4],
                    "day_peak_hrs": row[5],
                    "day_energy_net_mu": day_energy_net,
                    "avg_mw": avg_mw,
                }

                if current_section == "CENTRAL":
                    central.append(data)
                elif current_section == "JV":
                    jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        inside_3b = False
        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row)
                upper = joined.upper()

                # -----------------------------------------
                # ENTER 3(B) SECTION
                # -----------------------------------------
                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                # -----------------------------------------
                # HARD STOP
                # -----------------------------------------
                if "IPP UNDER OPEN ACCESS" in upper:
                    return central, jv

                # -----------------------------------------
                # SECTION SWITCH
                # -----------------------------------------
                if upper.strip() == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINT VENTURE" in upper:
                    current_section = "JV"
                    continue

                # -----------------------------------------
                # SKIP HEADERS
                # -----------------------------------------
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                    or upper.startswith("TOTAL")
                ):
                    continue

                if current_section not in ("CENTRAL", "JV"):
                    continue

                # -----------------------------------------
                # REMOVE EMPTY CELLS (important)
                # -----------------------------------------
                row = [r for r in row if r != ""]

                if len(row) < 8:
                    continue

                if not row[0]:
                    continue

                # =========================================
                # 🔥 HANDLE BOTH FORMATS
                # =========================================

                if len(row) == 8:
                    # Only net available
                    day_energy_gross = None
                    day_energy_net = row[6]
                    avg_mw = row[7]

                elif len(row) >= 9:
                    # Gross + Net available
                    day_energy_gross = row[-3]
                    day_energy_net = row[-2]
                    avg_mw = row[-1]


                else:
                    continue

                data = {
                    "station": row[0],
                    "installed_capacity_mw": row[1],
                    "peak_1900_mw": row[2],
                    "offpeak_0300_mw": row[3],
                    "day_peak_mw": row[4],
                    "day_peak_hrs": row[5],
                    "day_energy_gross_mu": day_energy_gross,
                    "day_energy_net_mu": day_energy_net,
                    "avg_mw": avg_mw,
                }


                if current_section == "CENTRAL":
                    central.append(data)
                else:
                    jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row).strip()
                upper = joined.upper()
                normalized = upper.replace(" ", "")

                # ===============================
                # SECTION SWITCH
                # ===============================
                if normalized == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if normalized == "JOINTVENTURE":
                    current_section = "JV"
                    continue

                # ===============================
                # HARD STOP AFTER TOTAL JOINT_VENTURE
                # ===============================
                if "TOTALJOINT" in normalized:
                    if current_section == "JV" and len(row) == 8:
                        jv.append({
                            "station": row[0],
                            "installed_capacity_mw": row[1],
                            "peak_1900_mw": row[2],
                            "offpeak_0300_mw": row[3],
                            "day_peak_mw": row[4],
                            "day_peak_hrs": row[5],
                            "day_energy_net_mu": row[6],
                            "avg_mw": row[7],
                        })
                    return central, jv

                # ===============================
                # SKIP HEADERS ONLY
                # ===============================
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                ):
                    continue

                # ✅ Flexible column handling (FIX for 26-08-2022)
                if len(row) < 8:
                    continue

                # If extra column exists (9 or more), trim it
                if len(row) > 8:
                    row = row[:8]

                if not row[0]:
                    continue


                data = {
                    "station": row[0],
                    "installed_capacity_mw": row[1],
                    "peak_1900_mw": row[2],
                    "offpeak_0300_mw": row[3],
                    "day_peak_mw": row[4],
                    "day_peak_hrs": row[5],
                    "day_energy_net_mu": row[6],
                    "avg_mw": row[7],
                }

                # ===============================
                # STORE CENTRAL (INCLUDING TOTALS)
                # ===============================
                if current_section == "CENTRAL":
                    central.append(data)

                # ===============================
                # STORE JV (INCLUDING TOTAL THERMAL)
                # ===============================
                elif current_section == "JV":
                    jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row).strip()
                upper = joined.upper()
                normalized = upper.replace(" ", "")

                # ===============================
                # SECTION SWITCH (FIXED)
                # ===============================
                if normalized == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if normalized == "JOINTVENTURE":
                    current_section = "JV"
                    continue

                # ===============================
                # SECTION STOP
                # ===============================
                if "TOTALISGS" in normalized:
                    current_section = None
                    continue

                if "TOTALJOINT" in normalized:
                    current_section = None
                    return central, jv  # HARD STOP

                if "IPPUNDEROPENACCESS" in normalized:
                    return central, jv

                # ===============================
                # SKIP HEADERS
                # ===============================
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                    or upper.startswith("TOTAL")
                ):
                    continue

                # ===============================
                # STRICT ROW CHECK
                # ===============================
                # Remove empty cells (important for merged PDF columns)
                row = [r.strip() for r in row if r and r.strip() != ""]

                # Must have minimum required columns
                if len(row) < 7:
                    continue

                if not row[0]:
                    continue

                # Detect time column (contains :)
                hrs_value = None
                for value in row:
                    if ":" in value:
                        hrs_value = value
                        break

                # Safe column mapping using position from end
                data = {
                    "station": row[0],
                    "installed_capacity_mw": row[1] if len(row) > 1 else "",
                    "peak_1900_mw": row[2] if len(row) > 2 else "",
                    "offpeak_0300_mw": row[3] if len(row) > 3 else "",
                    "day_peak_mw": row[4] if len(row) > 4 else "",
                    "day_peak_hrs": hrs_value,
                    "day_energy_net_mu": row[-2] if len(row) >= 2 else "",
                    "avg_mw": row[-1] if len(row) >= 1 else "",
                }


                if current_section == "CENTRAL":
                    central.append(data)

                elif current_section == "JV":
                    jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row).strip()
                upper = joined.upper()

                # -----------------------------
                # SECTION START
                # -----------------------------
                if upper == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if upper == "JOINT VENTURE":
                    current_section = "JV"
                    continue

                # -----------------------------
                # SECTION STOP
                # -----------------------------
                if "TOTAL ISGS" in upper:
                    current_section = None
                    continue

                if "TOTAL JOINT" in upper:
                    current_section = None
                    break

                # -----------------------------
                # SKIP HEADERS
                # -----------------------------
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                    or upper.startswith("TOTAL")
                ):
                    continue

                # -----------------------------
                # STRICT ROW LENGTH CHECK
                # -----------------------------
                if len(row) != 8:
                    continue

                if not row[0]:
                    continue

                # -----------------------------
                # ONLY ACCEPT VALID CENTRAL STATIONS
                # -----------------------------
                if current_section == "CENTRAL":

                    # STOP if IPP section reached
                    if "IPP" in upper:
                        break

                    central.append({
                        "station": row[0],
                        "installed_capacity_mw": row[1],
                        "peak_1900_mw": row[2],
                        "offpeak_0300_mw": row[3],
                        "day_peak_mw": row[4],
                        "day_peak_hrs": row[5],
                        "day_energy_net_mu": row[6],
                        "avg_mw": row[7],
                    })

                # -----------------------------
                # ONLY ACCEPT JV STATIONS
                # -----------------------------
                elif current_section == "JV":

                    jv.append({
                        "station": row[0],
                        "installed_capacity_mw": row[1],
                        "peak_1900_mw": row[2],
                        "offpeak_0300_mw": row[3],
                        "day_peak_mw": row[4],
                        "day_peak_hrs": row[5],
                        "day_energy_net_mu": row[6],
                        "avg_mw": row[7],
                    })

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        current_section = None
        inside_3b = False

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row).strip()
                upper = joined.upper()

                # ------------------------------------------
                # ENTER 3(B) REGION
                # ------------------------------------------
                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                # ------------------------------------------
                # STOP CONDITIONS (VERY IMPORTANT)
                # ------------------------------------------
                if "IPP UNDER OPEN ACCESS" in upper:
                    return central, jv

                if "TOTAL JOINT" in upper:
                    return central, jv

                # ------------------------------------------
                # SECTION SWITCH
                # ------------------------------------------
                if "ISGS" in upper:
                    current_section = "CENTRAL"
                    continue

                if "JOINT VENTURE" in upper:
                    current_section = "JV"
                    continue

                if "TOTAL ISGS" in upper:
                    current_section = None
                    continue

                # ------------------------------------------
                # SKIP UNWANTED ROWS
                # ------------------------------------------
                if (
                    "STATION" in upper
                    or "CAPACITY" in upper
                    or "PEAK MW" in upper
                    or upper.startswith("TOTAL")
                ):
                    continue

                # ------------------------------------------
                # STRICT VALIDATION
                # ------------------------------------------
                if (
                    current_section in ("CENTRAL", "JV")
                    and len(row) == 8
                    and row[0]
                    and not row[0].upper().startswith("JOINT")
                    and not row[0].upper().startswith("IPP")
                ):

                    data = {
                        "station": row[0],
                        "installed_capacity_mw": row[1],
                        "peak_1900_mw": row[2],
                        "offpeak_0300_mw": row[3],
                        "day_peak_mw": row[4],
                        "day_peak_hrs": row[5],
                        "day_energy_net_mu": row[6],
                        "avg_mw": row[7],
                    }

                    if current_section == "CENTRAL":
                        central.append(data)
                    elif current_section == "JV":
                        jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]
        tables = page.extract_tables()

        current_section = None
        inside_3b = False

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row)
                upper = joined.upper()

                # --------------------------------------------------
                # ENTER 3(B) SECTION
                # --------------------------------------------------
                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                # --------------------------------------------------
                # HARD STOP CONDITIONS
                # --------------------------------------------------
                if "IPP UNDER OPEN ACCESS" in upper:
                    return central, jv

                if "TOTAL JOINT_VENTURE" in upper or "TOTAL JOINT VENTURE" in upper:
                    return central, jv  # HARD STOP

                # --------------------------------------------------
                # SECTION SWITCHING
                # --------------------------------------------------
                if upper.strip() == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINT VENTURE" in upper:
                    current_section = "JV"
                    continue

                if "TOTAL ISGS" in upper:
                    current_section = None
                    continue

                # --------------------------------------------------
                # SKIP HEADER ROWS
                # --------------------------------------------------
                if "STATION" in upper and "CAPACITY" in upper:
                    continue

                if "PEAK MW" in upper:
                    continue

                if upper.startswith("TOTAL"):
                    continue

                # --------------------------------------------------
                # STRICT ROW VALIDATION
                # --------------------------------------------------
                if (
                    current_section in ("CENTRAL", "JV")
                    and len(row) == 8
                    and row[0]
                    and not upper.startswith("TOTAL")
                ):
                    data = {
                        "station": row[0],
                        "installed_capacity_mw": row[1],
                        "peak_1900_mw": row[2],
                        "offpeak_0300_mw": row[3],
                        "day_peak_mw": row[4],
                        "day_peak_hrs": row[5],
                        "day_energy_net_mu": row[6],
                        "avg_mw": row[7],
                    }

                    if current_section == "CENTRAL":
                        central.append(data)

                    elif current_section == "JV":
                        jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]

        words = page.extract_words()
        y_position = None

        # Find 3(B)
        for w in words:
            if "3(B)" in w["text"]:
                y_position = float(w["top"])
                break

        if y_position is None:
            return central, jv

        cropped_page = page.crop((0, y_position, page.width, page.height))
        tables = cropped_page.extract_tables()

        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row).upper()

                # ===============================
                # CENTRAL START
                # ===============================
                if joined.strip() == "ISGS":
                    current_section = "CENTRAL"
                    continue

                # ===============================
                # CENTRAL STOP
                # ===============================
                if "TOTAL ISGS" in joined:
                    current_section = None
                    continue

                # ===============================
                # JV START
                # ===============================
                if "JOINT VENTURE" in joined:
                    current_section = "JV"
                    continue

                # ===============================
                # JV STOP
                # ===============================
                if "TOTAL JOINT_VENTURE" in joined or "TOTAL JOINT VENTURE" in joined:
                    current_section = None
                    return central, jv  # HARD STOP HERE

                # Skip headers
                if "STATION" in joined and "CAPACITY" in joined:
                    continue

                if "PEAK MW" in joined:
                    continue

                if joined.startswith("TOTAL"):
                    continue

                # ===============================
                # COLLECT DATA
                # ===============================
                if (
                    current_section in ("CENTRAL", "JV")
                    and len(row) == 8
                    and row[0]
                ):
                    data = {
                        "station": row[0],
                        "installed_capacity_mw": row[1],
                        "peak_1900_mw": row[2],
                        "offpeak_0300_mw": row[3],
                        "day_peak_mw": row[4],
                        "day_peak_hrs": row[5],
                        "day_energy_net_mu": row[6],
                        "avg_mw": row[7],
                    }

                    if current_section == "CENTRAL":
                        central.append(data)
                    else:
                        jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return central, jv

        page = pdf.pages[2]

        # -----------------------------------------
        # STEP 1: FIND 3(B) TEXT POSITION
        # -----------------------------------------
        words = page.extract_words()
        y_position = None

        for w in words:
            if "3(B)" in w["text"]:
                y_position = float(w["top"])
                break

        if y_position is None:
            return central, jv

        # -----------------------------------------
        # STEP 2: CROP PAGE BELOW 3(B)
        # -----------------------------------------
        cropped_page = page.crop((0, y_position, page.width, page.height))

        tables = cropped_page.extract_tables()

        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row).upper()

                # STOP at IPP section
                if "IPP UNDER OPEN ACCESS" in joined:
                    return central, jv

                # Section switch
                if joined.strip() == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINT VENTURE" in joined:
                    current_section = "JV"
                    continue

                # Skip headers
                if "STATION" in joined and "CAPACITY" in joined:
                    continue

                if "PEAK MW" in joined:
                    continue

                if joined.startswith("TOTAL"):
                    continue

                # Collect valid rows
                if (
                    current_section in ("CENTRAL", "JV")
                    and len(row) == 8
                    and row[0]
                ):
                    data = {
                        "station": row[0],
                        "installed_capacity_mw": row[1],
                        "peak_1900_mw": row[2],
                        "offpeak_0300_mw": row[3],
                        "day_peak_mw": row[4],
                        "day_peak_hrs": row[5],
                        "day_energy_net_mu": row[6],
                        "avg_mw": row[7],
                    }

                    if current_section == "CENTRAL":
                        central.append(data)
                    else:
                        jv.append(data)

    return central, jv

    central = []
    jv = []

    with pdfplumber.open(pdf_path) as pdf:
        if len(pdf.pages) < 3:
            return [], []

        page = pdf.pages[2]
        tables = page.extract_tables()

        inside_3b = False
        current_section = None

        for table in tables:
            for row in table:
                if not row:
                    continue

                row = [c.strip() if c else "" for c in row]
                joined = " ".join(row)
                upper = joined.upper()

                if "3(B)" in upper and "REGIONAL" in upper:
                    inside_3b = True
                    continue

                if not inside_3b:
                    continue

                if "IPP UNDER OPEN ACCESS" in upper:
                    return central, jv

                if upper.strip() == "ISGS":
                    current_section = "CENTRAL"
                    continue

                if "JOINT VENTURE" in upper:
                    current_section = "JV"
                    continue

                if "STATION" in upper and "CAPACITY" in upper:
                    continue

                if "PEAK MW" in upper:
                    continue

                if upper.startswith("TOTAL"):
                    continue

                if (
                    current_section in ("CENTRAL", "JV")
                    and len(row) == 8
                    and row[0]
                ):
                    data = {
                        "station": row[0],
                        "installed_capacity_mw": row[1],
                        "peak_1900_mw": row[2],
                        "offpeak_0300_mw": row[3],
                        "day_peak_mw": row[4],
                        "day_peak_hrs": row[5],
                        "day_energy_net_mu": row[6],
                        "avg_mw": row[7],
                    }

                    if current_section == "CENTRAL":
                        central.append(data)
                    else:
                        jv.append(data)

    return central, jv

# ======================================================
# AUTO DETECT
# ======================================================
def auto_extract(pdf_path):
    print("🔍 Trying OLD pattern ...")
    central, jv = extract_table_3B_old(pdf_path)
    if central or jv:
        print("📄 OLD pattern detected")
        return central, jv

    print("🔍 Trying PATTERN 3 ...")
    central, jv = extract_table_3B_pattern3(pdf_path)
    if central or jv:
        print("📄 PATTERN 3 detected")
        return central, jv

    print("❌ No pattern matched")
    return [], []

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
# ======================================================
# PUSH TO MYSQL (UPDATED – DUPLICATE SAFE)
# ======================================================
# ======================================================
# PUSH TO MYSQL (UPDATED – COLUMN ALIGNMENT FIXED)
# ======================================================
# ======================================================
# PUSH TO MYSQL (FINAL CORRECT VERSION)
# ======================================================
# ======================================================
# PUSH TO MYSQL (FINAL CLEAN VERSION)
# ======================================================
# ======================================================
# PUSH TO MYSQL (FINAL WORKING VERSION)
# ======================================================
def push_to_mysql(report_date, central, jv):
    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor()

    sql = """
    INSERT IGNORE INTO {table} (
        report_date,
        station,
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
                clean_value(r.get("min_generation_hrs")),  # ✅ fixed name
                clean_value(r.get("day_energy_gross_mu")),
                clean_value(r.get("day_energy_net_mu")),
                clean_value(r.get("avg_mw")),
            ))

    insert_rows("srldc_3b_central", central)
    insert_rows("srldc_3b_jv", jv)

    conn.commit()
    cursor.close()
    conn.close()

    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor()

    sql = """
    INSERT IGNORE INTO {table} (
        report_date,
        station,
        installed_capacity_mw,
        peak_1900_mw,
        offpeak_0300_mw,
        day_peak_mw,
        day_peak_hrs,
        day_energy_net_mu,
        avg_mw
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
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
                clean_value(r.get("day_energy_net_mu")),
                clean_value(r.get("avg_mw")),
            ))

    insert_rows("srldc_3b_central", central)
    insert_rows("srldc_3b_jv", jv)

    conn.commit()
    cursor.close()
    conn.close()

    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor()

    sql = """
    INSERT IGNORE INTO {table} (
        report_date,
        station,
        installed_capacity_mw,
        peak_1900_mw,
        offpeak_0300_mw,
        day_peak_mw,
        day_peak_hrs,
        day_energy_net_mu,
        avg_mw
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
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
                clean_value(r.get("day_energy_net_mu")),
                clean_value(r.get("avg_mw")),
            ))

    insert_rows("srldc_3b_central", central)
    insert_rows("srldc_3b_jv", jv)

    conn.commit()
    cursor.close()
    conn.close()

    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor()

    sql = """
    INSERT IGNORE INTO {table} (
        report_date,
        station,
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
                None,  # min_generation_mw (not in pattern 3)
                None,  # min_generation_hrs (not in pattern 3)
                None,  # day_energy_gross_mu (not in pattern 3)
                clean_value(r.get("day_energy_net_mu")),
                clean_value(r.get("avg_mw")),
            ))

    insert_rows("srldc_3b_central", central)
    insert_rows("srldc_3b_jv", jv)

    conn.commit()
    cursor.close()
    conn.close()

    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor()

    # ✅ FULL COLUMN LIST MATCHING YOUR TABLE STRUCTURE
    sql = """
    INSERT IGNORE INTO {table} (
        report_date,
        station,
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
                None,  # min_generation_mw (not present in pattern 3)
                None,  # min_generation_hr (not present in pattern 3)
                None,  # day_energy_gross_mu (not present in pattern 3)
                clean_value(r.get("day_energy_net_mu")),
                clean_value(r.get("avg_mw")),
            ))

    insert_rows("srldc_3b_central", central)
    insert_rows("srldc_3b_jv", jv)

    conn.commit()
    cursor.close()
    conn.close()

    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor()

    # ✅ UPDATED: INSERT IGNORE prevents duplicate crash
    sql = """
    INSERT IGNORE INTO {table} (
        report_date, station,
        installed_capacity_mw,
        peak_1900_mw,
        offpeak_0300_mw,
        day_peak_mw,
        day_peak_hrs,
        day_energy_net_mu,
        avg_mw
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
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
