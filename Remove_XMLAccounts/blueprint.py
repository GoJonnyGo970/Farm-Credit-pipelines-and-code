from __future__ import annotations

import json
import logging
import os
import shutil
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

import azure.functions as func
from lxml import etree


bp = func.Blueprint()


def _json_response(body: dict[str, Any], status_code: int) -> func.HttpResponse:
    """Create a consistent JSON HTTP response."""

    return func.HttpResponse(
        body=json.dumps(body, indent=2),
        status_code=status_code,
        mimetype="application/json",
    )


def _load_request_body(req: func.HttpRequest) -> dict[str, Any]:
    """
    Read and validate the JSON request body.

    Azure Functions normally exposes JSON through req.get_json().
    The fallback handles a body that must be decoded manually.
    """

    try:
        body = req.get_json()
    except ValueError:
        raw_body = req.get_body()

        if not raw_body:
            raise ValueError("Request body was empty.")

        try:
            body = json.loads(raw_body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"Request body was not valid JSON: {exc}"
            ) from exc

    if not isinstance(body, dict):
        raise ValueError(
            "Request body must be a JSON object containing "
            "filePath, fileName, and accountNumbers."
        )

    return body


def _normalize_account_numbers(raw_account_numbers: Any) -> list[str]:
    """
    Normalize accountNumbers from any of the supported formats:

    1. Actual JSON array:
       ["2408565", "2409128"]

    2. JSON array represented as a string:
       '["2408565", "2409128"]'

    3. Comma-delimited string:
       "2408565,2409128"

    4. Single account number:
       "2408565"
    """

    if raw_account_numbers is None:
        raise ValueError("accountNumbers is required.")

    values: list[Any]

    if isinstance(raw_account_numbers, str):
        raw_text = raw_account_numbers.strip()

        if not raw_text:
            raise ValueError(
                "accountNumbers was provided as a string, but it was empty."
            )

        if raw_text.startswith("[") and raw_text.endswith("]"):
            try:
                parsed_value = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    "accountNumbers looked like a JSON array string, "
                    f"but it could not be parsed: {exc}"
                ) from exc

            if not isinstance(parsed_value, list):
                raise ValueError(
                    "accountNumbers JSON string must contain an array."
                )

            values = parsed_value

        elif "," in raw_text:
            values = raw_text.split(",")

        else:
            values = [raw_text]

    elif isinstance(raw_account_numbers, (list, tuple, set)):
        values = list(raw_account_numbers)

    else:
        # Match the practical behavior of the PowerShell implementation by
        # treating a scalar value as one account number.
        values = [raw_account_numbers]

    normalized_accounts: list[str] = []
    seen_accounts: set[str] = set()

    for value in values:
        if value is None:
            continue

        account_number = str(value).strip()

        if not account_number:
            continue

        if account_number not in seen_accounts:
            seen_accounts.add(account_number)
            normalized_accounts.append(account_number)

    if not normalized_accounts:
        raise ValueError(
            "accountNumbers was provided, but no valid account numbers "
            "were found after cleanup."
        )

    return normalized_accounts


def _resolve_mounted_root() -> Path:
    """
    Resolve the mounted storage root.

    Linux default:
        /mounts

    Windows fallback:
        Z:\\
    """

    configured_root = os.environ.get("MOUNT_ROOT", "").strip()
    mounted_root = Path(configured_root if configured_root else "/mounts")

    if not mounted_root.exists():
        logging.warning(
            "Mounted root '%s' was not found.",
            mounted_root,
        )

        if os.name == "nt":
            mounted_root = Path("Z:\\")
            logging.info(
                "Windows worker detected. Trying fallback: %s",
                mounted_root,
            )

    if not mounted_root.exists():
        raise FileNotFoundError(
            f"Mounted storage root not found. Checked: {mounted_root}"
        )

    if not mounted_root.is_dir():
        raise NotADirectoryError(
            f"Mounted storage root is not a directory: {mounted_root}"
        )

    return mounted_root.resolve()


def _resolve_xml_file(
    mounted_root: Path,
    relative_path: str,
    file_name: str,
) -> Path:
    """
    Build the final file path and prevent the request from resolving outside
    the configured mounted root.
    """

    normalized_relative_path = (
        relative_path
        .replace("\\", os.sep)
        .replace("/", os.sep)
        .lstrip("\\/")
    )

    full_directory = mounted_root / normalized_relative_path
    full_file = (full_directory / file_name).resolve()

    try:
        full_file.relative_to(mounted_root)
    except ValueError as exc:
        raise ValueError(
            "The supplied filePath or fileName resolves outside the "
            "configured mounted storage root."
        ) from exc

    return full_file


def _detect_xml_encoding(xml_file: Path) -> str:
    """
    Detect the XML declaration's encoding through lxml.

    UTF-8 is used if the document does not specify an encoding.
    """

    with xml_file.open("rb") as source_file:
        document_info = etree.parse(source_file).docinfo

    return document_info.encoding or "UTF-8"


@bp.function_name(name="Remove_XMLAccounts")
@bp.route(
    route="Remove_XMLAccounts",
    methods=["POST"],
    auth_level=func.AuthLevel.FUNCTION,
)
def remove_xml_accounts(req: func.HttpRequest) -> func.HttpResponse:
    """
    Remove matching account elements from one of two supported XML formats.

    Supported request body:

    {
        "filePath": "relative/path",
        "fileName": "example.xml",
        "accountNumbers": ["2408565", "2409128"]
    }
    """

    try:
        # ------------------------------------------------------------
        # Read request body from ADF / HTTP trigger
        # ------------------------------------------------------------
        body = _load_request_body(req)

        logging.info(
            "Request Body:\n%s",
            json.dumps(body, indent=2, default=str),
        )

        # ------------------------------------------------------------
        # Input validation
        # ------------------------------------------------------------
        relative_path_value = body.get("filePath")
        file_name_value = body.get("fileName")

        relative_path = (
            str(relative_path_value).strip()
            if relative_path_value is not None
            else ""
        )

        file_name = (
            str(file_name_value).strip()
            if file_name_value is not None
            else ""
        )

        if "accountNumbers" not in body or body["accountNumbers"] is None:
            raise ValueError("accountNumbers is required.")

        if not relative_path:
            raise ValueError("filePath is required.")

        if not file_name:
            raise ValueError("fileName is required.")

        logging.info("Received filePath: %s", relative_path)
        logging.info("Received fileName: %s", file_name)

        # ------------------------------------------------------------
        # Detect function mount root
        # ------------------------------------------------------------
        mounted_root = _resolve_mounted_root()

        logging.info("Mounted root resolved: %s", mounted_root)

        # ------------------------------------------------------------
        # Build full path to file
        # ------------------------------------------------------------
        full_file = _resolve_xml_file(
            mounted_root=mounted_root,
            relative_path=relative_path,
            file_name=file_name,
        )

        logging.info("Final resolved file path: %s", full_file)

        # ------------------------------------------------------------
        # Verify file exists
        # ------------------------------------------------------------
        if not full_file.exists():
            raise FileNotFoundError(f"File not found at: {full_file}")

        if not full_file.is_file():
            raise ValueError(f"Resolved path is not a file: {full_file}")

        # ------------------------------------------------------------
        # Normalize account numbers
        # ------------------------------------------------------------
        raw_account_numbers = body["accountNumbers"]

        logging.info(
            "Raw accountNumbers:\n%s",
            json.dumps(raw_account_numbers, indent=2, default=str),
        )

        account_numbers = _normalize_account_numbers(
            raw_account_numbers
        )
        account_number_set = set(account_numbers)

        logging.info(
            "Normalized accountNumbers:\n%s",
            json.dumps(account_numbers, indent=2),
        )

        # ------------------------------------------------------------
        # Backup original file before modifying
        # ------------------------------------------------------------
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = Path(f"{full_file}.bak_{timestamp}")

        shutil.copy2(full_file, backup_path)

        logging.info("Backup created: %s", backup_path)

        # ------------------------------------------------------------
        # Load XML
        # ------------------------------------------------------------
        xml_encoding = _detect_xml_encoding(full_file)

        parser = etree.XMLParser(
            remove_blank_text=False,
            resolve_entities=False,
            no_network=True,
            huge_tree=True,
        )

        try:
            xml_tree = etree.parse(str(full_file), parser)
        except etree.XMLSyntaxError as exc:
            raise ValueError(
                f"Invalid XML in file '{file_name}': {exc}"
            ) from exc

        # ------------------------------------------------------------
        # Detect XML format and find account nodes
        # ------------------------------------------------------------
        namespace_map = {
            "dt": "CoBankDailyTransactionFile",
        }

        xml_format: str | None = None
        account_nodes: list[etree._Element] = []

        # Format 1:
        # <dt:Account>
        #     <dt:ACCOUNT_NUMBER>2800006105</dt:ACCOUNT_NUMBER>
        # </dt:Account>
        co_bank_account_nodes = xml_tree.xpath(
            "//dt:Account",
            namespaces=namespace_map,
        )

        if co_bank_account_nodes:
            xml_format = "CoBankDailyTransactionFile"
            account_nodes = list(co_bank_account_nodes)

            logging.info("Detected XML format: %s", xml_format)
            logging.info(
                "Found dt:Account nodes: %s",
                len(account_nodes),
            )

        else:
            # Format 2:
            # <Account AcctNbr="2408565" ...>
            #     ...
            # </Account>
            loan_extract_account_nodes = xml_tree.xpath(
                "//Account[@AcctNbr]"
            )

            if loan_extract_account_nodes:
                xml_format = "LoanYEExtract"
                account_nodes = list(loan_extract_account_nodes)

                logging.info("Detected XML format: %s", xml_format)
                logging.info(
                    "Found Account nodes with AcctNbr attribute: %s",
                    len(account_nodes),
                )

        if not account_nodes:
            raise ValueError(
                "No removable Account nodes were found in XML file: "
                f"{file_name}. Checked for both //dt:Account and "
                "//Account[@AcctNbr]."
            )

        # ------------------------------------------------------------
        # Remove matching account nodes
        # ------------------------------------------------------------
        removed_accounts: list[str] = []
        removed_account_set: set[str] = set()
        examined_account_count = 0

        for account_node in account_nodes:
            examined_account_count += 1
            account_number: str | None = None

            if xml_format == "CoBankDailyTransactionFile":
                account_number_nodes = account_node.xpath(
                    "./dt:ACCOUNT_NUMBER",
                    namespaces=namespace_map,
                )

                if not account_number_nodes:
                    logging.warning(
                        "Skipping CoBank Account node because "
                        "dt:ACCOUNT_NUMBER was not found."
                    )
                    continue

                account_number = (
                    account_number_nodes[0].text or ""
                ).strip()

            elif xml_format == "LoanYEExtract":
                account_number = (
                    account_node.get("AcctNbr") or ""
                ).strip()

                if not account_number:
                    logging.warning(
                        "Skipping LoanYEExtract Account node because "
                        "AcctNbr attribute was blank."
                    )
                    continue

            else:
                raise ValueError(
                    "Unsupported XML format detected during account removal."
                )

            if not account_number:
                continue

            if account_number in account_number_set:
                parent_node = account_node.getparent()

                if parent_node is not None:
                    parent_node.remove(account_node)

                    if account_number not in removed_account_set:
                        removed_account_set.add(account_number)
                        removed_accounts.append(account_number)

                    logging.info(
                        "Removed account: %s",
                        account_number,
                    )
                else:
                    logging.warning(
                        "Could not remove account %s because its parent "
                        "node was null.",
                        account_number,
                    )

        # ------------------------------------------------------------
        # Save updated XML
        # ------------------------------------------------------------
        #
        # The file is written to a temporary file first and then replaced.
        # This reduces the chance of leaving a partially written XML file.
        #
        temporary_file = full_file.with_name(
            f".{full_file.name}.{timestamp}.tmp"
        )

        try:
            xml_tree.write(
                str(temporary_file),
                encoding=xml_encoding,
                xml_declaration=True,
                pretty_print=False,
            )

            os.replace(temporary_file, full_file)

        finally:
            if temporary_file.exists():    temporary_file.unlink()

        logging.info("Updated XML saved: %s", full_file)

        # ------------------------------------------------------------
        # Build response
        # ------------------------------------------------------------
        missing_accounts = [
            account_number
            for account_number in account_numbers
            if account_number not in removed_account_set
        ]

        response_body = {
            "status": "Success",
            "fileName": file_name,
            "filePath": str(full_file),
            "backupPath": str(backup_path),
            "xmlFormat": xml_format,
            "requestedAccountCount": len(account_numbers),
            "examinedAccountCount": examined_account_count,
            "removedAccountCount": len(removed_accounts),
            "removedAccounts": removed_accounts,
            "missingAccounts": missing_accounts,
        }

        logging.info(
            "Remove_XMLAccounts completed:\n%s",
            json.dumps(response_body, indent=2),
        )

        return _json_response(
            body=response_body,
            status_code=200,
        )

    except Exception as exc:
        logging.exception("Remove_XMLAccounts failed.")

        exception_traceback = traceback.extract_tb(
            exc.__traceback__
        )

        if exception_traceback:
            final_frame = exception_traceback[-1]
            script_line = final_frame.lineno
            statement = final_frame.line
        else:
            script_line = None
            statement = None

        error_body = {
            "status": "Failed",
            "message": str(exc),
            "scriptLine": script_line,
            "statement": statement,
        }

        return _json_response(
            body=error_body,
            status_code=400,
        )