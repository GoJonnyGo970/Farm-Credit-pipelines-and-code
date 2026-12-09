from azure.identity import DefaultAzureCredential
import azure.functions as func
from azure.keyvault.secrets import SecretClient
import paramiko
import pandas as pd
from datetime import datetime
import json

bp = func.Blueprint()

# ==========================================
# Key Vault Settings
# ==========================================
KEY_VAULT_URL = "https://aglending-akv-prod.vault.azure.net/"
SECRET_NAME = "AZDataFactory-SynologyUser"

# ==========================================
# SFTP Settings
# ==========================================
HOST = "10.50.61.194"
PORT = 22
USERNAME = "AZDataFactory"


@bp.route(route="nas_list", methods=["GET", "POST"])
def nas_list(req: func.HttpRequest) -> func.HttpResponse:

    # ==========================================
    # Get parameters from request
    # ==========================================

    remote_folder = req.params.get("remote_folder")
    output_csv = req.params.get("output_csv")

    if not remote_folder or not output_csv:
        try:
            req_body = req.get_json()

            remote_folder = remote_folder or req_body.get("remote_folder")
            output_csv = output_csv or req_body.get("output_csv")

        except ValueError:
            pass

    if not remote_folder:
        return func.HttpResponse(
            "Missing required parameter: remote_folder",
            status_code=400
        )

    if not output_csv:
        return func.HttpResponse(
            "Missing required parameter: output_csv",
            status_code=400
        )

    # ==========================================
    # Retrieve password from Key Vault
    # ==========================================

    credential = DefaultAzureCredential()

    secret_client = SecretClient(
        vault_url=KEY_VAULT_URL,
        credential=credential
    )

    password = secret_client.get_secret(SECRET_NAME).value
    print(password)

    # ==========================================
    # Connect to SFTP
    # ==========================================

    transport = paramiko.Transport((HOST, PORT))

    transport.connect(
        username=USERNAME,
        password=password
    )
    import socket

    print(f"Testing connection to {HOST}:{PORT}")

    try:
        sock = socket.create_connection((HOST, PORT), timeout=10)
        print("SUCCESS: Socket opened")
        sock.close()
    except Exception as ex:
        print(f"FAILED: {ex}")

    sftp = paramiko.SFTPClient.from_transport(transport)

    # ==========================================
    # Build inventory
    # ==========================================

    rows = []

    for file in sftp.listdir_attr(remote_folder):

        rows.append({
            "PipelineName": "PrePayment",
            "OriginalFileName": file.filename + ".gpg",
            "ProcessedFileName": file.filename,
            "DateProcessed": datetime.fromtimestamp(file.st_mtime)
        })

    sftp.close()
    transport.close()

    # ==========================================
    # Create CSV
    # ==========================================

    df = pd.DataFrame(rows)

    df.sort_values(
        by="DateProcessed",
        ascending=False,
        inplace=True
    )

    df.to_csv(
        output_csv,
        index=False
    )

    response = {
        "status": "success",
        "remote_folder": remote_folder,
        "output_csv": output_csv,
        "file_count": len(df)
    }

    return func.HttpResponse(
        body=json.dumps(response),
        mimetype="application/json",
        status_code=200
    )