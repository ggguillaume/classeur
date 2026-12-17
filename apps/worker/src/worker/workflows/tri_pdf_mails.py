import base64
import os
from datetime import timedelta

import mistralai.workflows as workflows
from mistralai.client import Mistral
from mistralai.workflows import Depends
from mistralai.workflows.plugins.mistralai.connectors import (
    ConnectorClient,
    connector,
    uses_connectors,
)
from pydantic import BaseModel

from worker.workflows import rules

gmail_connector = connector("gmail", run_as="deployment")

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1"
OCR_MODEL = "mistral-ocr-latest"
EXTRACT_MODEL = "mistral-small-latest"

EXTRACTION_PROMPT = """Tu es un extracteur de données pour un centre équestre.
À partir du texte d'un document PDF, extrais le nom du client (propriétaire) et le nom du cheval concernés.
Réponds UNIQUEMENT avec un objet JSON valide, sans texte autour :
{"client": "<nom du client ou null>", "cheval": "<nom du cheval ou null>", "confiance": <nombre entre 0 et 1>, "motif": "<justification courte>"}
Mets "confiance" basse (0.0 à 0.4) si le texte est illisible, ne mentionne aucun cheval, ou est ambigu.
Texte du document :
"""


class TriPdfMailsInput(BaseModel):
    query: str = "in:inbox has:attachment filename:pdf"
    max_messages: int = 20
    confidence_threshold: float = 0.8


@workflows.activity(start_to_close_timeout=timedelta(minutes=1))
async def list_pdf_message_ids(
    query: str,
    max_results: int,
    gmail: ConnectorClient = Depends(gmail_connector),
) -> list[str]:
    async with gmail.http_client() as http:
        response = await http.get(
            f"{GMAIL_API_BASE}/users/me/messages",
            params={"q": query, "maxResults": str(max_results)},
        )
        response.raise_for_status()
        data = response.json()
    return [m["id"] for m in data.get("messages", [])]


@workflows.activity(start_to_close_timeout=timedelta(minutes=1))
async def get_message(
    message_id: str,
    gmail: ConnectorClient = Depends(gmail_connector),
) -> dict:
    async with gmail.http_client() as http:
        response = await http.get(
            f"{GMAIL_API_BASE}/users/me/messages/{message_id}",
            params={"format": "full"},
        )
        response.raise_for_status()
        return response.json()


@workflows.activity(start_to_close_timeout=timedelta(minutes=2))
async def get_attachment(
    message_id: str,
    attachment_id: str,
    gmail: ConnectorClient = Depends(gmail_connector),
) -> str:
    async with gmail.http_client() as http:
        response = await http.get(
            f"{GMAIL_API_BASE}/users/me/messages/{message_id}/attachments/{attachment_id}"
        )
        response.raise_for_status()
        data = response.json()
    return base64.urlsafe_b64encode(
        base64.urlsafe_b64decode(data["data"])
    ).decode("ascii")


@workflows.activity(start_to_close_timeout=timedelta(minutes=5))
async def ocr_pdf(pdf_b64: str) -> str:
    async with Mistral(api_key=os.environ["MISTRAL_API_KEY"]) as client:
        response = await client.ocr.process_async(
            model=OCR_MODEL,
            document={
                "type": "document_url",
                "document_url": f"data:application/pdf;base64,{pdf_b64}",
            },
        )
    return "\n\n".join(page.markdown for page in response.pages)


@workflows.activity(start_to_close_timeout=timedelta(minutes=3))
async def extract_client_cheval(markdown: str) -> dict:
    async with Mistral(api_key=os.environ["MISTRAL_API_KEY"]) as client:
        response = await client.chat.complete_async(
            model=EXTRACT_MODEL,
            messages=[
                {"role": "user", "content": EXTRACTION_PROMPT + markdown[:100000]}
            ],
            response_format={"type": "json_object"},
        )
    content = response.choices[0].message.content or "{}"
    extraction = rules.parse_extraction(content)
    return {
        "client": extraction.client,
        "cheval": extraction.cheval,
        "confiance": extraction.confiance,
        "motif": extraction.motif,
    }


@workflows.activity(start_to_close_timeout=timedelta(minutes=2))
async def write_pdf_file(relative_path: str, pdf_b64: str) -> str:
    root = os.environ["NETWORK_SHARE_ROOT"].rstrip("/\\")
    destination = os.path.join(root, *relative_path.split("/"))
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    if os.path.exists(destination):
        base, dot, ext = destination.rpartition(".")
        destination = f"{base}-doublon.{ext}"
    with open(destination, "wb") as handle:
        handle.write(base64.b64decode(pdf_b64))
    return destination


@workflows.activity(start_to_close_timeout=timedelta(minutes=1))
async def archive_message(
    message_id: str,
    gmail: ConnectorClient = Depends(gmail_connector),
) -> None:
    async with gmail.http_client() as http:
        response = await http.post(
            f"{GMAIL_API_BASE}/users/me/messages/{message_id}/modify",
            json={"removeLabelIds": ["INBOX"]},
        )
        response.raise_for_status()


@workflows.workflow.define(name="tri-pdf-mails")
@uses_connectors(gmail_connector)
class TriPdfMailsWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: TriPdfMailsInput) -> dict:
        message_ids = await list_pdf_message_ids(
            input.query, input.max_messages
        )
        summary: dict = {
            "processed_messages": 0,
            "classified": [],
            "quarantined": [],
            "errors": [],
        }
        for message_id in message_ids:
            message = await get_message(message_id)
            attachments = rules.extract_pdf_attachments(message)
            if not attachments:
                continue
            message_failed = False
            for attachment in attachments:
                try:
                    pdf_b64 = await get_attachment(
                        message_id, attachment["attachment_id"]
                    )
                    markdown = await ocr_pdf(pdf_b64)
                    extraction = await extract_client_cheval(markdown)
                    needs_review = not rules.is_confident(
                        rules.Extraction(
                            client=extraction["client"],
                            cheval=extraction["cheval"],
                            confiance=extraction["confiance"],
                            motif=extraction["motif"],
                        ),
                        input.confidence_threshold,
                    )
                    relative_path = rules.build_destination(
                        extraction["client"],
                        extraction["cheval"],
                        attachment["filename"],
                        needs_review,
                    )
                    destination = await write_pdf_file(relative_path, pdf_b64)
                    entry = {
                        "message_id": message_id,
                        "file": attachment["filename"],
                        "destination": destination,
                        "confiance": extraction["confiance"],
                        "motif": extraction["motif"],
                    }
                    if needs_review:
                        summary["quarantined"].append(entry)
                    else:
                        summary["classified"].append(entry)
                except Exception as error:
                    message_failed = True
                    summary["errors"].append(
                        {
                            "message_id": message_id,
                            "file": attachment["filename"],
                            "error": str(error),
                        }
                    )
            if not message_failed:
                await archive_message(message_id)
                summary["processed_messages"] += 1
        return summary
