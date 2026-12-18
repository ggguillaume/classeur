import base64
import json
import re
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser

MAX_COMPONENT_LENGTH = 80
QUARANTINE_DIR = "A-verifier"


def normalize_unc_root(value: str) -> str:
    v = value.strip().strip('"')
    had_unc = v.startswith("\\")
    v = re.sub(r"\\{2,}", lambda m: "\\", v)
    v = v.rstrip("\\/")
    if had_unc:
        v = "\\\\" + v.lstrip("\\")
    return v


def load_project_env() -> None:
    import os
    from pathlib import Path

    start = Path(__file__).resolve()
    for candidate in [start, *start.parents]:
        env_file = candidate / ".env"
        if not env_file.exists():
            continue
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())
        return


@dataclass
class Extraction:
    client: str | None
    cheval: str | None
    confiance: float
    motif: str
    raw: str = field(repr=False, default="")


def sanitize_component(name: str | None) -> str:
    if not name:
        return ""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", name)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".").strip()
    return cleaned[:MAX_COMPONENT_LENGTH]


def parse_extraction(raw: str) -> Extraction:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data = json.loads(text)
    confiance = data.get("confiance", 0)
    try:
        confiance = max(0.0, min(1.0, float(confiance)))
    except (TypeError, ValueError):
        confiance = 0.0
    return Extraction(
        client=sanitize_component(data.get("client")) or None,
        cheval=sanitize_component(data.get("cheval")) or None,
        confiance=confiance,
        motif=str(data.get("motif", "")),
        raw=raw,
    )


def is_confident(extraction: Extraction, threshold: float) -> bool:
    return (
        extraction.client is not None
        and extraction.cheval is not None
        and extraction.confiance >= threshold
    )


def build_destination(
    client: str | None,
    cheval: str | None,
    filename: str,
    needs_review: bool,
) -> str:
    safe_filename = sanitize_component(filename) or "document.pdf"
    if not safe_filename.lower().endswith(".pdf"):
        safe_filename += ".pdf"
    if needs_review or not client or not cheval:
        return f"{QUARANTINE_DIR}/{safe_filename}"
    return f"{client}/{cheval}/{safe_filename}"


def extract_pdf_attachments(message: dict) -> list[dict]:
    found: list[dict] = []

    def walk(part: dict) -> None:
        filename = (part.get("filename") or "").strip()
        body = part.get("body") or {}
        attachment_id = body.get("attachmentId")
        if filename.lower().endswith(".pdf") and attachment_id:
            found.append(
                {
                    "attachment_id": attachment_id,
                    "filename": filename,
                    "size": int(body.get("size") or 0),
                }
            )
        for sub in part.get("parts") or []:
            walk(sub)

    payload = message.get("payload") or {}
    walk(payload)
    return found


def extract_pdf_attachments_mime(raw_b64: str) -> list[dict]:
    raw = base64.b64decode(raw_b64)
    message = BytesParser(policy=policy.default).parsebytes(raw)
    found: list[dict] = []
    for part in message.walk():
        filename = part.get_filename()
        if not filename or not filename.lower().endswith(".pdf"):
            continue
        payload = part.get_payload(decode=True)
        if payload:
            found.append(
                {
                    "filename": filename,
                    "payload_b64": base64.b64encode(payload).decode("ascii"),
                }
            )
    return found
