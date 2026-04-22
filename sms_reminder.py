import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, List, Optional

import requests
from requests import RequestException, Session

from config import (
    GATEKEEPER_API_KEY,
    GATEKEEPER_BASE_URL,
    GATEKEEPER_SITE_NAME,
    GYMMASTER_API_KEY,
    GYMMASTER_BASE_URL,
    LOG_BACKUP_COUNT,
    LOG_FILE,
    LOG_MAX_BYTES,
    ONFON_API_KEY,
    ONFON_CLIENT_ID,
    ONFON_SENDER_ID,
    ONFON_URL,
    REQUEST_TIMEOUT_SECONDS,
    SMS_REMINDER_API_ENDDATE_OFFSET_DAYS,
    SMS_TEMPLATE,
)


@dataclass
class MemberForSms:
    name: str
    raw_phone: str
    normalized_phone: str
    enddate: str
    member_id: Any


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def configure_logging() -> None:
    log_dir = os.path.dirname(LOG_FILE)
    if log_dir and not os.path.exists(log_dir):
        os.makedirs(log_dir, exist_ok=True)

    root_logger = logging.getLogger()
    if root_logger.handlers:
        root_logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)


# ---------------------------------------------------------------------------
# HTTP session
# ---------------------------------------------------------------------------

def get_requests_session() -> Session:
    session = requests.Session()
    if GATEKEEPER_SITE_NAME and GATEKEEPER_API_KEY:
        session.auth = (GATEKEEPER_SITE_NAME, GATEKEEPER_API_KEY)
    return session


# ---------------------------------------------------------------------------
# GymMaster — Gatekeeper (membership / expiry data)
# ---------------------------------------------------------------------------

def get_members(session: Session) -> List[Dict[str, Any]]:
    """Fetch all members from the GymMaster Gatekeeper API."""
    url = f"{GATEKEEPER_BASE_URL.rstrip('/')}/members"
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    except RequestException:
        logging.exception("Failed to fetch members from GymMaster Gatekeeper API")
        return []

    if resp.status_code != 200:
        logging.error(
            "Gatekeeper /members request failed: status=%s body=%s",
            resp.status_code,
            resp.text,
        )
        return []

    try:
        data = resp.json()
    except ValueError:
        logging.error("Gatekeeper /members response was not valid JSON: %s", resp.text)
        return []

    if isinstance(data, dict):
        members = data.get("members")
        if isinstance(members, list):
            return members

    logging.error("Unexpected Gatekeeper /members payload structure: %s", data)
    return []


def gatekeeper_date_to_str(enddate_obj: Any) -> Optional[str]:
    """Normalise a Gatekeeper enddate value to YYYY-MM-DD, or None."""
    if enddate_obj is None:
        return None

    if isinstance(enddate_obj, dict):
        year = enddate_obj.get("year")
        month = enddate_obj.get("month")
        day = enddate_obj.get("day")
        if year and month and day:
            try:
                return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
            except (TypeError, ValueError):
                return None
        return None

    if isinstance(enddate_obj, str):
        value = enddate_obj.strip()
        if not value or value.lower() == "open ended":
            return None
        return value

    return None


def _member_has_renewal_on_or_after(
    memberships: List[Dict[str, Any]], target_date: str
) -> bool:
    """Return True if any membership starts on or after target_date (member has already renewed)."""
    for ms in memberships:
        start_str = gatekeeper_date_to_str(ms.get("startdate"))
        if start_str and start_str >= target_date:
            return True
    return False


def shift_ymd_str(date_str: str, offset_days: int) -> Optional[str]:
    """Shift a YYYY-MM-DD string by offset_days and return YYYY-MM-DD."""
    try:
        parsed = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        logging.warning("Unable to parse date '%s' for offset adjustment", date_str)
        return None
    return (parsed + timedelta(days=offset_days)).strftime("%Y-%m-%d")


def find_members_expiring_on(
    members: List[Dict[str, Any]], target_date: str
) -> List[Dict[str, Any]]:
    """Return Gatekeeper member records whose membership expires on target_date."""
    results: List[Dict[str, Any]] = []
    seen_ids: set = set()
    api_match_date = shift_ymd_str(target_date, SMS_REMINDER_API_ENDDATE_OFFSET_DAYS)
    if api_match_date is None:
        logging.error("Could not derive API match date from target date %s", target_date)
        return results

    if SMS_REMINDER_API_ENDDATE_OFFSET_DAYS:
        logging.info(
            "Applying API end-date offset: business target=%s -> API match date=%s (offset=%+d)",
            target_date,
            api_match_date,
            SMS_REMINDER_API_ENDDATE_OFFSET_DAYS,
        )

    for member in members:
        member_id = member.get("id") or member.get("memberid")
        if member_id is None:
            continue

        memberships = member.get("membership") or []
        if not isinstance(memberships, list):
            continue

        for ms in memberships:
            enddate = gatekeeper_date_to_str(ms.get("enddate"))
            if not enddate or enddate != api_match_date:
                continue

            if member_id in seen_ids:
                logging.info(
                    "Member id=%s has multiple memberships expiring on %s; "
                    "only one SMS will be sent",
                    member_id,
                    target_date,
                )
                continue

            if _member_has_renewal_on_or_after(memberships, target_date):
                logging.info(
                    "Member id=%s has a future/upcoming membership; skipping expiry reminder",
                    member_id,
                )
                continue

            results.append(
                {
                    "memberid": member_id,
                    "name": str(member.get("name") or "Member"),
                    "enddate": target_date,
                    "api_enddate": enddate,
                }
            )
            seen_ids.add(member_id)

    logging.info(
        "Found %d member(s) with memberships expiring on %s",
        len(results),
        target_date,
    )
    return results


# ---------------------------------------------------------------------------
# GymMaster — Portal API (contact / phone data)
# ---------------------------------------------------------------------------

def get_portal_members(session: Session) -> List[Dict[str, Any]]:
    """Fetch all members from the GymMaster portal API for contact details."""
    if not GYMMASTER_API_KEY or not GYMMASTER_BASE_URL:
        logging.error(
            "Portal API configuration missing; GYMMASTER_API_KEY or "
            "GYMMASTER_BASE_URL is not set."
        )
        return []

    url = f"{GYMMASTER_BASE_URL.rstrip('/')}/members"
    try:
        resp = session.get(
            url,
            params={"api_key": GYMMASTER_API_KEY},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except RequestException:
        logging.exception("Failed to fetch members from GymMaster portal API")
        return []

    if resp.status_code != 200:
        logging.error(
            "Portal /members request failed: status=%s body=%s",
            resp.status_code,
            resp.text,
        )
        return []

    try:
        data = resp.json()
    except ValueError:
        logging.error("Portal /members response was not valid JSON: %s", resp.text)
        return []

    if isinstance(data, list):
        return data

    if isinstance(data, dict):
        for key in ("members", "data", "member", "results", "result", "items"):
            members = data.get(key)
            if isinstance(members, list):
                return members
        logging.error(
            "Unexpected portal /members payload; top-level keys: %s",
            list(data.keys()),
        )
    else:
        logging.error(
            "Unexpected portal /members payload type: %s", type(data).__name__
        )
    return []


def build_portal_member_index(
    portal_members: List[Dict[str, Any]],
) -> Dict[int, Dict[str, Any]]:
    """Index portal members by integer member id, keeping only those with a phone."""
    index: Dict[int, Dict[str, Any]] = {}

    for m in portal_members:
        member_id = m.get("memberid") or m.get("id")
        if member_id is None:
            continue
        try:
            member_id_int = int(member_id)
        except (TypeError, ValueError):
            continue

        phone = m.get("phonecell") or m.get("phone")
        if not phone:
            continue

        index[member_id_int] = {
            "raw_phone": phone,
            "receivesms": m.get("receivesms"),
        }

    logging.info("Built portal member index with %d entries", len(index))
    return index


# ---------------------------------------------------------------------------
# Phone normalisation
# ---------------------------------------------------------------------------

def normalize_phone(raw_phone: str) -> Optional[str]:
    """Return an Onfon-compatible number (e.g. 2547XXXXXXXX), or None."""
    if not raw_phone:
        return None

    digits = re.sub(r"\D", "", raw_phone)

    if len(digits) == 10 and digits.startswith("0"):
        return "254" + digits[1:]

    if len(digits) == 12 and digits.startswith("254"):
        return digits

    logging.warning(
        "Unable to normalise phone '%s' (digits='%s'); member will be skipped",
        raw_phone,
        digits,
    )
    return None


# ---------------------------------------------------------------------------
# Merge expiry + phone data
# ---------------------------------------------------------------------------

def attach_phones_to_expiring(
    expiring: List[Dict[str, Any]],
    portal_index: Dict[int, Dict[str, Any]],
) -> List[MemberForSms]:
    """Combine Gatekeeper expiry records with portal phone numbers."""
    results: List[MemberForSms] = []

    for e in expiring:
        member_id = e.get("memberid")
        if member_id is None:
            continue
        try:
            member_id_int = int(member_id)
        except (TypeError, ValueError):
            continue

        portal_info = portal_index.get(member_id_int)
        if not portal_info:
            logging.warning(
                "No portal contact record for expiring member id=%s; skipping",
                member_id_int,
            )
            continue

        # Honour the member's SMS opt-out preference when the flag is present.
        receivesms = portal_info.get("receivesms")
        if receivesms is not None:
            flag = str(receivesms).strip().lower()
            if flag not in {"1", "true", "yes", "y"}:
                logging.info(
                    "Member id=%s has opted out of SMS; skipping", member_id_int
                )
                continue

        raw_phone = portal_info.get("raw_phone") or ""
        normalized = normalize_phone(raw_phone)
        if not normalized:
            continue

        results.append(
            MemberForSms(
                name=str(e.get("name") or "Member"),
                raw_phone=raw_phone,
                normalized_phone=normalized,
                enddate=str(e.get("enddate") or ""),
                member_id=member_id_int,
            )
        )

    logging.info("Resolved phone numbers for %d expiring member(s)", len(results))
    return results


# ---------------------------------------------------------------------------
# Onfon SMS
# ---------------------------------------------------------------------------

def build_onfon_payload(
    expiring_members: List[MemberForSms], target_date: str
) -> Dict[str, Any]:
    return {
        "SenderId": ONFON_SENDER_ID,
        "IsUnicode": False,
        "IsFlash": False,
        "MessageParameters": [
            {
                "Number": m.normalized_phone,
                "Text": SMS_TEMPLATE.format(name=m.name, date=target_date),
            }
            for m in expiring_members
        ],
        "ApiKey": ONFON_API_KEY,
        "ClientId": ONFON_CLIENT_ID,
    }


def send_bulk_sms(
    session: Session, payload: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """POST the bulk SMS payload to Onfon and return the parsed response."""
    try:
        resp = session.post(
            ONFON_URL,
            headers={"Content-Type": "application/json"},
            json=payload,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except RequestException:
        logging.exception("Failed to send bulk SMS via Onfon")
        return None

    try:
        data = resp.json()
    except ValueError:
        logging.error("Onfon response was not valid JSON: %s", resp.text)
        return None

    if resp.status_code != 200:
        logging.error(
            "Onfon request failed: status=%s body=%s",
            resp.status_code,
            resp.text,
        )
        return data

    logging.info("Onfon response: %s", data)
    return data


def log_onfon_results(response: Dict[str, Any]) -> None:
    """Log a per-message summary from the Onfon response."""
    try:
        messages = (
            response.get("Data")
            or response.get("MessageData")
            or response.get("messages")
            or []
        )
        if not isinstance(messages, list):
            return
        for item in messages:
            number = item.get("MobileNumber") or item.get("Number") or item.get("Recipient")
            message_id = item.get("MessageId") or item.get("MessageID")
            error_code = item.get("MessageErrorCode")
            error_desc = item.get("MessageErrorDescription")
            if error_code and str(error_code) != "0":
                logging.error(
                    "SMS failed: number=%s error_code=%s error_desc=%s",
                    number,
                    error_code,
                    error_desc,
                )
            else:
                logging.info(
                    "SMS dispatched: number=%s message_id=%s",
                    number,
                    message_id,
                )
    except Exception:
        logging.exception("Error while logging per-message Onfon results")


# ---------------------------------------------------------------------------
# Target date
# ---------------------------------------------------------------------------

def get_target_date_str() -> str:
    """Tomorrow's date as YYYY-MM-DD. Override via SMS_REMINDER_TARGET_DATE env var."""
    override = os.getenv("SMS_REMINDER_TARGET_DATE")
    if override:
        logging.info("Using overridden target date: %s", override)
        return override
    return (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def main() -> int:
    configure_logging()
    logging.info("=== GymMaster → Onfon SMS expiry reminder started ===")

    session = get_requests_session()
    target_date = get_target_date_str()
    logging.info("Target expiry date: %s", target_date)

    # 1. Fetch all members from Gatekeeper (has membership/expiry data).
    members = get_members(session)
    if not members:
        logging.warning("No members returned from Gatekeeper API; exiting")
        return 0

    # 2. Find members whose membership expires tomorrow.
    expiring = find_members_expiring_on(members, target_date)
    if not expiring:
        logging.info("No memberships expiring on %s; nothing to send", target_date)
        return 0

    # 3. Fetch portal members to resolve phone numbers.
    portal_members = get_portal_members(session)
    if not portal_members:
        logging.warning("No members returned from portal API; cannot resolve phones")
        return 0

    portal_index = build_portal_member_index(portal_members)
    if not portal_index:
        logging.warning("Portal member index is empty; no usable phone numbers")
        return 0

    # 4. Merge expiry data with phone numbers.
    expiring_with_phones = attach_phones_to_expiring(expiring, portal_index)
    if not expiring_with_phones:
        logging.info("No expiring members on %s have a usable phone number", target_date)
        return 0

    # 5. Build and send bulk SMS.
    payload = build_onfon_payload(expiring_with_phones, target_date)
    logging.info(
        "Sending SMS to %d member(s): %s",
        len(expiring_with_phones),
        [m.name for m in expiring_with_phones],
    )

    response = send_bulk_sms(session, payload)
    if response is None:
        logging.error("SMS send failed; see above for details")
        return 1

    log_onfon_results(response)
    logging.info("=== GymMaster → Onfon SMS expiry reminder finished ===")
    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception:
        try:
            logging.exception("Unhandled exception in sms_reminder")
        except Exception:
            print("Unhandled exception in sms_reminder", file=sys.stderr)
        sys.exit(1)
    else:
        sys.exit(exit_code)