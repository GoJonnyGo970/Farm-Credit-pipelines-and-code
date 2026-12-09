import json
import logging
from pathlib import Path
import xml.etree.ElementTree as ET

import azure.functions as func

bp = func.Blueprint()


@bp.route(
    route="get_number_statements",
    methods=[func.HttpMethod.POST],
    auth_level=func.AuthLevel.FUNCTION,
)
def get_number_statements(req: func.HttpRequest) -> func.HttpResponse:
    """
    Reads an XML file and returns:

    - MailAddressCount      (expected statement count)
    - AccountCount          (count of Account elements)
    - NbrOfAcctExtracted    (value from XML metadata, if present)

    Expected Request Body:
    {
        "filePath": "etl/Outbound/OSG/OSGtoZIP/OSGtoZIPAnn",
        "fileName": "1572.1022.69696.LN_YEXTR.XML"
    }
    """

    logging.info("get_number_statements started")

    try:
        # -------------------------------------------------------------
        # Parse request body
        # -------------------------------------------------------------
        try:
            body = req.get_json()
        except ValueError:
            raise ValueError("Request body must contain valid JSON.")

        file_path = body.get("filePath")
        file_name = body.get("fileName")

        if not file_path:
            raise ValueError("filePath is required.")

        if not file_name:
            raise ValueError("fileName is required.")

        logging.info(
            "Received filePath='%s', fileName='%s'",
            file_path,
            file_name,
        )

        # -------------------------------------------------------------
        # Resolve file path
        # -------------------------------------------------------------
        full_file = Path("/") / file_path.strip("/") / file_name

        logging.info("Resolved file path: %s", full_file)

        if not full_file.exists():
            raise FileNotFoundError(
                f"File not found: {full_file}"
            )

        # -------------------------------------------------------------
        # Read and parse XML
        # -------------------------------------------------------------
        logging.info("Reading XML file")

        tree = ET.parse(full_file)
        root = tree.getroot()

        account_count = 0
        mail_address_count = 0
        nbr_of_acct_extracted = None

        for elem in root.iter():
            tag_name = elem.tag

            if "}" in tag_name:
                tag_name = tag_name.split("}", 1)[1]

            if tag_name == "Account":
                account_count += 1

            elif tag_name == "MailAddress":
                mail_address_count += 1

            elif tag_name == "NbrOfAcctExtracted":
                try:
                    nbr_of_acct_extracted = int(
                        (elem.text or "").strip()
                    )
                except ValueError:
                    logging.warning(
                        "Invalid NbrOfAcctExtracted value: %s",
                        elem.text,
                    )

        logging.info(
            "AccountCount=%s, MailAddressCount=%s, NbrOfAcctExtracted=%s",
            account_count,
            mail_address_count,
            nbr_of_acct_extracted,
        )

        response = {
            "MailAddressCount": mail_address_count,
            "AccountCount": account_count,
            "NbrOfAcctExtracted": nbr_of_acct_extracted,
            "StatementCount": mail_address_count,
            "DifferenceFromAccountCount":
                mail_address_count - account_count,
            "DifferenceFromExtractedCount":
                (
                    mail_address_count - nbr_of_acct_extracted
                    if nbr_of_acct_extracted is not None
                    else None
                ),
        }

        return func.HttpResponse(
            body=json.dumps(response),
            status_code=200,
            mimetype="application/json",
        )

    except Exception as exc:
        logging.exception(
            "get_number_statements failed"
        )

        return func.HttpResponse(
            body=json.dumps(
                {
                    "error": str(exc)
                }
            ),
            status_code=500,
            mimetype="application/json",
        )