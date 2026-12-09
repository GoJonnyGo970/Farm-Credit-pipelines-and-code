import json
import logging
import os
from pathlib import Path
from typing import Any

import azure.functions as func


bp = func.Blueprint()
@bp.route(
    route="write_process_job",
    methods=["POST"],
    auth_level=func.AuthLevel.FUNCTION,
)
def write_process_job(req: func.HttpRequest) -> func.HttpResponse:
    """
    Write PROCESS.JOB to a mounted file share.

    Expected JSON body:
    {
        "filePath": "etl/Outbound/OSG",
        "content": "full JobFileString text"
    }
    """

    try:
        #
        # READ BODY
        #
        try:
            body = req.get_json()
        except ValueError as exc:
            raise ValueError(
                "Request body must contain valid JSON."
            ) from exc

        if not isinstance(body, dict):
            raise ValueError(
                "Request body must be a JSON object."
            )

        relative_path = body.get("filePath")
        content = body.get("content")

        if not relative_path:
            raise ValueError("filePath is required.")

        if not content:
            raise ValueError("content is required.")

        if not isinstance(relative_path, str):
            raise ValueError("filePath must be a string.")

        if not isinstance(content, str):
            raise ValueError("content must be a string.")

        #
        # LOCATE MOUNT ROOT
        #
       # mount_root_text = os.environ.get("MOUNT_ROOT", "/mounts")
        mount_root = Path("/etl")

        if not mount_root.exists() and os.name == "nt":
            mount_root = Path("Z:\\")

        if not mount_root.exists():
            raise FileNotFoundError(
                f"Mounted share root not found. Checked: {mount_root}"
            )

        #
        # NORMALIZE RELATIVE PATH
        #
        # Convert either slash style to the separator used by the
        # operating system hosting the Function App.
        relative_normalized = relative_path.replace("\\", os.sep)
        relative_normalized = relative_normalized.replace("/", os.sep)

        #
        # BUILD FINAL FILE PATH
        #
        target_directory = mount_root / relative_normalized
        target_file = target_directory / "PROCESS.JOB"

        logging.info("Writing PROCESS.JOB to: %s", target_file)

        #
        # ENSURE FOLDER EXISTS
        #
        target_directory.mkdir(
            parents=True,
            exist_ok=True,
        )

        #
        # WRITE ASCII CONTENT
        #
        # errors="replace" approximates PowerShell/.NET ASCII behavior
        # when the input contains characters outside the ASCII range.
        target_file.write_text(
            content,
            encoding="ascii",
            errors="replace",
        )

        #
        # SUCCESS RESPONSE
        #
        return json_response(
            {
                "success": True,
                "path": str(target_file),
            },
            status_code=200,
        )

    except Exception as exc:
        logging.exception("Unable to write PROCESS.JOB.")

        return json_response(
            {
                "error": str(exc),
            },
            status_code=500,
        )
def json_response(body: dict[str, Any], status_code: int) -> func.HttpResponse:
    """
    Build a JSON HTTP response.
    """
    return func.HttpResponse(
        body=json.dumps(body),
        status_code=status_code,
        mimetype="application/json",
        charset="utf-8",
    )