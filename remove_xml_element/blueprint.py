from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import azure.functions as func
from lxml import etree


bp = func.Blueprint()


ELEMENT_NAME_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.-]*$"
)


def _json_response(
    body: dict[str, Any],
    status_code: int,
) -> func.HttpResponse:
    """
    Return a JSON HTTP response.
    """
    return func.HttpResponse(
        body=json.dumps(
            body,
            indent=2,
            default=str,
        ),
        status_code=status_code,
        mimetype="application/json",
    )


def _read_request_body(
    req: func.HttpRequest,
) -> dict[str, Any]:
    """
    Read and validate the JSON request body.
    """
    try:
        body = req.get_json()
    except ValueError as exc:
        raise ValueError(
            "Request body must contain valid JSON."
        ) from exc

    # Handle a JSON string containing another JSON object.
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "Request body contained a string that was not valid JSON."
            ) from exc

    if not isinstance(body, dict):
        raise ValueError(
            f"Request body must be a JSON object, not "
            f"{type(body).__name__}."
        )

    return body


def _require_string(
    body: dict[str, Any],
    field_name: str,
) -> str:
    """
    Retrieve a required, non-empty string from the request body.
    """
    value = body.get(field_name)

    if value is None:
        raise ValueError(
            f"'{field_name}' is required."
        )

    if not isinstance(value, str):
        raise ValueError(
            f"'{field_name}' must be a string."
        )

    value = value.strip()

    if not value:
        raise ValueError(
            f"'{field_name}' cannot be empty."
        )

    return value


def _build_file_path(
    directory_path: str,
    file_name: str,
) -> Path:
    """
    Combine the supplied path and filename.

    Example:
        path:
            /etl/Outbound/CoBank/Staging

        filename:
            940_ST_QRMFTPData_20260901.xml

        result:
            /etl/Outbound/CoBank/Staging/
            940_ST_QRMFTPData_20260901.xml
    """

    # The filename must not contain folders.
    if Path(file_name.replace("\\", "/")).name != file_name:
        raise ValueError(
            "'filename' must contain only the file name, "
            "not a directory path."
        )

    if file_name in {".", ".."}:
        raise ValueError(
            "'filename' is invalid."
        )

    # Azure Functions run on Linux in your deployed environment.
    # Convert Windows-style separators if ADF sends them.
    normalized_path = directory_path.replace("\\", "/")

    # Remove a trailing slash, except when the path is root "/".
    if normalized_path != "/":
        normalized_path = normalized_path.rstrip("/")

    if not normalized_path:
        raise ValueError(
            "'path' cannot be empty."
        )

    directory = Path(normalized_path)
    full_file = directory / file_name

    logging.info(
        "Received directory path: %s",
        directory,
    )
    logging.info(
        "Received filename: %s",
        file_name,
    )
    logging.info(
        "Resolved XML file path: %s",
        full_file,
    )

    return full_file


def _load_xml(
    full_file: Path,
) -> etree._ElementTree:
    """
    Load the XML document without allowing network access or
    external entity resolution.
    """
    parser = etree.XMLParser(
        remove_blank_text=False,
        resolve_entities=False,
        no_network=True,
        recover=False,
    )

    try:
        return etree.parse(
            str(full_file),
            parser,
        )
    except etree.XMLSyntaxError as exc:
        raise ValueError(
            f"Invalid XML in '{full_file}': {exc}"
        ) from exc
    except OSError as exc:
        raise OSError(
            f"Unable to read XML file '{full_file}': {exc}"
        ) from exc


def _find_elements(
    xml_tree: etree._ElementTree,
    element_name: str,
) -> list[etree._Element]:
    """
    Find all elements using local-name() so that elements are
    matched even when the XML uses namespaces.
    """
    if not ELEMENT_NAME_PATTERN.fullmatch(element_name):
        raise ValueError(
            f"Invalid element name '{element_name}'. "
            "Provide only a valid XML element name."
        )

    xpath = f"//*[local-name()='{element_name}']"

    logging.info(
        "XPath used: %s",
        xpath,
    )

    elements = xml_tree.xpath(xpath)

    logging.info(
        "Matched %s occurrence(s) of element '%s'.",
        len(elements),
        element_name,
    )

    return elements


def _create_backup(
    full_file: Path,
) -> Path:
    """
    Create a timestamped backup in the same directory as the
    original XML file.
    """
    timestamp = datetime.now().strftime(
        "%Y%m%d_%H%M%S"
    )

    backup_file = full_file.with_name(
        f"{full_file.name}.bak_{timestamp}"
    )

    shutil.copy2(
        full_file,
        backup_file,
    )

    logging.info(
        "Backup created: %s",
        backup_file,
    )

    return backup_file


def _remove_elements(
    elements: list[etree._Element],
    element_name: str,
) -> int:
    """
    Remove the supplied XML elements from their parent elements.
    """
    removed_count = 0

    for element in elements:
        parent = element.getparent()

        if parent is None:
            logging.warning(
                "Element '%s' has no parent and was not removed.",
                element_name,
            )
            continue

        parent.remove(element)
        removed_count += 1

    logging.info(
        "Removed %s occurrence(s) of element '%s'.",
        removed_count,
        element_name,
    )

    return removed_count


def _save_xml(
    xml_tree: etree._ElementTree,
    full_file: Path,
) -> None:
    """
    Write the modified XML back to the original file.
    """
    encoding = xml_tree.docinfo.encoding or "UTF-8"

    try:
        xml_tree.write(
            str(full_file),
            encoding=encoding,
            xml_declaration=True,
            pretty_print=False,
        )
    except OSError as exc:
        raise OSError(
            f"Unable to save XML file '{full_file}': {exc}"
        ) from exc

    logging.info(
        "Updated XML saved: %s",
        full_file,
    )


@bp.function_name(
    name="remove_xml_element"
)
@bp.route(
    route="remove_xml_element",
    methods=["POST"],
    auth_level=func.AuthLevel.FUNCTION,
)
def remove_xml_element(
    req: func.HttpRequest,
) -> func.HttpResponse:
    """
    Remove every occurrence of an XML element from a file.

    Expected body:

    {
        "path": "/etl/Outbound/CoBank/Staging",
        "filename": "940_ST_QRMFTPData_20260901.xml",
        "elementname": "PARTICIPATION_TYPE"
    }
    """

    try:
        body = _read_request_body(req)

        logging.info(
            "remove_xml_element request body: %s",
            json.dumps(
                body,
                indent=2,
                default=str,
            ),
        )

        directory_path = _require_string(
            body,
            "path",
        )
        file_name = _require_string(
            body,
            "filename",
        )
        element_name = _require_string(
            body,
            "elementname",
        )

        if not ELEMENT_NAME_PATTERN.fullmatch(element_name):
            raise ValueError(
                f"Invalid element name '{element_name}'."
            )

        full_file = _build_file_path(
            directory_path=directory_path,
            file_name=file_name,
        )

        if not full_file.exists():
            raise FileNotFoundError(
                f"File not found: {full_file}"
            )

        if not full_file.is_file():
            raise ValueError(
                f"The resolved path is not a file: {full_file}"
            )

        xml_tree = _load_xml(
            full_file
        )

        elements = _find_elements(
            xml_tree=xml_tree,
            element_name=element_name,
        )

        matched_count = len(elements)

        # Do not create a backup or rewrite the XML when the
        # requested element is not present.
        if matched_count == 0:
            return _json_response(
                {
                    "status": "Success",
                    "action": "NoChange",
                    "path": directory_path,
                    "filename": file_name,
                    "elementname": element_name,
                    "fullFile": str(full_file),
                    "matchedCount": 0,
                    "removedCount": 0,
                    "message": (
                        f"Element '{element_name}' was not present. "
                        "The XML file was not changed."
                    ),
                },
                200,
            )

        backup_file = _create_backup(
            full_file
        )

        removed_count = _remove_elements(
            elements=elements,
            element_name=element_name,
        )

        _save_xml(
            xml_tree=xml_tree,
            full_file=full_file,
        )

        return _json_response(
            {
                "status": "Success",
                "action": "Updated",
                "path": directory_path,
                "filename": file_name,
                "elementname": element_name,
                "fullFile": str(full_file),
                "backupFile": str(backup_file),
                "matchedCount": matched_count,
                "removedCount": removed_count,
                "message": (
                    f"Removed {removed_count} occurrence(s) "
                    f"of '{element_name}'."
                ),
            },
            200,
        )

    except FileNotFoundError as exc:
        logging.exception(
            "remove_xml_element file not found."
        )

        return _json_response(
            {
                "status": "Failed",
                "message": str(exc),
                "exceptionType": type(exc).__name__,
            },
            404,
        )

    except ValueError as exc:
        logging.exception(
            "remove_xml_element received invalid input."
        )

        return _json_response(
            {
                "status": "Failed",
                "message": str(exc),
                "exceptionType": type(exc).__name__,
            },
            400,
        )

    except Exception as exc:
        logging.exception(
            "remove_xml_element failed unexpectedly."
        )

        return _json_response(
            {
                "status": "Failed",
                "message": str(exc),
                "exceptionType": type(exc).__name__,
            },
            500,
        )