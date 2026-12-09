from __future__ import annotations

import html
import json
import logging
import re
import traceback
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

import azure.functions as func


bp = func.Blueprint()
FUNCTION_NAME = "Get_XMlVAlidationAffectedAccounts"


def json_response(
    status_code: int,
    body: dict[str, Any],
) -> func.HttpResponse:
    return func.HttpResponse(
        body=json.dumps(body, indent=2, ensure_ascii=False, default=str),
        status_code=status_code,
        mimetype="application/json",
    )


def get_request_body(req: func.HttpRequest) -> dict[str, Any]:
    try:
        body = req.get_json()
    except ValueError as exc:
        raise ValueError("Request body must contain valid JSON.") from exc

    if isinstance(body, str):
        try:
            body = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "Request body contained a string that was not valid JSON."
            ) from exc

    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")

    return body


def require_string(
    body: dict[str, Any],
    primary_name: str,
    fallback_name: str,
) -> str:
    value = body.get(primary_name)

    if value is None or not str(value).strip():
        value = body.get(fallback_name)

    if value is None or not isinstance(value, str) or not value.strip():
        raise ValueError(f"'{primary_name}' is required and must be a string.")

    return value.strip()


def build_file_path(
    directory_path: str,
    file_name: str,
) -> Path:
    if Path(file_name.replace("\\", "/")).name != file_name:
        raise ValueError(
            "'fileName' must contain only the file name, not a directory path."
        )

    if file_name in {".", ".."}:
        raise ValueError("'fileName' is invalid.")

    normalized_path = directory_path.replace("\\", "/")

    if normalized_path != "/":
        normalized_path = normalized_path.rstrip("/")

    full_file = Path(normalized_path) / file_name

    logging.info("Received directory path: %s", normalized_path)
    logging.info("Received filename: %s", file_name)
    logging.info("Resolved XML file path: %s", full_file)

    if not full_file.is_file():
        raise FileNotFoundError(f"File not found: {full_file}")

    return full_file


def parse_json_if_needed(value: Any) -> Any:
    if not isinstance(value, str):
        return value

    if not value.strip():
        return None

    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def get_validation_error_items(validation_errors: Any) -> list[Any]:
    validation_errors = parse_json_if_needed(validation_errors)

    if validation_errors is None:
        return []

    if isinstance(validation_errors, list):
        return validation_errors

    if isinstance(validation_errors, dict):
        if "errors" in validation_errors:
            errors = parse_json_if_needed(validation_errors["errors"])
            return errors if isinstance(errors, list) else [errors]

        if "body" in validation_errors:
            return get_validation_error_items(validation_errors["body"])

    return [validation_errors]


def get_validation_rules(
    validation_errors: Any,
) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []

    for error_item in get_validation_error_items(validation_errors):
        if isinstance(error_item, dict):
            message_value = error_item.get("message")
        else:
            message_value = error_item

        if message_value is None:
            continue

        message = str(message_value).strip()

        if not message:
            continue

        invalid_match = re.search(
            r"invalid child element '([^']+)'",
            message,
            flags=re.IGNORECASE,
        )
        expected_match = re.search(
            r"(?:possible elements expected|expected):\s*'([^']+)'",
            message,
            flags=re.IGNORECASE,
        )

        #invalid_child = invalid_match.group(1) if invalid_match else None
        #expected_element = expected_match.group(1) if expected_match else None
       
        invalid_match = re.search(
            r"Element '\{[^}]+\}([^']+)'",
            message,
            flags=re.IGNORECASE,
        )

        if invalid_match:
             invalid_child = invalid_match.group(1)

        expected_match = re.search(
            r"Expected is\s*\(\s*\{[^}]+\}([^)]+)\s*\)",
            message,
            flags=re.IGNORECASE,
        )

        if expected_match:
            expected_element = expected_match.group(1).strip()


        if invalid_child or expected_element:
            rules.append(
                {
                    "invalidChild": invalid_child,
                    "expectedElement": expected_element,
                    "originalMessage": message,
                }
            )
        logging.info(
            "Parsed invalidChild=[%s], expectedElement=[%s]",
             invalid_child,
             expected_element,
         )

    logging.info("Parsed validation rule count: %s", len(rules))
    return rules


def clean_xml_content(xml_content: str) -> str:
    clean_xml = xml_content.lstrip("\ufeff").strip()

    if clean_xml.startswith("&lt;"):
        clean_xml = html.unescape(clean_xml)

    return clean_xml


def local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""

    if "}" in tag:
        return tag.rsplit("}", 1)[1]

    if ":" in tag:
        return tag.rsplit(":", 1)[1]

    return tag


def find_elements(
    root: ET.Element,
    element_name: str,
) -> list[ET.Element]:
    return [
        element
        for element in root.iter()
        if local_name(element.tag) == element_name
    ]


def find_direct_child(
    parent: ET.Element,
    element_name: str | None,
) -> ET.Element | None:
    if not element_name:
        return None

    for child in list(parent):
        if local_name(child.tag) == element_name:
            return child

    return None


def child_text(
    parent: ET.Element,
    element_name: str,
) -> str | None:
    child = find_direct_child(parent, element_name)

    if child is None:
        return None

    value = "".join(child.itertext()).strip()
    return value or None


def get_xml_validation_affected_accounts(
    file_name: str,
    file_path: str,
    validation_errors: Any,
) -> dict[str, Any]:
    """Reusable business logic called directly by the other blueprint."""
    error_items = get_validation_error_items(validation_errors)

    if not error_items:
        return {
            "success": True,
            "fileName": file_name,
            "filePath": file_path,
            "affectedCount": 0,
            "affectedAccountNumbers": [],
            "affectedAccounts": [],
            "message": "No validation error items were provided.",
        }

    full_file = build_file_path(file_path, file_name)
    xml_content = full_file.read_text(encoding="utf-8-sig")
    clean_xml = clean_xml_content(xml_content)

    if not clean_xml:
        raise ValueError("XML content was empty after reading the file.")

    xml_root = ET.fromstring(clean_xml)
    rules = get_validation_rules(error_items)

    if not rules:
        return {
            "success": True,
            "fileName": file_name,
            "filePath": file_path,
            "resolvedPath": str(full_file),
            "affectedCount": 0,
            "affectedAccountNumbers": [],
            "affectedAccounts": [],
            "parsedValidationRules": [],
            "validationErrorItems": error_items,
            "message": (
                "Validation errors were provided, but no actionable rule "
                "could be parsed."
            ),
        }

    affected_accounts: list[dict[str, Any]] = []
    seen_account_numbers: set[str] = set()

    for account_node in find_elements(xml_root, "Account"):
        account_number = child_text(account_node, "ACCOUNT_NUMBER")

        if not account_number:
            continue

        for rule in rules:
            invalid_child = rule.get("invalidChild")
            expected_element = rule.get("expectedElement")
            has_invalid_child = (
                find_direct_child(account_node, invalid_child) is not None
            )
            has_expected_element = (
                find_direct_child(account_node, expected_element) is not None
            )

            is_affected = False

            if invalid_child and expected_element:
                is_affected = has_invalid_child and not has_expected_element
            elif expected_element:
                is_affected = not has_expected_element
            elif invalid_child:
                is_affected = has_invalid_child

            if not is_affected:
                continue

            if account_number not in seen_account_numbers:
                seen_account_numbers.add(account_number)
                affected_accounts.append(
                    {
                        "accountNumber": account_number,
                        "invalidChild": invalid_child,
                        "expectedElement": expected_element,
                        "message": rule.get("originalMessage"),
                    }
                )

            break

    affected_account_numbers = sorted(seen_account_numbers)

    return {
        "success": True,
        "fileName": file_name,
        "filePath": file_path,
        "resolvedPath": str(full_file),
        "affectedCount": len(affected_account_numbers),
        "affectedAccountNumbers": affected_account_numbers,
        "affectedAccounts": affected_accounts,
        "parsedValidationRuleCount": len(rules),
        "parsedValidationRules": rules,
    }


@bp.function_name(name=FUNCTION_NAME)
@bp.route(
    route=FUNCTION_NAME,
    methods=["POST"],
    auth_level=func.AuthLevel.FUNCTION,
)
def Get_XMlVAlidationAffectedAccounts(
    req: func.HttpRequest,
) -> func.HttpResponse:
    try:
        body = get_request_body(req)
        file_name = require_string(body, "fileName", "filename")
        file_path = require_string(body, "filePath", "path")

        result = get_xml_validation_affected_accounts(
            file_name=file_name,
            file_path=file_path,
            validation_errors=body.get("validationErrors"),
        )

        return json_response(200, result)

    except FileNotFoundError as exc:
        logging.exception("%s file not found.", FUNCTION_NAME)
        return json_response(
            404,
            {
                "success": False,
                "error": str(exc),
                "exceptionType": type(exc).__name__,
            },
        )

    except ValueError as exc:
        logging.exception("%s received invalid input.", FUNCTION_NAME)
        return json_response(
            400,
            {
                "success": False,
                "error": str(exc),
                "exceptionType": type(exc).__name__,
            },
        )

    except Exception as exc:
        logging.exception("Unhandled error in %s.", FUNCTION_NAME)
        return json_response(
            500,
            {
                "success": False,
                "error": str(exc),
                "exceptionType": type(exc).__name__,
                "stack": traceback.format_exc(),
            },
        )
