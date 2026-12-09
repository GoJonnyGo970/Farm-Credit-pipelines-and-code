import html
import logging
import os
import re
from typing import Any
from urllib.parse import quote

import azure.functions as func
import requests
from azure.identity import DefaultAzureCredential
from azure.mgmt.datafactory import DataFactoryManagementClient


bp = func.Blueprint()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

MAILBOX_ADDRESS = os.getenv("OSG_MAILBOX_ADDRESS", "etl@aglending.com")

ALLOWED_SENDERS = {
    sender.strip().lower()
    for sender in os.getenv(
        "OSG_ALLOWED_SENDERS",
        "clientrelationsdept@osgconnect.com;jon.dickerson@aglending.com",
    ).split(";")
    if sender.strip()
}

EXPECTED_SUBJECT = os.getenv(
    "OSG_EXPECTED_SUBJECT",
    "PDF Availability Notification",
)

# false preserves the current Logic App behavior, because its second OR
# condition equals("", "") is always true.
STRICT_SUBJECT_FILTER = (
    os.getenv("OSG_STRICT_SUBJECT_FILTER", "false").strip().lower() == "true"
)

SUBSCRIPTION_ID = os.getenv(
    "AZURE_SUBSCRIPTION_ID",
    "d82a9fb9-0328-4263-8fcb-5fc4422453a5",
)
RESOURCE_GROUP_NAME = os.getenv(
    "ADF_RESOURCE_GROUP_NAME",
    "rg-datafactory-prod",
)
DATA_FACTORY_NAME = os.getenv(
    "ADF_FACTORY_NAME",
    "Aglending-Prod-DF",
)
PIPELINE_NAME = os.getenv(
    "ADF_PIPELINE_NAME",
    "OSG to Nautilus",
)

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"

MANAGED_IDENTITY_CLIENT_ID = os.getenv(
    "AZURE_CLIENT_ID",
    "396a5f80-229c-4957-84c6-f15d685fe752",
)

credential = DefaultAzureCredential(
    managed_identity_client_id=MANAGED_IDENTITY_CLIENT_ID
)
adf_client = DataFactoryManagementClient(
    credential=credential,
    subscription_id=SUBSCRIPTION_ID,
)


# ---------------------------------------------------------------------------
# Authentication and Microsoft Graph helpers
# ---------------------------------------------------------------------------

def get_graph_headers() -> dict[str, str]:
    token = credential.get_token(
        "https://graph.microsoft.com/.default"
    ).token

    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def get_unread_inbox_messages() -> list[dict[str, Any]]:
    """
    Returns unread messages from the shared mailbox Inbox.

    Sender and subject filtering are performed in Python to avoid fragile
    Microsoft Graph filter expressions for nested sender properties.
    """
    mailbox = quote(MAILBOX_ADDRESS, safe="")
    url = (
        f"{GRAPH_BASE_URL}/users/{mailbox}"
        "/mailFolders/inbox/messages"
    )

    params = {
        "$filter": "isRead eq false",
        "$select": "id,subject,from,body,receivedDateTime,isRead",
        "$orderby": "receivedDateTime asc",
        "$top": "50",
    }

    messages: list[dict[str, Any]] = []

    while url:
        response = requests.get(
            url,
            headers=get_graph_headers(),
            params=params,
            timeout=30,
        )
        response.raise_for_status()

        payload = response.json()
        messages.extend(payload.get("value", []))

        url = payload.get("@odata.nextLink")

        # nextLink already contains the query parameters.
        params = None

    return messages


def mark_message_as_read(message_id: str) -> None:
    mailbox = quote(MAILBOX_ADDRESS, safe="")
    encoded_message_id = quote(message_id, safe="")

    url = (
        f"{GRAPH_BASE_URL}/users/{mailbox}"
        f"/messages/{encoded_message_id}"
    )

    response = requests.patch(
        url,
        headers=get_graph_headers(),
        json={"isRead": True},
        timeout=30,
    )
    response.raise_for_status()


# ---------------------------------------------------------------------------
# OSG-specific processing
# ---------------------------------------------------------------------------

def get_sender_address(message: dict[str, Any]) -> str:
    return (
        message.get("from", {})
        .get("emailAddress", {})
        .get("address", "")
        .strip()
        .lower()
    )


def should_process_message(message: dict[str, Any]) -> bool:
    sender = get_sender_address(message)
    subject = (message.get("subject") or "").strip()

    if sender not in ALLOWED_SENDERS:
        return False

    if STRICT_SUBJECT_FILTER and subject.casefold() != EXPECTED_SUBJECT.casefold():
        return False

    return True


def html_to_text(value: str) -> str:
    """
    Performs lightweight HTML normalization without taking a dependency
    on BeautifulSoup.
    """
    value = html.unescape(value or "")
    value = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value)
    value = re.sub(r"(?s)<[^>]+>", " ", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def extract_osg_filename(email_body: str) -> str:
    """
    Replaces the Logic App's Call_osg_email_filename Azure Function.

    Expected filename example/pattern:
      ######_1572.MMdd.#####.LN_YEXTR.XML_yyyyMMdd_###SS_1.ZIP

    The regex is intentionally somewhat tolerant of the variable numeric
    segments while still requiring the identifying OSG filename parts.
    """
    body_text = html_to_text(email_body)

    filename_pattern = re.compile(
        r"""
        (?P<filename>
            [A-Za-z0-9_-]+
            _1572\.
            \d{4}\.
            [A-Za-z0-9_-]+\.
            LN_YEXTR\.XML_
            \d{8}_
            [A-Za-z0-9_-]+
            _1\.ZIP
        )
        """,
        re.IGNORECASE | re.VERBOSE,
    )

    match = filename_pattern.search(body_text)

    if not match:
        # Fallback for a ZIP name that differs slightly from the documented
        # structure but still clearly references the OSG XML export.
        fallback_pattern = re.compile(
            r'(?P<filename>[^\s<>"\']*LN_YEXTR\.XML[^\s<>"\']*\.ZIP)',
            re.IGNORECASE,
        )
        match = fallback_pattern.search(body_text)

    if not match:
        raise ValueError(
            "No OSG ZIP filename was found in the email body."
        )

    return match.group("filename")


def create_pipeline_run(input_filename: str) -> str:
    """
    Starts the ADF pipeline with:
        {"inputFileName": "<extracted filename>"}
    """
    run_response = adf_client.pipelines.create_run(
        resource_group_name=RESOURCE_GROUP_NAME,
        factory_name=DATA_FACTORY_NAME,
        pipeline_name=PIPELINE_NAME,
        parameters={
            "inputFileName": input_filename,
        },
    )

    return run_response.run_id


def process_message(message: dict[str, Any]) -> None:
    message_id = message["id"]
    subject = message.get("subject") or ""
    sender = get_sender_address(message)
    body_content = message.get("body", {}).get("content", "")

    logging.info(
        "Processing OSG email. Sender=%s Subject=%s MessageId=%s",
        sender,
        subject,
        message_id,
    )

    # This preserves the original Logic App sequence:
    #   1. Mark as read
    #   2. Extract filename
    #   3. Start the ADF pipeline
    mark_message_as_read(message_id)

    input_filename = extract_osg_filename(body_content)
    logging.info("Extracted OSG filename: %s", input_filename)

    pipeline_run_id = create_pipeline_run(input_filename)

    logging.info(
        "Started ADF pipeline '%s'. RunId=%s InputFileName=%s",
        PIPELINE_NAME,
        pipeline_run_id,
        input_filename,
    )


# ---------------------------------------------------------------------------
# Timer trigger
# ---------------------------------------------------------------------------

@bp.timer_trigger(
    schedule="0 0 0 1 * *",
    arg_name="timer",
    run_on_startup=False,
    use_monitor=True,
)
def monitor_email_for_osg_file(timer: func.TimerRequest) -> None:
    """
    Runs once per minute, matching the Logic App recurrence.
    """
    if timer.past_due:
        logging.warning("The OSG mailbox timer invocation is past due.")

    try:
        messages = get_unread_inbox_messages()
        logging.info("Found %d unread Inbox messages.", len(messages))

        matching_messages = [
            message
            for message in messages
            if should_process_message(message)
        ]

        logging.info(
            "Found %d messages matching the OSG sender/subject rules.",
            len(matching_messages),
        )

        for message in matching_messages:
            try:
                process_message(message)
            except Exception:
                # Continue processing other messages while leaving detailed
                # failure information in Application Insights.
                logging.exception(
                    "Failed to process message %s.",
                    message.get("id", "<unknown>"),
                )

    except Exception:
        logging.exception("OSG mailbox polling failed.")
        raise