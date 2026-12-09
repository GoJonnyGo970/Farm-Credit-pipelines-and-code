from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import azure.functions as func
from lxml import etree as et

from Get_XMlVAlidationAffectedAccounts.blueprint import (
    get_xml_validation_affected_accounts,
)


bp = func.Blueprint()
FUNCTION_NAME = "lock_request_validation_get_accounts"

DEFAULT_SCHEMA_PATH = (
    Path(__file__).resolve().parent
    / "TransferPricingSchema.xsd"
)

MAX_VALIDATION_ERRORS = int(
    os.getenv("MAX_VALIDATION_ERRORS", "50")
)


class RequestValidationError(ValueError):
    pass


class XmlSchemaValidationError(Exception):
    def __init__(
        self,
        message: str,
        errors: list[dict[str, Any]] | None = None,
    ):
        super().__init__(message)
        self.errors = errors or []


def json_response(
    body: dict[str, Any],
    status_code: int,
) -> func.HttpResponse:
    return func.HttpResponse(
        body=json.dumps(body, indent=2, ensure_ascii=False, default=str),
        status_code=status_code,
        mimetype="application/json",
    )


def read_request_body(req: func.HttpRequest) -> dict[str, Any]:
    try:
        body = req.get_json()
    except ValueError as exc:
        raise RequestValidationError(
            "Request body must contain valid JSON."
        ) from exc

    if isinstance(body, str):
        try:
            body = json.loads(body)
        except json.JSONDecodeError as exc:
            raise RequestValidationError(
                "Request body contained a string that was not valid JSON."
            ) from exc

    if not isinstance(body, dict):
        raise RequestValidationError(
            "Request body must be a JSON object."
        )

    return body


def require_string(
    body: dict[str, Any],
    field_name: str,
) -> str:
    value = body.get(field_name)

    if value is None or not isinstance(value, str) or not value.strip():
        raise RequestValidationError(
            f"'{field_name}' is required and must be a string."
        )

    return value.strip()


def build_file_path(
    directory_path: str,
    file_name: str,
) -> Path:
    if Path(file_name.replace("\\", "/")).name != file_name:
        raise RequestValidationError(
            "'filename' must contain only the file name, not a directory path."
        )

    if file_name in {".", ".."}:
        raise RequestValidationError("'filename' is invalid.")

    normalized_path = directory_path.replace("\\", "/")

    if normalized_path != "/":
        normalized_path = normalized_path.rstrip("/")

    full_file = Path(normalized_path) / file_name

    logging.info("Received directory path: %s", normalized_path)
    logging.info("Received filename: %s", file_name)
    logging.info("Resolved XML file path: %s", full_file)

    return full_file


def load_schema(schema_path: Path) -> et.XMLSchema:
    if not schema_path.is_file():
        raise FileNotFoundError(f"Schema not found: {schema_path}")

    try:
        schema_document = et.parse(str(schema_path))
        return et.XMLSchema(schema_document)
    except (et.XMLSyntaxError, et.XMLSchemaParseError) as exc:
        raise ValueError(f"Unable to load XML schema: {exc}") from exc


def parse_xml(xml_file_path: Path) -> et._ElementTree:
    if not xml_file_path.is_file():
        raise FileNotFoundError(f"XML file not found: {xml_file_path}")

    parser = et.XMLParser(
        resolve_entities=False,
        load_dtd=False,
        no_network=True,
        recover=False,
    )

    try:
        return et.parse(str(xml_file_path), parser=parser)
    except et.XMLSyntaxError as exc:
        errors = [
            {
                "line": error.line,
                "column": error.column,
                "message": error.message,
            }
            for error in exc.error_log
        ]

        raise XmlSchemaValidationError(
            "XML parsing failed.",
            errors[:MAX_VALIDATION_ERRORS],
        ) from exc


def validate_xml(
    xml_document: et._ElementTree,
    schema: et.XMLSchema,
) -> None:
    if schema.validate(xml_document):
        return

    errors = [
        {
            "line": error.line,
            "column": error.column,
            "message": error.message,
        }
        for error in schema.error_log
    ]

    raise XmlSchemaValidationError(
        "XML validation failed.",
        errors[:MAX_VALIDATION_ERRORS],
    )


@bp.function_name(name=FUNCTION_NAME)
@bp.route(
    route=FUNCTION_NAME,
    methods=["POST"],
    auth_level=func.AuthLevel.FUNCTION,
)
def lock_request_validation_get_accounts(
    req: func.HttpRequest,
) -> func.HttpResponse:
    """
    Expected body:

    {
        "filename": "940_ST_QRMFTPData_20260901.xml",
        "path": "/etl/Outbound/CoBank/Staging"
    }
    """
    try:
        body = read_request_body(req)
        logging.info(
            "%s request body: %s",
            FUNCTION_NAME,
            json.dumps(body, indent=2, default=str),
        )

        file_name = require_string(body, "filename")
        directory_path = require_string(body, "path")
        xml_file_path = build_file_path(directory_path, file_name)

        schema_path = Path(
            os.getenv(
                "TRANSFER_PRICING_SCHEMA_PATH",
                str(DEFAULT_SCHEMA_PATH),
            )
        )

        logging.info("Using schema: %s", schema_path)

        schema = load_schema(schema_path)
        xml_document = parse_xml(xml_file_path)

        try:
            validate_xml(xml_document, schema)
        except XmlSchemaValidationError as exc:
            for error in exc.errors:
                logging.error(
                    "Line %s, Column %s: %s",
                    error.get("line"),
                    error.get("column"),
                    error.get("message"),
                )

            result = get_xml_validation_affected_accounts(
                file_name=file_name,
                file_path=directory_path,
                validation_errors=exc.errors,
            )

            return json_response(
                {
                    "affectedAccountNumbers": result.get(
                        "affectedAccountNumbers",
                        [],
                    ),
                    "affectedAccounts": result.get(
                        "affectedAccounts",
                        [],
                    ),
                    "validationErrors": exc.errors,
                },
                200,
            )

        logging.info("Validation successful: %s", xml_file_path)

        return json_response(
            {
                "affectedAccountNumbers": [],
                "affectedAccounts": [],
                "validationErrors": [],
            },
            200,
        )

    except FileNotFoundError as exc:
        logging.exception("%s file not found.", FUNCTION_NAME)
        return json_response(
            {
                "status": "Failed",
                "message": str(exc),
                "exceptionType": type(exc).__name__,
            },
            404,
        )

    except RequestValidationError as exc:
        logging.exception("%s received invalid input.", FUNCTION_NAME)
        return json_response(
            {
                "status": "Failed",
                "message": str(exc),
                "exceptionType": type(exc).__name__,
            },
            400,
        )

    except XmlSchemaValidationError as exc:
        logging.exception("%s could not parse the XML.", FUNCTION_NAME)
        return json_response(
            {
                "status": "Failed",
                "message": str(exc),
                "validationErrors": exc.errors,
                "exceptionType": type(exc).__name__,
            },
            400,
        )

    except Exception as exc:
        logging.exception("%s failed unexpectedly.", FUNCTION_NAME)
        return json_response(
            {
                "status": "Failed",
                "message": str(exc),
                "exceptionType": type(exc).__name__,
            },
            500,
        )
