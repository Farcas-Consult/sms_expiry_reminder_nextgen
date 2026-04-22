"""
Configuration for the GymMaster → Onfon SMS expiry reminder script.

All values are read from environment variables. Use a .env file in the project
root for local development (see .env.example). Do not commit .env.
"""

import os
from pathlib import Path

# Load .env from project root if present (optional)
try:
    from dotenv import load_dotenv

    _root = Path(__file__).resolve().parent
    load_dotenv(_root / ".env")
except ImportError:
    pass

# GymMaster Gatekeeper API
# Preferred configuration for member & membership data.
GATEKEEPER_SITE_NAME = os.getenv("GATEKEEPER_SITE_NAME", "").strip()
GATEKEEPER_API_KEY = os.getenv("GATEKEEPER_API_KEY", "").strip()

_gatekeeper_base_env = os.getenv("GATEKEEPER_BASE_URL", "").strip()
if _gatekeeper_base_env:
    GATEKEEPER_BASE_URL = _gatekeeper_base_env
elif GATEKEEPER_SITE_NAME:
    GATEKEEPER_BASE_URL = (
        f"https://{GATEKEEPER_SITE_NAME}.gymmasteronline.com/gatekeeper_api/v2"
    )
else:
    # Fallback placeholder; script will log an error if left unchanged.
    GATEKEEPER_BASE_URL = "https://your-site.gymmasteronline.com/gatekeeper_api/v2"

# Legacy portal API config (no longer used by the script, kept for backwards
# compatibility in case other tools rely on it).
GYMMASTER_API_KEY = os.getenv("GYMMASTER_API_KEY", "")
GYMMASTER_BASE_URL = os.getenv(
    "GYMMASTER_BASE_URL",
    "https://your-gym.gymmaster.com/portal/api/v1",
)

# Onfon
ONFON_API_KEY = os.getenv("ONFON_API_KEY", "")
ONFON_CLIENT_ID = os.getenv("ONFON_CLIENT_ID", "")
ONFON_ACCESS_KEY = os.getenv("ONFON_ACCESS_KEY", "")
ONFON_SENDER_ID = os.getenv("ONFON_SENDER_ID", "YourGymName")
ONFON_URL = os.getenv(
    "ONFON_URL",
    "https://api.onfonmedia.co.ke/v1/sms/SendBulkSMS",
)

# Message — {name} and {date} will be replaced dynamically
SMS_TEMPLATE = os.getenv(
    "SMS_TEMPLATE",
    "Hi {name}, your membership at Nextgen Gym expires tomorrow ({date}). "
    "Please renew to avoid interruption. Call us on 0746390390.",
)

# Logging
LOG_FILE = os.getenv("SMS_REMINDER_LOG_FILE", "logs/sms.log")
try:
    LOG_MAX_BYTES = int(os.getenv("SMS_REMINDER_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
except ValueError:
    LOG_MAX_BYTES = 5 * 1024 * 1024

try:
    LOG_BACKUP_COUNT = int(os.getenv("SMS_REMINDER_LOG_BACKUP_COUNT", "7"))
except ValueError:
    LOG_BACKUP_COUNT = 7

# Behaviour toggles
# If True (or 1), the script will not call the Onfon API for real members; it only builds and logs the payload.
_dry_run = os.getenv("SMS_REMINDER_DRY_RUN", "true").strip().lower()
DRY_RUN = _dry_run in ("1", "true", "yes", "on")

# Gatekeeper API date adjustment.
# Use this when the API end date is consistently offset from the business/UI date.
# Example: if the API shows 2026-04-23 while the UI/business expiry is 2026-04-22,
# set this to 1 so a "tomorrow" reminder matches API date = tomorrow + 1 day.
try:
    SMS_REMINDER_API_ENDDATE_OFFSET_DAYS = int(
        os.getenv("SMS_REMINDER_API_ENDDATE_OFFSET_DAYS", "0")
    )
except ValueError:
    SMS_REMINDER_API_ENDDATE_OFFSET_DAYS = 0

# Optional: when DRY_RUN is true, send one real SMS to this number to verify Onfon (e.g. 254712345678).
# No SMS are sent to expiring members; only this test number receives one message.
SMS_REMINDER_TEST_PHONE = os.getenv("SMS_REMINDER_TEST_PHONE", "").strip()

# Network
try:
    REQUEST_TIMEOUT_SECONDS = int(os.getenv("SMS_REMINDER_REQUEST_TIMEOUT", "10"))
except ValueError:
    REQUEST_TIMEOUT_SECONDS = 10

