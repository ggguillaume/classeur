import base64
import json
import re
import unicodedata
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from pathlib import Path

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

    for candidate in [Path(__file__).resolve(), *Path(__file__).resolve().parents]:
        env_file = candidate / ".env"
        if not env_file.exists():
            continue
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"'))
        return


def project_root() -> Path:
    for candidate in [Path(__file__).resolve(), *Path(__file__).resolve().parents]:
        if (candidate / "pyproject.toml").exists():
            return candidate
    return Path(__file__).resolve().parent


LEGAL_WORDS = frozenset(
    {
        "mr", "mme", "monsieur", "madame", "earl", "sas", "sasu", "sarl",
        "eurl", "sa", "societe", "ste", "entrainement", "ecurie", "d", "de",
        "du", "la", "le", "les", "et",
    }
)


def normalize_client_key(name: str) -> str:
    v = unicodedata.normalize("NFD", name or "")
    v = "".join(c for c in v if unicodedata.category(c) != "Mn")
    v = re.sub(r"[^a-z0-9]+", " ", v.lower()).strip()
    tokens = sorted(t for t in v.split() if t not in LEGAL_WORDS)
    return " ".join(tokens)


def load_aliases(path: str) -> dict:
    if not path:
        return {}
    p = Path(path)
    if not p.is_absolute():
        p = project_root() / path
    if not p.exists():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return {normalize_client_key(k): v for k, v in data.items()}


@dataclass
class Extraction:
    client: str | None
    cheval: str | None
    confiance: float
    motif: str
    veterinaire: str | None = None
    type_document: str | None = None
    raw: str = field(repr=False, default="")


VET_MARKERS = ("dr ", "docteur", "veterinaire", "vétérinaire", "clinique", "vet ")


def looks_like_vet(name: str | None) -> bool:
    if not name:
        return False
    lowered = name.lower()
    return any(marker in lowered for marker in VET_MARKERS)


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
        veterinaire=sanitize_component(data.get("veterinaire")) or None,
        type_document=sanitize_component(data.get("type_document")) or None,
        raw=raw,
    )


def is_confident(extraction: Extraction, threshold: float) -> bool:
    return (
        extraction.client is not None
        and not looks_like_vet(extraction.client)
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


def _as_str(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "ignore")
    return str(value)


def parse_bodystructure(node, prefix="", out=None) -> list:
    if out is None:
        out = []
    if not isinstance(node, (list, tuple)) or not node:
        return out
    first = node[0]
    if not isinstance(first, (str, bytes)):
        return out
    ptype = _as_str(first).lower()
    if ptype in ("multipart", "message"):
        children = node[-1] if isinstance(node[-1], (list, tuple)) else []
        for i, sub in enumerate(children, 1):
            child = str(i) if prefix == "" else f"{prefix}.{i}"
            parse_bodystructure(sub, child, out)
    else:
        params = node[2] if len(node) > 2 else None
        name = None
        if isinstance(params, dict):
            for k, v in params.items():
                if _as_str(k).lower() == "name":
                    name = v
        elif isinstance(params, (list, tuple)):
            for pair in params:
                if (
                    isinstance(pair, (list, tuple))
                    and len(pair) >= 2
                    and _as_str(pair[0]).lower() == "name"
                ):
                    name = pair[1]
        name = _as_str(name) if name is not None else None
        if name and name.lower().endswith(".pdf"):
            out.append((prefix, name))
    return out
