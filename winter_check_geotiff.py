#!/usr/bin/env python3

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import math
import os
import re
import smtplib
import threading
import time
import traceback
from typing import Any
from zoneinfo import ZoneInfo

import gspread
from google.oauth2.service_account import Credentials
from pyproj import Transformer
import rasterio
import requests

# -----------------------------
# CONFIG
# -----------------------------

WINTER_CHECK_SHEET_ID = "1Rvtty87YjHeyfTikr9mPSNeJypkf-Ks-IQk50xiPhSM"
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()

USER_AGENT = os.getenv(
    "WPC_USER_AGENT",
    "wpc-ppp-geotiff-checker/1.0 (github-actions)",
)

LOG_DIR = "logs"
os.makedirs(LOG_DIR, exist_ok=True)

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

PPP_BASE = "https://www.wpc.ncep.noaa.gov/Prob_Precip"
REGION = "co"

CITIES = [
    {"city_name": "Conneaut", "sheet_name": "Conneaut", "lat": 41.87034773138806, "lon": -80.60000448519963},
    {"city_name": "Shaler", "sheet_name": "Shaler", "lat": 40.55063216615317, "lon": -79.97748935140683},
    {"city_name": "Austintown", "sheet_name": "Austintown", "lat": 41.09072620312663, "lon": -80.76744510196711},
    #{"city_name": "Haymarket", "sheet_name": "Haymarket", "lat": 38.86799243156408, "lon": -77.66374799739877},
    {"city_name": "Haymarket", "sheet_name": "Haymarket", "lat": 46.55906012796433, "lon": -91.34973761921904},
]

SCENARIOS = [
    ("low_end", "ip0p10"),
    ("p25", "ip0p25"),
    ("p50", "ip0p50"),
    ("p75", "ip0p75"),
    ("high_end", "ip0p90"),
    ("expected", "ipndfd"),
]

EXCEEDANCE_CODES = [
    ("0p10", "ige0p10"),
    ("1p00", "ige1p00"),
    ("2p00", "ige2p00"),
    ("4p00", "ige4p00"),
    ("6p00", "ige6p00"),
    ("8p00", "ige8p00"),
    ("12p0", "ige12p0"),
    ("18p0", "ige18p0"),
]

PTYPE_PREFIX = {
    "snow": "pw",
    "ice": "pz",
    "pqpf": "pp",
}

SENDER_EMAIL = os.getenv("EMAIL_USER")
EMAIL_PASSWORD = os.getenv("EMAIL_PASS")
RECIPIENT_EMAIL = os.getenv("EMAIL_RECIPIENT")
ET = ZoneInfo("America/New_York")


# -----------------------------
# LOGGING & NOTIFICATIONS
# -----------------------------

def log_live(message: str, log_filename: str) -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{timestamp} - {message}"
    print(line)
    with open(log_filename, "a", encoding="utf-8") as log_file:
        log_file.write(line + "\n")


def send_error_email(log_content: str, log_filename: str | None = None) -> None:
    if not SENDER_EMAIL or not EMAIL_PASSWORD or not RECIPIENT_EMAIL:
        print("Error email skipped: EMAIL_USER, EMAIL_PASS, or EMAIL_RECIPIENT not set.")
        return

    msg = MIMEMultipart()
    msg["From"] = SENDER_EMAIL
    msg["To"] = RECIPIENT_EMAIL
    msg["Subject"] = "Winter Check Script Failed"
    msg.attach(MIMEText(f"The script encountered an error:\n\n{log_content}", "plain"))

    if log_filename and os.path.exists(log_filename):
        with open(log_filename, "rb") as f:
            part = MIMEBase("application", "octet-stream")
            part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header(
                "Content-Disposition",
                f'attachment; filename="{os.path.basename(log_filename)}"',
            )
            msg.attach(part)

    raw_msg = msg.as_string()
    for attempt in range(1, 4):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
                server.login(SENDER_EMAIL, EMAIL_PASSWORD)
                server.sendmail(SENDER_EMAIL, RECIPIENT_EMAIL, raw_msg)
            print("Error email sent successfully!")
            return
        except Exception as e:
            print(f"Attempt {attempt} failed to send error email: {e}")
            if attempt < 3:
                time.sleep(3)


def call_webhook_async(log_filename: str | None = None) -> None:
    if not WEBHOOK_URL:
        msg = "Webhook skipped: WEBHOOK_URL not set"
        if log_filename:
            log_live(msg, log_filename)
        else:
            print(msg)
        return

    payload = {"functionName": "checkAndNotify"}
    t0 = time.monotonic()

    def _log(msg: str) -> None:
        if log_filename:
            log_live(msg, log_filename)
        else:
            print(msg)

    try:
        # Apps Script /exec returns a 302 redirect to script.googleusercontent.com;
        # requests follows it on POST, and checkAndNotify can take tens of seconds.
        resp = requests.post(
            WEBHOOK_URL,
            json=payload,
            headers={"User-Agent": USER_AGENT},
            timeout=240,
            allow_redirects=True,
        )
        elapsed = time.monotonic() - t0
        _log(f"Webhook HTTP {resp.status_code} in {elapsed:.1f}s")

        content_type = resp.headers.get("Content-Type", "")
        resp.raise_for_status()

        try:
            data = resp.json()
        except ValueError:
            _log(f"Webhook returned non-JSON ({content_type}): {resp.text[:500]}")
            return

        status = data.get("status", "unknown")
        message = data.get("message", "")
        _log(f"Webhook status={status} message={message!r}")

        gas_logs = data.get("logs") or []
        if gas_logs:
            for line in gas_logs:
                _log(f"[GAS] {line}")
        else:
            _log("[GAS] (no logs returned)")

        if status != "success":
            _log(f"Webhook error payload: {data}")

    except requests.exceptions.Timeout:
        elapsed = time.monotonic() - t0
        _log(f"Webhook timed out after {elapsed:.1f}s (checkAndNotify may still be running in GAS)")
    except Exception as e:
        elapsed = time.monotonic() - t0
        _log(f"Webhook request failed after {elapsed:.1f}s: {e}")


# -----------------------------
# WPC PPP CYCLE & GEOTIFF HELPERS
# -----------------------------

def get_cycle(region: str = REGION, session: requests.Session | None = None) -> str:
    client = session or requests
    r = client.get(f"{PPP_BASE}/current_cycle_{region}.js", timeout=15)
    r.raise_for_status()
    m = re.search(r"window\.cycle\s*=\s*['\"](\d+)['\"]", r.text)
    if not m:
        raise ValueError("Could not parse window.cycle")
    return m.group(1)


def parse_cycle_dt(cycle: str) -> datetime:
    return datetime(
        int(cycle[0:4]),
        int(cycle[4:6]),
        int(cycle[6:8]),
        int(cycle[8:10]),
        tzinfo=timezone.utc,
    )


def build_keys_and_times(cycle: str, region: str = REGION) -> dict[str, tuple[datetime, datetime]]:
    cycle_dt = parse_cycle_dt(cycle)
    cycle_hour_str = f"{cycle_dt.hour:02d}"
    cycle_hour = cycle_dt.hour
    offset = cycle_hour % 6
    start = 6 - offset
    is_shifted_group = cycle_hour in {6, 7, 8, 9, 10, 11, 18, 19, 20, 21}

    if region == "co":
        if cycle_hour_str in {
            "00", "01", "02", "03", "04", "05",
            "11", "12", "13", "14", "15", "16", "17",
            "22", "23",
        }:
            accum_periods = [6, 12, 24, 36, 48, 72]
        else:
            accum_periods = [6, 12, 24, 36, 48, 66]
        end = (
            (max(accum_periods) + 6 - offset)
            if cycle_hour_str in {"11", "22", "23"}
            else (max(accum_periods) - offset)
        )
    else:
        if cycle_hour_str in {
            "00", "01", "02", "03", "04", "05",
            "13", "14", "15", "16", "17",
            "22", "23",
        }:
            accum_periods = [6, 12, 24, 36, 48, 72]
        elif cycle_hour_str in {"06", "07", "08", "09", "10", "11", "18", "19", "20", "21"}:
            accum_periods = [6, 12, 24, 36, 48, 66]
        else:
            accum_periods = [6, 12, 24, 36, 48, 60]
        end = (
            (max(accum_periods) + 6 - offset)
            if cycle_hour_str in {"22", "23"}
            else (max(accum_periods) - offset)
        )

    target_first_step = (54 if is_shifted_group else 48) - offset
    pairs: list[tuple[int, int]] = []
    steps = (end - start) // 6 + 1
    for i in range(steps):
        f_step = start + i * 6
        for period in accum_periods:
            if period == 48:
                if f_step >= target_first_step and ((f_step - target_first_step) % 12 == 0):
                    pairs.append((period, f_step))
            elif f_step >= period - offset:
                pairs.append((period, f_step))
    pairs.append((max(accum_periods), end))

    out: dict[str, tuple[datetime, datetime]] = {}
    for period, f_step in pairs:
        key = f"{period:02d}f{f_step:03d}"
        end_dt = cycle_dt + timedelta(hours=f_step)
        start_dt = end_dt - timedelta(hours=period)
        out[key] = (start_dt, end_dt)
    return out


def format_value(val: float, prefix: str, is_percent: bool) -> float | None:
    if val is None or math.isnan(val) or val < 0:
        return None
    if is_percent:
        return float(math.floor(val * 100))
    if prefix == "pw":
        return math.floor(val * 10) / 10
    return math.floor(val * 100) / 100


def fmt_et_short(dt: datetime) -> str:
    et_dt = dt.astimezone(ET)
    hour_12 = et_dt.strftime("%I").lstrip("0") or "12"
    ampm = "a" if et_dt.hour < 12 else "p"
    return f"{hour_12}{ampm} {et_dt:%a}"


def sample_geotiff_for_cities(
    step_label: str,
    url: str,
    cities: list[dict[str, Any]],
    prefix: str,
    is_percent: bool,
    transformers: dict[str, Transformer],
    log_filename: str,
) -> dict[str, float]:
    results: dict[str, float] = {c["city_name"]: 999.0 for c in cities}
    t0 = time.monotonic()
    log_live(f"STEP START: getting {step_label} -> {url}", log_filename)
    try:
        with rasterio.open(url) as src:
            crs_key = str(src.crs) if src.crs else "EPSG:4326"
            if src.crs and crs_key != "EPSG:4326":
                if crs_key not in transformers:
                    transformers[crs_key] = Transformer.from_crs("EPSG:4326", src.crs, always_xy=True)
                tr = transformers[crs_key]
            else:
                tr = None

            t = src.transform
            for city in cities:
                lat, lon = city["lat"], city["lon"]
                x, y = tr.transform(lon, lat) if tr else (lon, lat)
                px = math.floor((x - t.c) / t.a)
                py = math.floor((t.f - y) / (-t.e))

                if not (0 <= px < src.width and 0 <= py < src.height):
                    log_live(f"Out of bounds for {city['city_name']} ({px}, {py}) on {step_label}", log_filename)
                    continue

                raw = float(src.read(1, window=rasterio.windows.Window(px, py, 1, 1))[0, 0])
                formatted = format_value(raw, prefix, is_percent)
                if formatted is not None:
                    results[city["city_name"]] = formatted
        elapsed = time.monotonic() - t0
        log_live(f"STEP DONE: {step_label} ({elapsed:.2f}s) -> {results}", log_filename)
    except Exception as exc:
        elapsed = time.monotonic() - t0
        log_live(f"STEP FAIL: {step_label} ({elapsed:.2f}s) -> {exc}", log_filename)
    return results


def update_google_sheet(sheet: gspread.Worksheet, row_to_write: list[Any]) -> None:
    existing_data = sheet.get_all_values()
    if len(existing_data) > 1:
        sheet.insert_row([""], 2)
    sheet.update(values=[row_to_write], range_name="A2:AD2")


# -----------------------------
# MAIN
# -----------------------------

def main(dry_run: bool = False) -> None:
    start_dt_et = datetime.now(ET)
    start_time = start_dt_et.strftime("%Y-%m-%d %H:%M:%S")
    log_filename = os.path.join(LOG_DIR, f"winter_check_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
    log_live(f"Script started at: {start_time} (dry_run={dry_run})", log_filename)
    log_live("Custom User-Agent configured", log_filename)

    try:
        log_live("STEP START: fetching active WPC PPP cycle", log_filename)
        with requests.Session() as session:
            session.headers.update({"User-Agent": USER_AGENT})
            cycle = get_cycle(REGION, session=session)

        fcst_times = build_keys_and_times(cycle, REGION)
        max_accum = max(int(k.split("f")[0]) for k in fcst_times)
        key = sorted(k for k in fcst_times if k.startswith(f"{max_accum:02d}f"))[-1]
        _, fhour = map(int, key.split("f"))
        valid_start_utc, valid_end_utc = fcst_times[key]

        final_sublabel = f"{fmt_et_short(valid_start_utc)} \u2013 {fmt_et_short(valid_end_utc)}"
        log_live(f"STEP DONE: cycle={cycle}, key={key}, sublabel={final_sublabel}", log_filename)

        collected_data: dict[str, dict[str, float]] = defaultdict(dict)
        transformers: dict[str, Transformer] = {}

        gdal_env = rasterio.Env(
            GDAL_HTTP_USER_AGENT=USER_AGENT,
            GDAL_HTTP_TIMEOUT="20",
            GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        )

        with gdal_env:
            # Scenarios: Snow, Ice, PQPF
            for layer_name, prefix in PTYPE_PREFIX.items():
                for scenario_name, code in SCENARIOS:
                    step_label = f"{layer_name} {scenario_name.replace('_', ' ')}"
                    url = (
                        f"{PPP_BASE}/hourly-data/{REGION}/{cycle}/geotiff/"
                        f"ppp_ndfd_{REGION}_{prefix}{max_accum:02d}{code}_{cycle}f{fhour:03d}.geotiff"
                    )
                    vals = sample_geotiff_for_cities(
                        step_label, url, CITIES, prefix, False, transformers, log_filename
                    )
                    for city_name, val in vals.items():
                        collected_data[city_name][f"{layer_name}_{scenario_name}"] = val

            # Snow exceedances
            for exc_key, code in EXCEEDANCE_CODES:
                exc_label = f"snow exceed {exc_key.replace('p', '.')}in"
                url = (
                    f"{PPP_BASE}/hourly-data/{REGION}/{cycle}/geotiff/"
                    f"ppp_ndfd_{REGION}_pw{max_accum:02d}{code}_{cycle}f{fhour:03d}.geotiff"
                )
                vals = sample_geotiff_for_cities(
                    exc_label, url, CITIES, "pw", True, transformers, log_filename
                )
                for city_name, val in vals.items():
                    collected_data[city_name][f"snow_exceed_{exc_key}"] = val

        end_time = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
        current_datetime_display = start_time

        log_live("STEP START: assembling A2:AD2 rows for all cities", log_filename)
        rows_by_city: dict[str, list[Any]] = {}
        for city in CITIES:
            c_data = collected_data[city["city_name"]]
            rows_by_city[city["sheet_name"]] = [
                current_datetime_display,
                final_sublabel,
                c_data.get("snow_low_end", 999.0),
                c_data.get("snow_p25", 999.0),
                c_data.get("snow_p50", 999.0),
                c_data.get("snow_p75", 999.0),
                c_data.get("snow_high_end", 999.0),
                c_data.get("snow_expected", 999.0),
                c_data.get("ice_low_end", 999.0),
                c_data.get("ice_p25", 999.0),
                c_data.get("ice_p50", 999.0),
                c_data.get("ice_p75", 999.0),
                c_data.get("ice_high_end", 999.0),
                c_data.get("ice_expected", 999.0),
                c_data.get("pqpf_low_end", 999.0),
                c_data.get("pqpf_p25", 999.0),
                c_data.get("pqpf_p50", 999.0),
                c_data.get("pqpf_p75", 999.0),
                c_data.get("pqpf_high_end", 999.0),
                c_data.get("pqpf_expected", 999.0),
                c_data.get("snow_exceed_0p10", 999.0),
                c_data.get("snow_exceed_1p00", 999.0),
                c_data.get("snow_exceed_2p00", 999.0),
                c_data.get("snow_exceed_4p00", 999.0),
                c_data.get("snow_exceed_6p00", 999.0),
                c_data.get("snow_exceed_8p00", 999.0),
                c_data.get("snow_exceed_12p0", 999.0),
                c_data.get("snow_exceed_18p0", 999.0),
                start_time,
                end_time,
            ]
        log_live("STEP DONE: rows assembled", log_filename)

        if dry_run:
            for sheet_name, row in rows_by_city.items():
                log_live(f"[DRY RUN] {sheet_name}: {row}", log_filename)
        else:
            log_live("STEP START: authenticating Google Sheets client", log_filename)
            creds = Credentials.from_service_account_file("credentials.json", scopes=GOOGLE_SCOPES)
            client = gspread.authorize(creds)
            spreadsheet = client.open_by_key(WINTER_CHECK_SHEET_ID)

            for city in CITIES:
                sheet_name = city["sheet_name"]
                log_live(f"STEP START: updating Google Sheet tab {sheet_name}", log_filename)
                sheet = spreadsheet.worksheet(sheet_name)
                update_google_sheet(sheet, rows_by_city[sheet_name])
                log_live(f"STEP DONE: updated Google Sheet tab {sheet_name}", log_filename)

            log_live("STEP START: triggering Apps Script webhook", log_filename)
            call_webhook_async(log_filename)

        log_live(f"Script processing ended at: {end_time}", log_filename)

    except Exception:
        log_content = traceback.format_exc()
        log_live(f"Unhandled exception:\n{log_content}", log_filename)
        send_error_email(log_content, log_filename)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="WPC PPP GeoTIFF winter check")
    parser.add_argument("--dry-run", action="store_true", help="Sample GeoTIFFs and print rows without updating Sheets or webhook")
    args = parser.parse_args()
    main(dry_run=args.dry_run)
