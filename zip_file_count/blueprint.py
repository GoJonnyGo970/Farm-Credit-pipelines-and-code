import json
import logging
import zipfile
from pathlib import Path
import os
import azure.functions as func

bp = func.Blueprint()

logger = logging.getLogger(__name__)

@bp.route(route= "zip_file_count")


def zip_file_count(req: func.HttpRequest) -> func.HttpResponse:
    response_headers = {
        "Content-Type": "application/json"
    }

    try:
        logger.info("Function execution started.")

        # --------------------------------------------------
        # BODY PARSING
        # --------------------------------------------------
        try:
            body = req.get_json()
        except ValueError as exc:
            raise ValueError(
                "Request body must contain valid JSON."
            ) from exc

        if not isinstance(body, dict):
            raise ValueError(
                f"Unsupported body type: {type(body).__name__}"
            )

        # --------------------------------------------------
        # INPUT VALIDATION
        # --------------------------------------------------
        relative_path = body.get("filePath")
        file_name = body.get("fileName")

        if not isinstance(relative_path, str) or not relative_path.strip():
            raise ValueError("filePath is required.")

        if not isinstance(file_name, str) or not file_name.strip():
            raise ValueError("fileName is required.")

        relative_path = relative_path.strip()
        file_name = file_name.strip()

        logger.info(
            "Received filePath='%s', fileName='%s'",
            relative_path,
            file_name
        )

        # --------------------------------------------------
        # DETECT FUNCTION MOUNT ROOT
        # --------------------------------------------------
        mounted_root = os.environ.get("MOUNT_ROOT", "").strip()

        if not mounted_root:
            mounted_root = "/mounts"

        if not os.path.exists(mounted_root):
            logging.warning(
                "Mounted root '%s' was not found.",
                mounted_root
            )

            if os.name == "nt":
                mounted_root = "Z:\\"
                logging.info(
                    "Windows worker detected. Trying fallback: %s",
                    mounted_root
                )

        if not os.path.exists(mounted_root):
            raise FileNotFoundError(
                f"Mounted storage root not found. Checked: {mounted_root}"
            )

        logger.info("Mounted root resolved: %s", mounted_root)

        # --------------------------------------------------
        # BUILD FULL PATH TO FILE
        # --------------------------------------------------
        # Convert either slash type to the current OS separator.
        relative_path_normalized = (
            relative_path
            .replace("\\", os.sep)
            .replace("/", os.sep)
        )

        # Prevent a leading slash from overriding mounted_root.
        relative_path_normalized = relative_path_normalized.lstrip("/\\")

        full_directory = os.path.join(
            mounted_root,
            relative_path_normalized
        )

        full_file = os.path.join(
            full_directory,
            file_name
        )

        full_file = os.path.normpath(full_file)

        logging.info("Final resolved file path: %s", full_file)

        # --------------------------------------------------
        # VERIFY FILE EXISTS
        # --------------------------------------------------
        if not os.path.isfile(full_file):
            raise FileNotFoundError(
                f"File not found at: {full_file}"
            )

        # --------------------------------------------------
        # OPEN ZIP AND COUNT FILES
        # --------------------------------------------------
       
        try:
            with zipfile.ZipFile(full_file, mode="r") as zip_file:
                file_count = sum(
                    1
                    for entry in zip_file.infolist()
                    if not entry.is_dir()
                )
        except zipfile.BadZipFile as exc:
            raise ValueError(
                f"File is not a valid ZIP archive: {full_file}"
            ) from exc

        logger.info("FileCount=%s", file_count)

        # --------------------------------------------------
        # SUCCESS RESPONSE
        # --------------------------------------------------
        return func.HttpResponse(
            body=json.dumps({
                "fileCount": file_count
            }),
            status_code=200,
            headers=response_headers
        )

    except Exception as exc:
        logger.exception("Function execution failed.")

        return func.HttpResponse(
            body=json.dumps({
                "error": str(exc)
            }),
            status_code=500,
            headers=response_headers
        )