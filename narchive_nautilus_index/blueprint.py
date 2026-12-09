from __future__ import annotations

import csv
import html
import io
import json
import logging
import os
import re
import time
import zipfile
from datetime import date, datetime, time as datetime_time, timedelta
from pathlib import Path
from typing import Any, Optional

import azure.functions as func
from azure.identity import DefaultAzureCredential
import struct
import pyodbc
import socket
from azure.identity import DefaultAzureCredential
import base64

print("avilable ODBC Drivers:")
print(pyodbc.drivers())

bp = func.Blueprint()

INDEX_FILE_NAME = "NARCHIVE_Nautilus_Index.csv"
TARGET_TABLE = "dbo.narchive_nautilus_index_history"


# Azure Function App path. Configure the Azure Files mount at /etl.
ETL_MOUNT_PATH = Path(os.getenv("ETL_MOUNT_PATH", "/etl"))
DEFAULT_ARCHIVE_FOLDER = ETL_MOUNT_PATH / "Archive" / "nCino_Archive" / "NAARCHIVE_Index_Archive"

REQUIRED_COLUMNS = [
    "Relationship_Number", "TaxId", "Loan_Number", "DocMan",
    "DocName", "File_Name", "Date", "SubFolder",
]
OPTIONAL_COLUMNS = ["Relationship_Name"]

INSERT_SQL = f"""
INSERT INTO {TARGET_TABLE}
(
    ProcessDate, Relationship_Number, Relationship_Name, TaxId,
    Loan_Number, DocMan, DocName, File_Name, [Date], SubFolder
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

PROCESS_DATE_EXISTS_SQL = f"""
SELECT TOP (1) 1
FROM {TARGET_TABLE}
WHERE ProcessDate >= ? AND ProcessDate < ?;
"""

DELETE_PROCESS_DATE_SQL = f"""
DELETE FROM {TARGET_TABLE}
WHERE ProcessDate >= ? AND ProcessDate < ?;
"""

ZIP_COMPACT_DATETIME_PATTERN = re.compile(r"(?<!\d)(?P<datetime>\d{14})(?!\d)")
ZIP_DATETIME_PATTERN = re.compile(r"(?<!\d)(?P<date>\d{8})_(?P<time>\d{6})(?!\d)")
ZIP_DATE_PATTERN = re.compile(r"(?<!\d)(?P<date>\d{8})(?!\d)")

def get_sql_connection() -> pyodbc.Connection:
    credential = DefaultAzureCredential(
    managed_identity_client_id="396a5f80-229c-4957-84c6-f15d685fe752"
)
    
    token = credential.get_token(
        "https://database.windows.net/.default"
    ).token
   
    parts = token.split(".")
    payload = parts[1]
 
    payload += "=" * (-len(payload) % 4)
 
    claims = json.loads(
         base64.urlsafe_b64decode(payload)
)
 
    print(claims)

    token_bytes = token.encode("utf-16-le")

    access_token = struct.pack(
        f"<I{len(token_bytes)}s",
        len(token_bytes),
        token_bytes
    )

    SQL_COPT_SS_ACCESS_TOKEN = 1256

    connection_string = (
        "Driver={ODBC Driver 18 for SQL Server};"
        "Server=aglendingsql.35d0dec74b84.database.windows.net,1433;"
        "Database=ADF_Pipeline_Logs;"
        "Encrypt=yes;"
        "TrustServerCertificate=no;"
    )


    try:
        logging.info("Resolving SQL hostname...")
        host = "aglendingsql.35d0dec74b84.database.windows.net"

        ip = socket.gethostbyname(host)
        logging.info("Resolved %s to %s", host, ip)

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(10)

        logging.info("Testing TCP 1433 connectivity...")
        s.connect((host, 1433))

        logging.info("TCP 1433 reachable")
        s.close()

    except Exception as e:
       logging.exception("Network test failed")
       raise
    return pyodbc.connect(
        connection_string,
        attrs_before={
            SQL_COPT_SS_ACCESS_TOKEN: access_token
        },
        autocommit=False,
        timeout=30)
    
def clean_header(header: Any) -> str:
    if header is None:
        return ""
    value = html.unescape(str(header).replace("\ufeff", "").strip())
    value = re.sub(r"<[^>]+>", "", value).strip()
    normalized = re.sub(r"[^a-z0-9]", "", value.lower())
    header_map = {
        "relationshipnumber": "Relationship_Number",
        "relationshipname": "Relationship_Name",
        "taxid": "TaxId",
        "loannumber": "Loan_Number",
        "docman": "DocMan",
        "docname": "DocName",
        "filename": "File_Name",
        "date": "Date",
        "subfolder": "SubFolder",
    }
    return header_map.get(normalized, value)


def clean_text(value: Any, maximum_length: Optional[int] = None) -> Optional[str]:
    if value is None:
        return None
    cleaned = html.unescape(str(value)).strip()
    if not cleaned:
        return None
    if maximum_length is not None and len(cleaned) > maximum_length:
        raise ValueError(f"Value exceeds varchar({maximum_length}): {cleaned!r}")
    return cleaned


def parse_integer(value: Any, column_name: str) -> Optional[int]:
    cleaned = clean_text(value)
    if cleaned is None:
        return None
    cleaned = cleaned.replace(",", "")
    if re.fullmatch(r"[+-]?\d+\.0+", cleaned):
        cleaned = cleaned.split(".", maxsplit=1)[0]
    if not re.fullmatch(r"[+-]?\d+", cleaned):
        raise ValueError(f"{column_name} is not a valid integer: {value!r}")
    number = int(cleaned)
    if not -9_223_372_036_854_775_808 <= number <= 9_223_372_036_854_775_807:
        raise ValueError(f"{column_name} exceeds the SQL Server BIGINT range: {number}")
    return number


def parse_csv_date(value: Any) -> Optional[date]:
    cleaned = clean_text(value)
    if cleaned is None:
        return None
    for date_format in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%Y%m%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(cleaned, date_format).date()
        except ValueError:
            continue
    raise ValueError(f"Date is not in a supported format: {value!r}")


def extract_process_date(zip_path: Path) -> datetime:
    match = ZIP_COMPACT_DATETIME_PATTERN.search(zip_path.name)
    if match:
        return datetime.strptime(match.group("datetime"), "%Y%m%d%H%M%S")
    match = ZIP_DATETIME_PATTERN.search(zip_path.name)
    if match:
        return datetime.strptime(
            f"{match.group('date')}_{match.group('time')}", "%Y%m%d_%H%M%S"
        )
    match = ZIP_DATE_PATTERN.search(zip_path.name)
    if match:
        return datetime.strptime(match.group("date"), "%Y%m%d")
    fallback = datetime.fromtimestamp(zip_path.stat().st_mtime).replace(microsecond=0)
    logging.warning("No supported date was found in %s; using modified time %s.", zip_path.name, fallback)
    return fallback


def get_process_date_range(process_date: datetime) -> tuple[datetime, datetime]:
    date_start = datetime.combine(process_date.date(), datetime_time.min)
    return date_start, date_start + timedelta(days=1)


def find_index_member(archive: zipfile.ZipFile) -> Optional[str]:
    for member_name in archive.namelist():
        name = member_name.replace("\\", "/").rsplit("/", maxsplit=1)[-1]
        if name.lower() == INDEX_FILE_NAME.lower():
            return member_name
    return None


def decode_csv_bytes(csv_bytes: bytes) -> str:
    last_error: Optional[UnicodeDecodeError] = None
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return csv_bytes.decode(encoding)
        except UnicodeDecodeError as exc:
            last_error = exc
    if last_error:
        raise last_error
    raise ValueError("Unable to decode the index CSV.")


def build_row(csv_row: dict[str, Any], process_date: datetime) -> tuple[Any, ...]:
    return (
        process_date,
        parse_integer(csv_row.get("Relationship_Number"), "Relationship_Number"),
        clean_text(csv_row.get("Relationship_Name"), 100),
        clean_text(csv_row.get("TaxId"), 11),
        parse_integer(csv_row.get("Loan_Number"), "Loan_Number"),
        clean_text(csv_row.get("DocMan"), 50),
        clean_text(csv_row.get("DocName"), 100),
        clean_text(csv_row.get("File_Name"), 100),
        parse_csv_date(csv_row.get("Date")),
        clean_text(csv_row.get("SubFolder"), 50),
    )


def read_index_rows(zip_path: Path, process_date: datetime) -> tuple[list[tuple[Any, ...]], list[str]]:
    valid_rows: list[tuple[Any, ...]] = []
    rejected_rows: list[str] = []
    with zipfile.ZipFile(zip_path, mode="r") as archive:
        index_member = find_index_member(archive)
        if index_member is None:
            raise FileNotFoundError(f"{INDEX_FILE_NAME} was not found inside {zip_path.name}")
        logging.info("Found index %s inside %s", index_member, zip_path.name)
        with archive.open(index_member, mode="r") as source:
            csv_text = decode_csv_bytes(source.read())

    reader = csv.DictReader(io.StringIO(csv_text, newline=""), delimiter="|")
    if reader.fieldnames is None:
        raise ValueError(f"The index in {zip_path.name} does not contain a header row.")
    cleaned_headers = [clean_header(header) for header in reader.fieldnames]
    reader.fieldnames = cleaned_headers
    missing = [column for column in REQUIRED_COLUMNS if column not in cleaned_headers]
    if missing:
        raise ValueError(f"Missing required columns in {zip_path.name}: {', '.join(missing)}")
    missing_optional = [column for column in OPTIONAL_COLUMNS if column not in cleaned_headers]
    if missing_optional:
        logging.warning("Missing optional columns in %s: %s", zip_path.name, ", ".join(missing_optional))

    for line_number, csv_row in enumerate(reader, start=2):
        if not csv_row or not any(clean_text(value) is not None for value in csv_row.values()):
            continue
        try:
            valid_rows.append(build_row(csv_row, process_date))
        except Exception as exc:
            message = f"{zip_path.name} | CSV line {line_number} | {type(exc).__name__}: {exc}"
            rejected_rows.append(message)
            logging.error("Rejected row: %s", message)
    return valid_rows, rejected_rows


def process_date_exists(cursor: pyodbc.Cursor, process_date: datetime) -> bool:
    date_start, date_end = get_process_date_range(process_date)
    cursor.execute(PROCESS_DATE_EXISTS_SQL, date_start, date_end)
    return cursor.fetchone() is not None


def delete_process_date(cursor: pyodbc.Cursor, process_date: datetime) -> int:
    date_start, date_end = get_process_date_range(process_date)
    cursor.execute(DELETE_PROCESS_DATE_SQL, date_start, date_end)
    return cursor.rowcount


def insert_rows(cursor: pyodbc.Cursor, rows: list[tuple[Any, ...]]) -> None:
    if rows:
        cursor.fast_executemany = True
        cursor.executemany(INSERT_SQL, rows)


def load_zip_into_sql(
    connection: pyodbc.Connection,
    zip_path: Path,
    replace_existing: bool,
) -> dict[str, Any]:
    process_date = extract_process_date(zip_path)
    cursor = connection.cursor()
    try:
        already_loaded = process_date_exists(cursor, process_date)
        if already_loaded and not replace_existing:
            return {
                "status": "skipped",
                "reason": "processing_date_already_loaded",
                "zip_file": zip_path.name,
                "process_date": process_date.isoformat(),
                "inserted_rows": 0,
                "rejected_rows": 0,
            }

        rows, rejected_rows = read_index_rows(zip_path, process_date)
        if not rows:
            return {
                "status": "skipped",
                "reason": "no_valid_rows",
                "zip_file": zip_path.name,
                "process_date": process_date.isoformat(),
                "inserted_rows": 0,
                "rejected_rows": len(rejected_rows),
                "rejections": rejected_rows[:25],
            }

        deleted_rows = 0
        if already_loaded and replace_existing:
            deleted_rows = delete_process_date(cursor, process_date)

        insert_rows(cursor, rows)
        connection.commit()
        return {
            "status": "loaded",
            "zip_file": zip_path.name,
            "zip_path": str(zip_path),
            "process_date": process_date.isoformat(),
            "deleted_rows": deleted_rows,
            "inserted_rows": len(rows),
            "rejected_rows": len(rejected_rows),
            "rejections": rejected_rows[:25],
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def json_response(payload: dict[str, Any], status_code: int) -> func.HttpResponse:
    return func.HttpResponse(
        body=json.dumps(payload, indent=2, default=str),
        status_code=status_code,
        mimetype="application/json",
    )


def get_request_body(req: func.HttpRequest) -> dict[str, Any]:
    try:
        body = req.get_json()
    except ValueError as exc:
        raise ValueError("Request body must contain valid JSON.") from exc
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")
    return body


def resolve_zip_path(archive_folder: Path, zip_file: str) -> Path:
    # ADF should provide only the filename, never an arbitrary path.
    supplied = Path(zip_file)
    if supplied.name != zip_file or zip_file in {"", ".", ".."}:
        raise ValueError("zip_file must contain only a filename, not a folder path.")
    zip_path = archive_folder / zip_file
    if not zip_path.exists():
        raise FileNotFoundError(f"Requested ZIP file was not found: {zip_path}")
    if not zip_path.is_file():
        raise ValueError(f"Requested ZIP path is not a file: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"Requested file is not a valid ZIP archive: {zip_path}")
    return zip_path


@bp.function_name(name="narchive_nautilus_index")
@bp.route(
    route="narchive_nautilus_index",
    methods=["POST"],
    auth_level=func.AuthLevel.FUNCTION,
)
def narchive_nautilus_index(req: func.HttpRequest) -> func.HttpResponse:
    started = time.perf_counter()
    logging.info("NARCHIVE Nautilus index request started.")

    try:
        body = get_request_body(req)
        zip_file = clean_text(body.get("zip_file"))
        if zip_file is None:
            return json_response(
                {"status": "error", "message": "Required JSON property 'zip_file' was not supplied."},
                400,
            )

        replace_existing_value = body.get("replace_existing", False)
        if not isinstance(replace_existing_value, bool):
            return json_response(
                {"status": "error", "message": "'replace_existing' must be true or false."},
                400,
            )

        archive_folder = Path(os.getenv("NARCHIVE_ARCHIVE_FOLDER", str(DEFAULT_ARCHIVE_FOLDER)))
        if not archive_folder.exists() or not archive_folder.is_dir():
            raise FileNotFoundError(f"Archive folder is unavailable: {archive_folder}")

        zip_path = resolve_zip_path(archive_folder, zip_file)
        connection_string = os.getenv("NARCHIVE_SQL_CONNECTION_STRING")

        logging.info("ZIP file: %s", zip_path)
        logging.info("Target table: %s", TARGET_TABLE)
        logging.info("Connecting to SQL Server using the configured ODBC connection string.")

        connection = get_sql_connection()
        try:
            result = load_zip_into_sql(connection, zip_path, replace_existing_value)
        finally:
            connection.close()

        result["duration_seconds"] = round(time.perf_counter() - started, 3)
        return json_response(result, 200)

    except (ValueError, FileNotFoundError) as exc:
        logging.warning("Request Rejected: %s", exc)
        return json_response(
            {"status": "error", "error_type": type(exc).__name__, "message": str(exc)},
            400,
        )
    except pyodbc.Error as exc:
        logging.exception("SQL Server operation failed.")
        return json_response(
            {"status": "error", "error_type": "DatabaseError", "message": str(exc)},
            500,
        )
    except Exception as exc:
        logging.exception("NARCHIVE Nautilus index failed.")
        return json_response(
            {"status": "error", "error_type": type(exc).__name__, "message": str(exc)},
            500,
        )
