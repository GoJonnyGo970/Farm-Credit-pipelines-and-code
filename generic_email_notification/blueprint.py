import json
import logging
import os
from string.templatelib import Interpolation, Template, convert

import azure.functions as func
from attrs import define, field
from azure.identity.aio import DefaultAzureCredential
from msgraph.generated.models.body_type import BodyType
from msgraph.generated.models.email_address import EmailAddress
from msgraph.generated.models.item_body import ItemBody
from msgraph.generated.models.message import Message
from msgraph.generated.models.recipient import Recipient
from msgraph.generated.users.item.send_mail.send_mail_post_request_body import SendMailPostRequestBody
from msgraph.graph_service_client import GraphServiceClient

MANAGED_IDENTITY_CLIENT_ID = os.getenv("AZURE_CLIENT_ID", "396a5f80-229c-4957-84c6-f15d685fe752")
SHARED_MAILBOX = "etl@aglending.com"


logger = logging.getLogger(__name__)
bp = func.Blueprint()


@define
class NotificationMessage:
    message: str
    filename: list[str]
    subject: str
    to: str
    recipients: list[str] = field()
    body: Template = field()

    @recipients.default  # type: ignore
    def __set_recipients(self) -> list[str]:
        return self.to.split(";")

    @body.default  # type: ignore
    def __set_body(self) -> Template:
        return t"""{self.message}

[{", ".join(self.filename)}]
"""

    def return_body(self) -> str:
        parts = []
        for item in self.body:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Interpolation):
                val = item.value

                # 1. Handle conversions like !r, !s, !a
                if item.conversion:
                    val = convert(val, item.conversion)

                # 2. Handle format specifiers like :.2f or :>10
                if item.format_spec:
                    parts.append(format(val, item.format_spec))
                else:
                    parts.append(str(val))

        return "".join(parts)


def generate_recipients(msg: NotificationMessage) -> list[Recipient]:
    return [Recipient(email_address=EmailAddress(address=addr)) for addr in msg.recipients]


def build_message(msg: NotificationMessage) -> SendMailPostRequestBody:
    return SendMailPostRequestBody(
        message=Message(
            subject=msg.subject,
            body=ItemBody(content_type=BodyType.Html, content=msg.return_body()),
            to_recipients=generate_recipients(msg),
        )
    )


async def send_notification(msg: NotificationMessage, gc: GraphServiceClient) -> None:
    message = build_message(msg)

    await gc.users.by_user_id(SHARED_MAILBOX).send_mail.post(message)


def get_graph_client() -> GraphServiceClient:
    creds = DefaultAzureCredential(managed_identity_client_id=MANAGED_IDENTITY_CLIENT_ID)
    return GraphServiceClient(credentials=creds, scopes=["https://graph.microsoft.com/.default"])


@bp.route("generic_email_notification", methods=[func.HttpMethod.POST])
async def generic_email_notification(req: func.HttpRequest) -> func.HttpResponse:
    logger.info("generic_email_notification invoked")
    body = {k.lower(): v for k, v in req.get_json().items()}
    notif = NotificationMessage(**body)
    gc = get_graph_client()
    await send_notification(notif, gc)

    return func.HttpResponse(body=json.dumps({"message": "success"}), status_code=200)
