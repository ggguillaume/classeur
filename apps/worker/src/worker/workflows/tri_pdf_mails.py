import base64
import imaplib
import os
from datetime import date, timedelta

import mistralai.workflows as workflows
from mistralai.workflows import Depends
from mistralai.workflows.client import get_mistral_client
from mistralai.workflows.plugins.mistralai.connectors import (
    ConnectorClient,
    connector,
    uses_connectors,
)
from pydantic import BaseModel

from worker.workflows import rules

gmail_connector = connector("gmail", run_as="deployment", auto_auth=False)

OCR_MODEL = "mistral-ocr-latest"
EXTRACT_MODEL = "mistral-small-latest"

EXTRACTION_PROMPT = """Tu es un extracteur de données pour une clinique vétérinaire.
À partir du texte d'un document PDF, extrais les informations suivantes.

Rôles à distinguer impérativement :
- "client" = le PROPRIÉTAIRE du cheval (ligne « Client », « Propriétaire », premier bloc d'adresse destinataire, adresse de facturation du propriétaire).
- "veterinaire" = le vétérinaire praticien émetteur (ligne « Vétérinaire », « Dr ... », bloc d'adresse contenant "DR" ou "VÉTÉRINAIRE", ou nom de clinique vétérinaire). NE JAMAIS mettre le vétérinaire dans "client" : un nom contenant "DR" ou "VÉTÉRINAIRE" ne peut PAS être le client.
- "cheval" = le nom du cheval concerné.
- "type_document" = facture, devis, compte-rendu vétérinaire, analyse de laboratoire, ordonnance, autre.

Règles spécifiques aux rapports de laboratoire (en-tête LABÉO / Santé-Animale / COFRAC) :
- Le document comporte DEUX blocs d'adresse : le PREMIER bloc est le client (ex. société d'entraînement destinataire), tout bloc suivant contenant "DR", "VÉTÉRINAIRE" ou une clinique vétérinaire est le vétérinaire.
- Le cheval se trouve sous « Identification du cheval » / « Horse's identity », champ « Nom » / « Name ».

Exemple (rapport de laboratoire LABÉO) :
texte : "LABÉO ... SOCIETE D'ENTRAINEMENT HENRI FRANCOIS DEVIN SAS, 32 AVENUE DU GENERAL LECLERC, 60270 GOUVIEUX / MADAME CAMPION FLORE, DR VETERINAIRE, EQUICARE VETERINAIRES EQUINS ... / Identification du cheval (Horse's identity) - Nom (Name) : ADALET"
réponse : {"client": "SOCIETE D'ENTRAINEMENT HENRI FRANCOIS DEVIN SAS", "cheval": "ADALET", "veterinaire": "MADAME CAMPION FLORE", "type_document": "analyse de laboratoire", "confiance": 0.95, "motif": "1er bloc = client, bloc DR VETERINAIRE = vétérinaire"}

Réponds UNIQUEMENT avec un objet JSON valide, sans texte autour :
{"client": "<nom du propriétaire ou null>", "cheval": "<nom du cheval ou null>", "veterinaire": "<nom du vétérinaire ou null>", "type_document": "<type>", "confiance": <nombre entre 0 et 1>, "motif": "<justification courte>"}
Mets "confiance" basse (0.0 à 0.4) si le texte est illisible, ne mentionne aucun cheval, ou si client et vétérinaire sont ambigus.
Texte du document :
"""


class TriPdfMailsInput(BaseModel):
    mail_source: str = "gmail"
    query: str = "in:inbox has:attachment filename:pdf"
    max_messages: int = 20
    max_age_days: int = 30
    confidence_threshold: float = 0.8
    imap_mailbox: str = "INBOX"
    imap_processed_folder: str = "Traites"


MONTHS_EN = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]


def imap_since_date(max_age_days: int) -> str:
    since = date.today() - timedelta(days=max_age_days)
    return f"{since.day:02d}-{MONTHS_EN[since.month - 1]}-{since.year}"


async def process_pdf(
    summary: dict,
    message_id: str,
    filename: str,
    pdf_b64: str,
    confidence_threshold: float,
) -> bool:
    try:
        markdown = await ocr_pdf(pdf_b64)
        extraction = await extract_client_cheval(markdown)
        client_folder = None
        if extraction["client"]:
            client_folder = await resolve_client_folder(extraction["client"])
        needs_review = not rules.is_confident(
            rules.Extraction(
                client=extraction["client"],
                cheval=extraction["cheval"],
                confiance=extraction["confiance"],
                motif=extraction["motif"],
            ),
            confidence_threshold,
        )
        relative_path = rules.build_destination(
            client_folder,
            extraction["cheval"],
            filename,
            needs_review,
        )
        destination = await write_pdf_file(relative_path, pdf_b64)
        entry = {
            "message_id": message_id,
            "file": filename,
            "destination": destination,
            "client": client_folder,
            "cheval": extraction["cheval"],
            "veterinaire": extraction.get("veterinaire"),
            "type_document": extraction.get("type_document"),
            "confiance": extraction["confiance"],
            "motif": extraction["motif"],
        }
        if needs_review:
            summary["quarantined"].append(entry)
        else:
            summary["classified"].append(entry)
        return True
    except Exception as error:
        summary["errors"].append(
            {"message_id": message_id, "file": filename, "error": str(error)}
        )
        return False


@workflows.activity(start_to_close_timeout=timedelta(minutes=1))
async def list_pdf_message_ids(
    query: str,
    max_results: int,
    gmail: ConnectorClient = Depends(gmail_connector),
) -> list[str]:
    async with gmail.http_client() as http:
        response = await http.get(
            "users/me/messages",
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
            f"users/me/messages/{message_id}",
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
            f"users/me/messages/{message_id}/attachments/{attachment_id}"
        )
        response.raise_for_status()
        data = response.json()
    return base64.urlsafe_b64encode(
        base64.urlsafe_b64decode(data["data"])
    ).decode("ascii")


@workflows.activity(start_to_close_timeout=timedelta(minutes=1))
async def archive_message(
    message_id: str,
    gmail: ConnectorClient = Depends(gmail_connector),
) -> None:
    async with gmail.http_client() as http:
        response = await http.post(
            f"users/me/messages/{message_id}/modify",
            json={"removeLabelIds": ["INBOX"]},
        )
        response.raise_for_status()


def imap_connect() -> imaplib.IMAP4_SSL:
    rules.load_project_env()
    required = ["IMAP_HOST", "IMAP_USER", "IMAP_PASSWORD"]
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise RuntimeError(
            f"Variables manquantes dans le .env du projet : {', '.join(missing)}"
        )
    host = os.environ["IMAP_HOST"]
    port = int(os.environ.get("IMAP_PORT", "993"))
    imap = imaplib.IMAP4_SSL(host, port)
    imap.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
    return imap


@workflows.activity(start_to_close_timeout=timedelta(minutes=1))
async def imap_list_unseen(
    max_results: int, mailbox: str, max_age_days: int
) -> list[str]:
    imap = imap_connect()
    try:
        imap.select(mailbox)
        status, data = imap.uid(
            "search", None, "UNSEEN", f"SINCE {imap_since_date(max_age_days)}"
        )
        if status != "OK":
            return []
        uids = data[0].split()
        return [u.decode("ascii") for u in uids[:max_results]]
    finally:
        imap.logout()


@workflows.activity(start_to_close_timeout=timedelta(minutes=3))
async def imap_fetch_pdf_parts(uid: str, mailbox: str) -> list[dict]:
    imap = imap_connect()
    try:
        imap.select(mailbox)
        status, data = imap.uid("fetch", uid, "(BODYSTRUCTURE)")
        parts: list[dict] = []
        if status == "OK" and data and data[0] and isinstance(data[0], tuple):
            for part_number, filename in rules.parse_bodystructure(data[0][1]):
                part_status, pdata = imap.uid(
                    "fetch", uid, f"(BODY.PEEK[{part_number}])"
                )
                if (
                    part_status == "OK"
                    and pdata
                    and pdata[0]
                    and isinstance(pdata[0], tuple)
                ):
                    payload = pdata[0][1]
                    parts.append(
                        {
                            "filename": filename,
                            "payload_b64": base64.b64encode(payload).decode("ascii"),
                        }
                    )
        if not parts:
            status, data = imap.uid("fetch", uid, "(BODY.PEEK[])")
            if (
                status == "OK"
                and data
                and data[0]
                and isinstance(data[0], tuple)
            ):
                raw_b64 = base64.b64encode(data[0][1]).decode("ascii")
                parts = rules.extract_pdf_attachments_mime(raw_b64)
        return parts
    finally:
        imap.logout()


@workflows.activity(start_to_close_timeout=timedelta(minutes=1))
async def imap_mark_processed(
    uid: str, mailbox: str, processed_folder: str
) -> None:
    imap = imap_connect()
    try:
        imap.select(mailbox)
        status, _ = imap.uid("copy", uid, processed_folder)
        if status != "OK":
            raise RuntimeError(
                f"IMAP copy vers {processed_folder} a echoue pour uid {uid}"
            )
        imap.uid("store", uid, "+FLAGS", "(\\Deleted)")
        imap.expunge()
    finally:
        imap.logout()


@workflows.activity(start_to_close_timeout=timedelta(minutes=5))
async def ocr_pdf(pdf_b64: str) -> str:
    client = get_mistral_client()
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
    client = get_mistral_client()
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
        "veterinaire": extraction.veterinaire,
        "type_document": extraction.type_document,
        "confiance": extraction.confiance,
        "motif": extraction.motif,
    }


@workflows.activity(start_to_close_timeout=timedelta(minutes=1))
async def resolve_client_folder(client: str) -> str:
    rules.load_project_env()
    root = rules.normalize_unc_root(os.environ["NETWORK_SHARE_ROOT"])
    aliases = rules.load_aliases(os.environ.get("CLIENT_ALIASES_FILE", ""))
    key = rules.normalize_client_key(client)
    if key in aliases:
        return aliases[key]
    if os.path.isdir(root):
        for entry in os.listdir(root):
            if os.path.isdir(os.path.join(root, entry)):
                if rules.normalize_client_key(entry) == key:
                    return entry
    return rules.sanitize_component(client)


@workflows.activity(start_to_close_timeout=timedelta(minutes=2))
async def write_pdf_file(relative_path: str, pdf_b64: str) -> str:
    rules.load_project_env()
    if not os.environ.get("NETWORK_SHARE_ROOT"):
        raise RuntimeError("NETWORK_SHARE_ROOT manquant dans le .env du projet")
    root = rules.normalize_unc_root(os.environ["NETWORK_SHARE_ROOT"])
    if root in ("", "\\\\"):
        raise RuntimeError(
            "NETWORK_SHARE_ROOT invalide : indiquez un chemin UNC du type "
            "\\\\serveur\\partage\\PDF"
        )
    destination = os.path.join(root, *relative_path.split("/"))
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    if os.path.exists(destination):
        base, dot, ext = destination.rpartition(".")
        destination = f"{base}-doublon.{ext}"
    with open(destination, "wb") as handle:
        handle.write(base64.b64decode(pdf_b64))
    return destination


@workflows.workflow.define(name="tri-pdf-mails")
@uses_connectors(gmail_connector)
class TriPdfMailsWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: TriPdfMailsInput) -> dict:
        summary: dict = {
            "processed_messages": 0,
            "classified": [],
            "quarantined": [],
            "errors": [],
        }
        if input.mail_source == "imap":
            uids = await imap_list_unseen(
                input.max_messages, input.imap_mailbox, input.max_age_days
            )
            for uid in uids:
                try:
                    attachments = await imap_fetch_pdf_parts(
                        uid, input.imap_mailbox
                    )
                except Exception as error:
                    summary["errors"].append(
                        {"message_id": uid, "file": None, "error": str(error)}
                    )
                    continue
                if not attachments:
                    continue
                message_failed = False
                for attachment in attachments:
                    ok = await process_pdf(
                        summary,
                        uid,
                        attachment["filename"],
                        attachment["payload_b64"],
                        input.confidence_threshold,
                    )
                    message_failed = message_failed or not ok
                if not message_failed:
                    await imap_mark_processed(
                        uid, input.imap_mailbox, input.imap_processed_folder
                    )
                    summary["processed_messages"] += 1
        else:
            message_ids = await list_pdf_message_ids(
                f"{input.query} newer_than:{input.max_age_days}d",
                input.max_messages,
            )
            for message_id in message_ids:
                message = await get_message(message_id)
                attachments = rules.extract_pdf_attachments(message)
                if not attachments:
                    continue
                message_failed = False
                for attachment in attachments:
                    pdf_b64 = await get_attachment(
                        message_id, attachment["attachment_id"]
                    )
                    ok = await process_pdf(
                        summary,
                        message_id,
                        attachment["filename"],
                        pdf_b64,
                        input.confidence_threshold,
                    )
                    message_failed = message_failed or not ok
                if not message_failed:
                    await archive_message(message_id)
                    summary["processed_messages"] += 1
        return summary
