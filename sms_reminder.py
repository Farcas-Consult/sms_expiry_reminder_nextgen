import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

import requests
from requests import RequestException, Session

from config import (
    DRY_RUN,
    GATEKEEPER_API_KEY,
    GATEKEEPER_BASE_URL,
    GATEKEEPER_SITE_NAME,
    LOG_FILE,
    ONFON_ACCESS_KEY,
    ONFON_API_KEY,
    ONFON_CLIENT_ID,
    ONFON_SENDER_ID,
    ONFON_URL,
    REQUEST_TIMEOUT_SECONDS,
    SMS_TEMPLATE,
)


@dataclass
class MemberForSms:
    name: str
    raw_phone: str
    normalized_phone: str
    enddate: str
    member_id: Any


def configure_logging() -> None:
    """Configure application-wide logging."""
    log_path = LOG_FILE
    log_dir = os.path.dirname(log_path)
    if log_dir and not os.path.exists(log_dir):
        os.makedirs(log_dir, exist_ok=True)

    # Clear any existing handlers so we do not duplicate logs on repeated runs.
    root_logger = logging.getLogger()
    if root_logger.handlers:
        root_logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = logging.FileHandler(log_path)
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)


def get_requests_session() -> Session:
    session = requests.Session()
    # Configure BasicAuth for Gatekeeper if credentials are present.
    if GATEKEEPER_SITE_NAME and GATEKEEPER_API_KEY:
        session.auth = (GATEKEEPER_SITE_NAME, GATEKEEPER_API_KEY)
    return session


def get_members(session: Session) -> List[Dict[str, Any]]:
    """Fetch all members from GymMaster Gatekeeper API."""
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
        logging.error(
            "Gatekeeper /members response was not valid JSON: %s", resp.text
        )
        return []

    if isinstance(data, dict):
        members = data.get("members")
        if isinstance(members, list):
            return members

    logging.error("Unexpected Gatekeeper /members payload structure: %s", data)
    return []


def _receives_sms_flag(value: Any) -> bool:
    if value is None:
        return False
    s = str(value).strip().lower()
    return s in {"1", "true", "yes", "y"}


def filter_members_for_sms(members: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Filter members that have a usable phone number.

    We intentionally do NOT check an explicit receivesms flag here, as the
    Gatekeeper /members schema does not expose it. All members with an
    expiring membership and a phone will be considered eligible.
    """
    eligible: List[Dict[str, Any]] = []
    for m in members:
        phone = m.get("phonecell") or m.get("phone")
        if not phone:
            logging.debug(
                "Skipping member id=%s: no phone field present",
                m.get("id") or m.get("memberid"),
            )
            continue
        eligible.append(m)
    logging.info("Filtered %d members with phone numbers", len(eligible))
    return eligible


def gatekeeper_date_to_str(enddate_obj: Any) -> Optional[str]:
    """Convert a Gatekeeper date object or string into YYYY-MM-DD."""
    if enddate_obj is None:
        return None

    # Newer Gatekeeper responses often use a dict with year/month/day.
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

    # Already a string; assume it's comparable to target_date (YYYY-MM-DD).
    if isinstance(enddate_obj, str):
        value = enddate_obj.strip()
        if not value:
            return None
        # Treat \"Open Ended\" or similar as open-ended.
        if value.lower() == "open ended":
            return None
        return value

    return None


def get_target_date_str() -> str:
    """Return the date string (YYYY-MM-DD) we consider 'tomorrow'.

    Can be overridden via the SMS_REMINDER_TARGET_DATE environment variable
    for testing purposes.
    """
    override = os.getenv("SMS_REMINDER_TARGET_DATE")
    if override:
        return override
    return (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")


def normalize_phone(raw_phone: str) -> Optional[str]:
    """Normalize a phone number to Onfon-compatible format (e.g. 2547...)."""
    if not raw_phone:
        return None

    # Keep digits only
    digits = re.sub(r"\D", "", raw_phone)

    # Kenyan MSISDN starting with 0, e.g. 0703...
    if len(digits) == 10 and digits.startswith("0"):
        return "254" + digits[1:]

    # Already in international format without +
    if len(digits) == 12 and digits.startswith("254"):
        return digits

    logging.warning("Unable to normalize phone number '%s' (digits='%s')", raw_phone, digits)
    return None


def find_members_expiring_on(
    members: List[Dict[str, Any]], target_date: str
) -> List[MemberForSms]:
    """Return members whose memberships expire on target_date using Gatekeeper data."""
    results: List[MemberForSms] = []
    seen_ids = set()

    for member in members:
        member_id = member.get("id") or member.get("memberid")
        memberships = member.get("membership") or []
        if not isinstance(memberships, list):
            continue

        for ms in memberships:
            enddate = gatekeeper_date_to_str(ms.get("enddate"))
            if not enddate:
                continue

            if enddate == target_date:
                if member_id in seen_ids:
                    # Already flagged this member; just log additional info.
                    logging.info(
                        "Member id=%s has multiple memberships expiring on %s",
                        member_id,
                        target_date,
                    )
                    continue

                raw_phone = member.get("phonecell") or member.get("phone")
                normalized = normalize_phone(raw_phone or "")
                if not normalized:
                    logging.warning(
                        "Skipping member id=%s due to un-normalisable phone '%s'",
                        member_id,
                        raw_phone,
                    )
                    continue

                name_parts = []
                first = member.get("firstname") or member.get("first_name")
                last = member.get("lastname") or member.get("last_name")
                if first:
                    name_parts.append(str(first))
                if last:
                    name_parts.append(str(last))
                name = " ".join(name_parts) if name_parts else str(
                    member.get("name") or "Member"
                )

                results.append(
                    MemberForSms(
                        name=name,
                        raw_phone=raw_phone or "",
                        normalized_phone=normalized,
                        enddate=enddate,
                        member_id=member_id,
                    )
                )
                seen_ids.add(member_id)

    logging.info(
        "Found %d members with memberships expiring on %s", len(results), target_date
    )
    return results


def build_onfon_payload(
    expiring_members: List[MemberForSms], target_date: str
) -> Dict[str, Any]:
    """Build the Onfon bulk SMS payload."""
    message_parameters = []
    for m in expiring_members:
        text = SMS_TEMPLATE.format(name=m.name, date=target_date)
        message_parameters.append(
            {
                "Number": m.normalized_phone,
                "Text": text,
            }
        )

    payload: Dict[str, Any] = {
        "SenderId": ONFON_SENDER_ID,
        "IsUnicode": False,
        "IsFlash": False,
        "MessageParameters": message_parameters,
        "ApiKey": ONFON_API_KEY,
        "ClientId": ONFON_CLIENT_ID,
    }
    return payload


def send_bulk_sms(session: Session, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Send bulk SMS via Onfon or log the payload when in DRY_RUN mode."""
    if DRY_RUN:
        logging.info(
            "DRY_RUN enabled; would send Onfon payload: %s",
            json.dumps(payload, ensure_ascii=False),
        )
        return {
            "DryRun": True,
            "Count": len(payload.get("MessageParameters", [])),
        }

    headers = {
        "Content-Type": "application/json",
        "AccessKey": ONFON_ACCESS_KEY,
    }

    try:
        resp = session.post(
            ONFON_URL,
            headers=headers,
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
            "Onfon request failed: status=%s body=%s parsed=%s",
            resp.status_code,
            resp.text,
            data,
        )
        return data

    logging.info("Onfon response: %s", data)
    return data


def main() -> int:
    configure_logging()
    logging.info("Starting GymMaster → Onfon SMS expiry reminder script")

    session = get_requests_session()
    target_date = get_target_date_str()
    logging.info("Target expiry date: %s", target_date)

    members = get_members(session)
    if not members:
        logging.warning("No members returned from GymMaster")
        return 0

    eligible_members = filter_members_for_sms(members)
    if not eligible_members:
        logging.info("No members eligible for SMS based on receivesms/phone filters")
        return 0

    expiring_members = find_members_expiring_on(eligible_members, target_date)
    if not expiring_members:
        logging.info("No memberships expiring on %s", target_date)
        return 0

    payload = build_onfon_payload(expiring_members, target_date)
    response = send_bulk_sms(session, payload)

    if response is None:
        logging.error("Failed to send SMS via Onfon; see previous logs for details")
        return 1

    # Best-effort per-member logging based on response structure.
    # Exact response format may differ; this is intentionally generic.
    try:
        messages_info = response.get("MessageData") or response.get("messages") or []
        if isinstance(messages_info, list):
            for info in messages_info:
                number = info.get("Number") or info.get("Recipient")
                message_id = info.get("MessageId") or info.get("MessageID")
                status = info.get("Status") or info.get("StatusCode")
                logging.info(
                    "Onfon message sent: number=%s message_id=%s status=%s",
                    number,
                    message_id,
                    status,
                )
    except Exception:
        logging.exception("Error while attempting to log per-message Onfon results")

    logging.info("Finished GymMaster → Onfon SMS expiry reminder run")
    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception:
        # Ensure we always log unexpected exceptions.
        try:
            logging.exception("Unhandled exception in sms_reminder main")
        except Exception:
            # Logging configuration itself may have failed; fall back to stderr.
            print("Unhandled exception in sms_reminder main", file=sys.stderr)
        sys.exit(1)
    else:
        sys.exit(exit_code)

