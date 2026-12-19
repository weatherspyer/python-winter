#!/usr/bin/env python3

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium_stealth import stealth
import time
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime
from zoneinfo import ZoneInfo
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
import os
import random
import traceback
import requests
import json
import threading
from collections import defaultdict

# -----------------------------
# CONFIG
# -----------------------------

SHEET_ID = "1Rvtty87YjHeyfTikr9mPSNeJypkf-Ks-IQk50xiPhSM"
IMAGE_DIR = "images"
LOG_DIR = "logs"
SCREENSHOT_DIR = "screenshots"
os.makedirs(IMAGE_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(SCREENSHOT_DIR, exist_ok=True)

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

SPREADSHEET_URL = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
WEBHOOK_URL = "https://script.google.com/macros/s/AKfycbzw8urLAI5RJNHsixvaQfRwKe-LBD2OwhXZJh8QBZkcPBZ8Y__5tcE6M7fnywm3N5NsMg/exec"

# Base URL template
BASE_MAP_URL = "https://www.wpc.ncep.noaa.gov/Prob_Precip/?zoom={zoom_param}"

# Timeouts (seconds)
PAGE_LOAD_TIMEOUT = 60
SCRIPT_TIMEOUT = 60
IMPLICIT_WAIT_TIMEOUT = 15
MAX_RUN_SECONDS = 480

# Cities configuration
CITIES = [
    {"zoom": "PBZ", "x_offset": -24, "y_offset": -396, "city_name": "Conneaut", "sheet_name": "Conneaut"},
    {"zoom": "PBZ", "x_offset": 92, "y_offset": -79, "city_name": "Shaler", "sheet_name": "Shaler"},
    {"zoom": "PBZ", "x_offset": -56, "y_offset": 209, "city_name": "Austintown", "sheet_name": "Austintown"},
    {"zoom": "PBZ", "x_offset": 510, "y_offset": 319, "city_name": "Haymarket", "sheet_name": "Haymarket"},
]

LAYERS = [
    {"name": "Snow", "value": "prob_sn", "prefix": "snow"},
    {"name": "Ice", "value": "prob_ice", "prefix": "ice"},
    {"name": "PQPF", "value": "pqpf", "prefix": "pqpf"},
]
SCENARIOS = ["low_end", "p25", "p50", "p75", "high_end", "expected"]
EXCEEDANCE_VALUES = ["0p10", "1p00", "2p00", "4p00", "6p00", "8p00", "12p0", "18p0"]

SENDER_EMAIL = os.getenv("EMAIL_USER")
EMAIL_PASSWORD = os.getenv("EMAIL_PASS")
RECIPIENT_EMAIL = os.getenv("EMAIL_RECIPIENT")

shot_counter = 0

# -----------------------------
# HELPER FUNCTIONS
# -----------------------------

def log_live(message, log_filename):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{timestamp} - {message}"
    print(line, flush=True)
    with open(log_filename, "a", encoding="utf-8") as log_file:
        log_file.write(line + "\n")
        log_file.flush()


def check_deadline(run_started_monotonic, log_filename, stage):
    elapsed = time.monotonic() - run_started_monotonic
    if elapsed > MAX_RUN_SECONDS:
        raise TimeoutError(f"Exceeded MAX_RUN_SECONDS ({MAX_RUN_SECONDS}s) during stage: {stage}")


def quit_driver_safely(driver, log_filename=None, timeout=15):
    if not driver:
        return

    def _quit():
        try:
            driver.quit()
        except Exception:
            pass

    t = threading.Thread(target=_quit, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive() and log_filename:
        log_live(f"driver.quit() timed out after {timeout}s; continuing cleanup.", log_filename)


def send_error_email(log_content, screenshot_path=None):
    if not SENDER_EMAIL or not EMAIL_PASSWORD or not RECIPIENT_EMAIL:
        print("Error email skipped: EMAIL_USER, EMAIL_PASS, or EMAIL_RECIPIENT not set.", flush=True)
        return

    subject = "Winter Check Script Failed"
    body = f"The script encountered an error:\n\n{log_content}"
    if screenshot_path and os.path.exists(screenshot_path):
        body += f"\n\nScreenshot saved at: {screenshot_path}"

    msg = MIMEMultipart()
    msg["From"] = SENDER_EMAIL
    msg["To"] = RECIPIENT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    if screenshot_path and os.path.exists(screenshot_path):
        with open(screenshot_path, "rb") as f:
            part = MIMEBase("application", "octet-stream")
            part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header(
                "Content-Disposition",
                f'attachment; filename="{os.path.basename(screenshot_path)}"',
            )
            msg.attach(part)

    raw_msg = msg.as_string()
    for attempt in range(1, 4):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
                server.login(SENDER_EMAIL, EMAIL_PASSWORD)
                server.sendmail(SENDER_EMAIL, RECIPIENT_EMAIL, raw_msg)
            print("Error email sent successfully!", flush=True)
            return
        except Exception as e:
            print(f"Attempt {attempt} failed to send error email: {e}", flush=True)
            if attempt < 3:
                time.sleep(3)


def dismiss_outdated_modal(driver, log_filename=None):
    try:
        proceed_buttons = driver.find_elements(
            By.XPATH,
            "//button[@data-bs-dismiss='modal' and normalize-space()='Proceed']",
        )
        for btn in proceed_buttons:
            if btn.is_displayed():
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                time.sleep(0.2)
                driver.execute_script("arguments[0].click();", btn)
                if log_filename:
                    log_live("Clicked 'Proceed' on Outdated Forecast Data modal.", log_filename)
                time.sleep(0.5)
                return True
    except Exception as e:
        if log_filename:
            log_live(f"Failed clicking 'Proceed' modal: {e}", log_filename)
    return False


def save_debug_screenshot(driver, tag, log_filename=None, include_state=True):
    global shot_counter
    shot_counter += 1
    ts = datetime.now().strftime("%H%M%S")
    path = os.path.join(SCREENSHOT_DIR, f"{shot_counter:02d}_{ts}_{tag}.png")

    extra = ""
    if include_state:
        try:
            tip = driver.find_element(By.ID, "map-tooltip-number").text.strip()
            sub = driver.find_element(By.ID, "map-tooltip-sublabel").text.strip()
            extra = f" | url={driver.current_url} | tip={tip!r} | sub={sub!r}"
        except Exception as e:
            extra = f" | state_err={e}"

    try:
        driver.save_screenshot(path)
        if log_filename:
            log_live(f"Screenshot saved: {path}{extra}", log_filename)
    except Exception as e:
        if log_filename:
            log_live(f"Screenshot failed ({tag}): {e}", log_filename)


def wait_for_tooltip_data(driver, map_area, timeout=60, log_filename=None):
    if log_filename:
        log_live("Waiting for tooltip and sublabel to populate...", log_filename)
    start_time = time.time()
    actions = ActionChains(driver)
    while time.time() - start_time < timeout:
        try:
            dismiss_outdated_modal(driver, log_filename)
            dx = random.randint(-50, 50)
            dy = random.randint(-50, 50)
            actions.move_to_element_with_offset(map_area, dx, dy).perform()
            time.sleep(0.8)

            tooltip_text = driver.find_element(By.ID, "map-tooltip-number").text.strip().replace(" in.", "")
            sublabel_text = driver.find_element(By.ID, "map-tooltip-sublabel").text.strip()

            if tooltip_text != "" and sublabel_text != "":
                if log_filename:
                    log_live(f"Tooltip ready ({tooltip_text}) and Sublabel ready ({sublabel_text})", log_filename)
                return True
        except Exception:
            dismiss_outdated_modal(driver, log_filename)
            time.sleep(0.5)
    if log_filename:
        log_live("Tooltip or Sublabel did not populate within timeout.", log_filename)
    return False


def collect_tooltip(driver, map_area, x_offset, y_offset, is_percent=False, log_filename=None):
    actions = ActionChains(driver)
    tooltip = ""
    for attempt in range(5):
        try:
            dismiss_outdated_modal(driver, log_filename)
            dx = random.randint(-5, 5)
            dy = random.randint(-5, 5)
            actions.move_to_element_with_offset(map_area, x_offset + dx, y_offset + dy).perform()
            time.sleep(0.4)
            tooltip = driver.find_element(By.ID, "map-tooltip-number").text.strip()
            tooltip = tooltip.replace(" in.", "")
            if is_percent:
                tooltip = tooltip.replace("%", "")
            if tooltip != "":
                break
        except Exception:
            dismiss_outdated_modal(driver, log_filename)
            time.sleep(0.3)
    if tooltip == "":
        save_debug_screenshot(driver, f"miss_{x_offset}_{y_offset}", log_filename)
        tooltip = "999"
    return tooltip


def safe_float(value, default=999.0):
    if not value:
        return default
    try:
        if str(value).strip().upper() in ["T", "TRACE"]:
            return 0.01
        return float(value)
    except ValueError:
        return default


def update_google_sheet(sheet, row_to_write):
    existing_data = sheet.get_all_values()
    if len(existing_data) > 1:
        sheet.insert_row([""], 2)
    sheet.update(values=[row_to_write], range_name="A2:AD2")


def check_and_click_refresh(driver, log_filename):
    dismiss_outdated_modal(driver, log_filename)
    try:
        buttons = driver.find_elements(By.ID, "refresh-button")
        if not buttons:
            log_live("Checked for refresh button: not present.", log_filename)
            dismiss_outdated_modal(driver, log_filename)
            return False

        refresh_button = buttons[0]
        displayed = refresh_button.is_displayed()
        enabled = refresh_button.is_enabled()
        log_live(f"Refresh button found (displayed={displayed}, enabled={enabled}).", log_filename)

        if not displayed or not enabled:
            dismiss_outdated_modal(driver, log_filename)
            return False

        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", refresh_button)
        time.sleep(0.2)

        try:
            refresh_button.click()
            log_live("Refresh button clicked via Selenium click().", log_filename)
        except Exception as click_err:
            log_live(f"Selenium click() failed ({click_err}); trying JS click.", log_filename)
            driver.execute_script("arguments[0].click();", refresh_button)
            log_live("Refresh button clicked via JS click().", log_filename)

        time.sleep(10)
        dismiss_outdated_modal(driver, log_filename)
        return True
    except Exception as e:
        log_live(f"Error while checking/clicking refresh button: {e}", log_filename)
        dismiss_outdated_modal(driver, log_filename)
        return False


def call_webhook_async(log_filename=None):
    payload = {"functionName": "checkAndNotify"}

    def _send():
        try:
            requests.post(WEBHOOK_URL, json=payload, timeout=15)
        except requests.exceptions.ReadTimeout:
            pass
        except Exception as e:
            msg = f"Webhook request failed: {e}"
            if log_filename:
                log_live(msg, log_filename)
            else:
                print(msg, flush=True)

    t = threading.Thread(target=_send, daemon=True)
    t.start()
    t.join(timeout=5)
    if log_filename:
        log_live("Webhook triggered", log_filename)
    else:
        print("Webhook triggered", flush=True)


# -----------------------------
# MAIN FUNCTION
# -----------------------------

def main():
    run_started_monotonic = time.monotonic()
    start_time = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S")
    log_filename = os.path.join(LOG_DIR, f"winter_check_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
    log_live(f"Script started at: {start_time}", log_filename)

    driver = None

    try:
        log_live("Authorizing Google Sheets client...", log_filename)
        creds = Credentials.from_service_account_file("credentials.json", scopes=GOOGLE_SCOPES)
        client = gspread.authorize(creds)
        spreadsheet = client.open_by_url(SPREADSHEET_URL)

        collected_data = {city["city_name"]: {} for city in CITIES}
        current_datetime_display = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S")
        expected_sublabel = ""

        log_live("Launching headless Chrome WebDriver...", log_filename)
        chrome_options = Options()
        chrome_options.add_argument("--window-size=2448,1500")
        chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_argument(
            "--user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        chrome_options.add_argument("--enable-webgl")
        chrome_options.add_argument("--enable-unsafe-swiftshader")
        chrome_options.add_argument("--use-gl=angle")
        chrome_options.add_argument("--use-angle=swiftshader")
        chrome_options.add_argument("--ignore-gpu-blocklist")

        driver = webdriver.Chrome(options=chrome_options)
        driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
        driver.set_script_timeout(SCRIPT_TIMEOUT)
        driver.implicitly_wait(IMPLICIT_WAIT_TIMEOUT)

        stealth(
            driver,
            languages=["en-US", "en"],
            vendor="Google Inc.",
            platform="MacIntel",
            webgl_vendor="Intel Inc.",
            renderer="Intel Iris OpenGL Engine",
            fix_hairline=True,
        )

        cities_by_zoom = defaultdict(list)
        for city in CITIES:
            cities_by_zoom[city["zoom"]].append(city)

        for zoom_param, regional_cities in cities_by_zoom.items():
            check_deadline(run_started_monotonic, log_filename, f"zoom {zoom_param} start")
            target_url = BASE_MAP_URL.format(zoom_param=zoom_param)
            log_live(f"Navigating to regional map URL: {target_url}", log_filename)
            driver.get(target_url)
            time.sleep(5)
            save_debug_screenshot(driver, f"{zoom_param}_01_initial_load", log_filename)

            dismiss_outdated_modal(driver, log_filename)
            check_and_click_refresh(driver, log_filename)
            save_debug_screenshot(driver, f"{zoom_param}_02_after_refresh", log_filename)
            map_area = WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.ID, "map")))

            # --- Collect Snow, Ice, PQPF ---
            for layer in LAYERS:
                check_deadline(run_started_monotonic, log_filename, f"layer {layer['name']}")
                dismiss_outdated_modal(driver, log_filename)
                driver.find_element(By.CSS_SELECTOR, f"a[value='{layer['value']}']").click()
                log_live(f"[{zoom_param}] Clicked {layer['name']} layer", log_filename)
                time.sleep(6)

                if check_and_click_refresh(driver, log_filename):
                    dismiss_outdated_modal(driver, log_filename)
                    driver.find_element(By.CSS_SELECTOR, f"a[value='{layer['value']}']").click()
                    log_live(f"[{zoom_param}] Re-clicked {layer['name']} layer after refresh", log_filename)
                    time.sleep(6)

                save_debug_screenshot(driver, f"{zoom_param}_03_layer_{layer['prefix']}", log_filename)

                for scenario in SCENARIOS:
                    check_deadline(run_started_monotonic, log_filename, f"{layer['name']} {scenario}")
                    dismiss_outdated_modal(driver, log_filename)
                    driver.find_element(By.CSS_SELECTOR, f"a[value='{scenario}']").click()
                    log_live(f"[{zoom_param}] {layer['name']} - switched to scenario: {scenario}", log_filename)
                    time.sleep(2)

                    if check_and_click_refresh(driver, log_filename):
                        dismiss_outdated_modal(driver, log_filename)
                        driver.find_element(By.CSS_SELECTOR, f"a[value='{scenario}']").click()
                        log_live(f"[{zoom_param}] Re-clicked scenario {scenario} after refresh", log_filename)
                        time.sleep(6)

                    if scenario == "low_end":
                        save_debug_screenshot(driver, f"{zoom_param}_04_{layer['prefix']}_{scenario}", log_filename)

                    wait_for_tooltip_data(driver, map_area, timeout=60, log_filename=log_filename)

                    if not expected_sublabel:
                        try:
                            parsed_label = driver.find_element(By.ID, "map-tooltip-sublabel").text.strip()
                            if parsed_label != "":
                                expected_sublabel = parsed_label
                                log_live(
                                    f"Successfully locked expected sublabel text: '{expected_sublabel}' (Parsing stopped for future loops)",
                                    log_filename,
                                )
                        except Exception:
                            pass

                    for city in regional_cities:
                        tooltip = collect_tooltip(
                            driver,
                            map_area,
                            city["x_offset"],
                            city["y_offset"],
                            log_filename=log_filename,
                        )
                        collected_data[city["city_name"]][f"{layer['prefix']}_{scenario}"] = tooltip
                        log_live(f"{city['city_name']} {layer['name']} {scenario} collected: {tooltip}", log_filename)

            # --- Snow exceedances ---
            check_deadline(run_started_monotonic, log_filename, "snow exceedances")
            dismiss_outdated_modal(driver, log_filename)
            driver.find_element(By.CSS_SELECTOR, "a[value='prob_sn']").click()
            log_live(f"[{zoom_param}] Clicked Snow layer for exceedances", log_filename)
            time.sleep(3)
            map_area = WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.ID, "map")))

            for value in EXCEEDANCE_VALUES:
                try:
                    check_deadline(run_started_monotonic, log_filename, f"exceedance {value}")
                    dismiss_outdated_modal(driver, log_filename)
                    driver.find_element(By.CSS_SELECTOR, f"a[value='{value}']").click()
                    log_live(f"[{zoom_param}] Clicked Snow exceedance {value}", log_filename)
                    time.sleep(2)

                    if check_and_click_refresh(driver, log_filename):
                        dismiss_outdated_modal(driver, log_filename)
                        driver.find_element(By.CSS_SELECTOR, f"a[value='{value}']").click()
                        log_live(f"[{zoom_param}] Re-clicked Snow exceedance {value} after refresh", log_filename)
                        time.sleep(6)

                    wait_for_tooltip_data(driver, map_area, timeout=45, log_filename=log_filename)

                    for city in regional_cities:
                        tooltip = collect_tooltip(
                            driver,
                            map_area,
                            city["x_offset"],
                            city["y_offset"],
                            is_percent=True,
                            log_filename=log_filename,
                        )
                        collected_data[city["city_name"]][f"snow_exceed_{value}"] = tooltip
                        log_live(f"{city['city_name']} Snow exceed {value} collected: {tooltip}", log_filename)
                except TimeoutError:
                    raise
                except Exception as e:
                    log_live(f"Failed to collect Snow exceedance {value} for region {zoom_param}: {e}", log_filename)

        end_time = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S")
        log_live(f"Script processing ended at: {end_time}", log_filename)

        final_sublabel = expected_sublabel if expected_sublabel else "Unknown Period"

        # --- Update Google Sheets ---
        log_live("Updating Google Sheets worksheets...", log_filename)
        for city in CITIES:
            sheet = spreadsheet.worksheet(city["sheet_name"])
            c_data = collected_data[city["city_name"]]

            row_to_write = [
                current_datetime_display,
                final_sublabel,
                safe_float(c_data.get("snow_low_end")),
                safe_float(c_data.get("snow_p25")),
                safe_float(c_data.get("snow_p50")),
                safe_float(c_data.get("snow_p75")),
                safe_float(c_data.get("snow_high_end")),
                safe_float(c_data.get("snow_expected")),
                safe_float(c_data.get("ice_low_end")),
                safe_float(c_data.get("ice_p25")),
                safe_float(c_data.get("ice_p50")),
                safe_float(c_data.get("ice_p75")),
                safe_float(c_data.get("ice_high_end")),
                safe_float(c_data.get("ice_expected")),
                safe_float(c_data.get("pqpf_low_end")),
                safe_float(c_data.get("pqpf_p25")),
                safe_float(c_data.get("pqpf_p50")),
                safe_float(c_data.get("pqpf_p75")),
                safe_float(c_data.get("pqpf_high_end")),
                safe_float(c_data.get("pqpf_expected")),
                safe_float(c_data.get("snow_exceed_0p10")),
                safe_float(c_data.get("snow_exceed_1p00")),
                safe_float(c_data.get("snow_exceed_2p00")),
                safe_float(c_data.get("snow_exceed_4p00")),
                safe_float(c_data.get("snow_exceed_6p00")),
                safe_float(c_data.get("snow_exceed_8p00")),
                safe_float(c_data.get("snow_exceed_12p0")),
                safe_float(c_data.get("snow_exceed_18p0")),
                start_time,
                end_time,
            ]
            update_google_sheet(sheet, row_to_write)
            log_live(f"Updated Google Sheet for {city['city_name']}", log_filename)

        # --- Call Webhook ---
        call_webhook_async(log_filename)

    except Exception:
        screenshot_path = os.path.join(SCREENSHOT_DIR, f"winter_error_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")
        saved_screenshot = None
        if driver:
            try:
                driver.save_screenshot(screenshot_path)
                saved_screenshot = screenshot_path
                log_live(f"Saved screenshot: {screenshot_path}", log_filename)
            except Exception as se:
                log_live(f"Failed to capture screenshot: {se}", log_filename)

        log_content = traceback.format_exc()
        log_live(f"Unhandled exception:\n{log_content}", log_filename)
        send_error_email(log_content, saved_screenshot)
        raise

    finally:
        quit_driver_safely(driver, log_filename=log_filename, timeout=15)


if __name__ == "__main__":
    main()
