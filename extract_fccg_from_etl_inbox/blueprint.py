import logging
import os
from datetime import datetime

import azure.functions as func
from attrs import define
from azure.identity.aio import DefaultAzureCredential
from azure.mgmt.datafactory.aio import DataFactoryManagementClient
from azure.storage.blob.aio import BlobServiceClient
from msgraph.generated.models.file_attachment import FileAttachment
from msgraph.generated.models.message import Message
from msgraph.generated.users.item.messages.messages_request_builder import (
    MessagesRequestBuilder,
)
from msgraph.graph_service_client import GraphServiceClient

BLOB_CONTAINER = "etl-dataflow"
BLOB_ACCOUNT_URL = "https://saetlwus2.blob.core.windows.net"
EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
EXPECTED_SUBJECT_LINE = "HPFC Billing Statement"
MANAGED_IDENTITY_CLIENT_ID = os.getenv("AZURE_CLIENT_ID", "396a5f80-229c-4957-84c6-f15d685fe752")
PATH = "FCCG"
SHARED_MAILBOX_EMAIL = "etl@aglending.com"
ADF_SUBSCRIPTION_ID = "d82a9fb9-0328-4263-8fcb-5fc4422453a5"
ADF_RESOURCE_GROUP = "rg-datafactory-prod"
ADF_NAME = "Aglending-Prod-DF"
ADF_PIPELINE = "FCCG_to_Snowflake"

bp = func.Blueprint()
logger = logging.getLogger(__name__)


@define
class AttachmentInfo:
    id: str | None
    attachment: FileAttachment
    received: datetime | None


async def check_inbox(graph_client: GraphServiceClient) -> Message | None:
    search_params = MessagesRequestBuilder.MessagesRequestBuilderGetQueryParameters(
        filter=("isRead eq false and hasAttachments eq true"),
        select=["id", "subject", "isRead", "receivedDateTime", "hasAttachments", "from"],
        top=5,
    )
    graph_req_config = MessagesRequestBuilder.MessagesRequestBuilderGetRequestConfiguration(
        query_parameters=search_params
    )

    messages = await graph_client.users.by_user_id(SHARED_MAILBOX_EMAIL).messages.get(
        request_configuration=graph_req_config
    )
    if not messages:
        logger.info(
            "No unread emails with attachments with subject 'HPFC Billing Statement' in etl@aglending.com mailbox"
        )
        return None

    matching_message = next(
        (
            msg
            for msg in messages.value or []
            if msg.subject and msg.subject.casefold() == EXPECTED_SUBJECT_LINE.casefold()
        ),
        None,
    )

    if not matching_message:
        logger.warning(f"No unread emails in etl@aglending.com mailbox matching subject {EXPECTED_SUBJECT_LINE}")
        return None

    return matching_message


async def get_attachment(msg: Message, graph_client: GraphServiceClient) -> list[AttachmentInfo]:
    matching_attachments = []

    assert msg.id
    attachments = await graph_client.users.by_user_id(SHARED_MAILBOX_EMAIL).messages.by_message_id(msg.id).attachments.get()

    if not attachments:
        return []

    for attachment in attachments.value or []:
        if not isinstance(attachment, FileAttachment):
            continue

        if attachment.content_type != EXCEL_MIMETYPE:
            continue

        logger.info(f"Found mataching attachment {attachment.name}")

        matching_attachments.append(AttachmentInfo(msg.id, attachment, msg.received_date_time))

    if not matching_attachments:
        return []

    return matching_attachments


def get_default_creds() -> DefaultAzureCredential:
    return DefaultAzureCredential(managed_identity_client_id=MANAGED_IDENTITY_CLIENT_ID)


async def save_attachments(attachments: list[AttachmentInfo]) -> list[str]:
    credentials = get_default_creds()
    names: list[str] = []
    for i in attachments:
        attachment = i.attachment

        async with BlobServiceClient(BLOB_ACCOUNT_URL, credential=credentials) as bsc:
            assert attachment.name
            logger.info(f"Saving attachment {attachment.name}")
            container_client = bsc.get_container_client(BLOB_CONTAINER)
            blob_client = container_client.get_blob_client(attachment.name)
            await blob_client.upload_blob(attachment.content_bytes, overwrite=True)  # type: ignore
            logger.info(f"Successfully saved attachment {attachment.name}")
            names.append(attachment.name)

    await credentials.close()
    return names


async def start_adf_pipeline(names: list[str]) -> list[str]:
    credentials = get_default_creds()
    run_ids = []
    for name in names:
        async with DataFactoryManagementClient(credentials, ADF_SUBSCRIPTION_ID) as adf_client:
            pipeline_params = {"Attachment_Name": name, "path": PATH, "container": BLOB_CONTAINER}

            run_response = await adf_client.pipelines.create_run(
                resource_group_name=ADF_RESOURCE_GROUP,
                factory_name=ADF_NAME,
                pipeline_name=ADF_PIPELINE,
                parameters=pipeline_params,
            )

            logger.debug("Pipeline run started successfully")
            logger.info(f"Pipeline run ID: {run_response.run_id}")
            run_ids.append(run_response.run_id)

    await credentials.close()
    return run_ids


async def mark_message_as_read(msg: Message, graph_client: GraphServiceClient) -> None:
    id = msg.id or "id"

    await graph_client.users.by_user_id(SHARED_MAILBOX_EMAIL).messages.by_message_id(id).patch(Message(is_read=True))

    updated = await graph_client.users.by_user_id(SHARED_MAILBOX_EMAIL).messages.by_message_id(id).get()

    logger.debug(f"After update is_read={updated.is_read}")  # type: ignore


def get_graph_client() -> GraphServiceClient:
    return GraphServiceClient(credentials=get_default_creds(), scopes=["https://graph.microsoft.com/.default"])


# Run every 5 minutes
@bp.timer_trigger(schedule="0 */5 * * * *", arg_name="cron", run_on_startup=False)
async def extract_fccg_from_etl_inbox(cron: func.TimerRequest) -> None:
    try:
        logger.info("Request received for extract_fccg_from_etl_inbox function")
        if cron.past_due:
            logger.info("extract_fccg_from_etl_inbox time overdue")

        graph_client = get_graph_client()
        msg = await check_inbox(graph_client)
        if not msg:
            return None
        attachments = await get_attachment(msg, graph_client)
        attachment_names = await save_attachments(attachments)
        adf_run_ids = await start_adf_pipeline(attachment_names)
        await mark_message_as_read(msg, graph_client)
        logger.info(f"FCCG attachment extracted successfully, resulting in ADF run IDs: {adf_run_ids}")
    except Exception as ex:
        logger.exception(f"Error in extract_fccg_from_etl_inbox function: {ex}")
        logger.exception(f"Exception stack trace: {ex}", exc_info=True, stack_info=True)
        raise ex
