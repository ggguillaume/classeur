import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "apps/worker/src")
)

from worker.workflows import rules


def test_sanitize_component_removes_path_separators():
    assert rules.sanitize_component('a/b\\c:d*e?f"g<h>i|j') == "a b c d e f g h i j"


def test_sanitize_component_trims_and_limits():
    assert rules.sanitize_component("  nom   du client  ") == "nom du client"
    assert len(rules.sanitize_component("x" * 200)) == 80
    assert rules.sanitize_component(None) == ""
    assert rules.sanitize_component("...") == ""


def test_parse_extraction_valid_json():
    ext = rules.parse_extraction(
        '{"client": "Ferme Dupont", "cheval": "Éclair", "confiance": 0.95, "motif": "facture"}'
    )
    assert ext.client == "Ferme Dupont"
    assert ext.cheval == "Éclair"
    assert ext.confiance == 0.95
    assert ext.motif == "facture"


def test_parse_extraction_fenced_json():
    ext = rules.parse_extraction(
        '```json\n{"client": "A", "cheval": "B", "confiance": 0.5, "motif": "m"}\n```'
    )
    assert ext.client == "A" and ext.cheval == "B"


def test_parse_extraction_clamps_confiance():
    ext = rules.parse_extraction(
        '{"client": "A", "cheval": "B", "confiance": 7, "motif": "m"}'
    )
    assert ext.confiance == 1.0
    ext = rules.parse_extraction(
        '{"client": "A", "cheval": "B", "confiance": "nul", "motif": "m"}'
    )
    assert ext.confiance == 0.0


def test_is_confident():
    ext = rules.Extraction(client="A", cheval="B", confiance=0.9, motif="")
    assert rules.is_confident(ext, 0.8)
    assert not rules.is_confident(ext, 0.95)
    ext_low = rules.Extraction(client=None, cheval="B", confiance=0.99, motif="")
    assert not rules.is_confident(ext_low, 0.8)


def test_build_destination_classified():
    dest = rules.build_destination("Ferme Dupont", "Éclair", "facture.pdf", False)
    assert dest == "Ferme Dupont/Éclair/facture.pdf"


def test_build_destination_quarantine():
    dest = rules.build_destination("A", "B", "scan.pdf", True)
    assert dest == "A-verifier/scan.pdf"
    dest = rules.build_destination(None, None, "illisible.pdf", True)
    assert dest == "A-verifier/illisible.pdf"


def test_build_destination_adds_pdf_extension():
    dest = rules.build_destination("A", "B", "rapport", False)
    assert dest == "A/B/rapport.pdf"


def test_build_destination_sanitizes_filename():
    dest = rules.build_destination("A", "B", "../../etc/passwd.pdf", False)
    assert ".." not in dest
    assert dest.startswith("A/B/")


def _message_with_parts(parts):
    return {"payload": {"parts": parts}}


def test_extract_pdf_attachments_nested():
    message = _message_with_parts(
        [
            {
                "filename": "",
                "parts": [
                    {
                        "filename": "facture.pdf",
                        "body": {"attachmentId": "att-1", "size": 1234},
                    },
                    {
                        "filename": "image.png",
                        "body": {"attachmentId": "att-2", "size": 10},
                    },
                ],
            },
            {
                "filename": "devis.PDF",
                "body": {"attachmentId": "att-3", "size": 50},
            },
        ]
    )
    found = rules.extract_pdf_attachments(message)
    assert [f["attachment_id"] for f in found] == ["att-1", "att-3"]
    assert found[0]["filename"] == "facture.pdf"


def test_extract_pdf_attachments_empty():
    assert rules.extract_pdf_attachments({"payload": {}}) == []
    assert rules.extract_pdf_attachments({}) == []


def test_extract_pdf_attachments_mime():
    import base64
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "a@b.c"
    msg["Subject"] = "facture"
    msg.set_content("voir piece jointe")
    msg.add_attachment(
        b"%PDF-fake-content",
        maintype="application",
        subtype="pdf",
        filename="facture.pdf",
    )
    msg.add_attachment(
        b"image-bytes",
        maintype="image",
        subtype="png",
        filename="logo.png",
    )
    raw_b64 = base64.b64encode(msg.as_bytes()).decode("ascii")
    found = rules.extract_pdf_attachments_mime(raw_b64)
    assert len(found) == 1
    assert found[0]["filename"] == "facture.pdf"
    assert base64.b64decode(found[0]["payload_b64"]) == b"%PDF-fake-content"


def test_extract_pdf_attachments_mime_without_pdf():
    import base64
    from email.message import EmailMessage

    msg = EmailMessage()
    msg.set_content("texte seul")
    raw_b64 = base64.b64encode(msg.as_bytes()).decode("ascii")
    assert rules.extract_pdf_attachments_mime(raw_b64) == []


def test_normalize_unc_root_doubled_backslashes():
    assert rules.normalize_unc_root("\\\\\\\\serveur\\\\partage\\\\PDF") == "\\\\serveur\\partage\\PDF"


def test_normalize_unc_root_simple():
    assert rules.normalize_unc_root("\\\\serveur\\partage\\PDF\\") == "\\\\serveur\\partage\\PDF"


def test_normalize_unc_root_linux_path_unchanged():
    assert rules.normalize_unc_root("/mnt/partage/PDF/") == "/mnt/partage/PDF"


def test_parse_bodystructure_multipart():
    struct = [
        b"multipart", b"mixed",
        [[b"name", None]], None, None, None, None,
        [
            [b"text", b"plain", [[b"charset", b"utf-8"]], None, None, b"7bit", 12],
            [b"application", b"pdf", [[b"name", b"facture.pdf"]], None, None, b"base64", 1234],
            [b"application", b"pdf", [[b"name", b"devis.PDF"]], None, None, b"base64", 99],
            [b"image", b"png", [[b"name", b"logo.png"]], None, None, b"base64", 50],
        ],
    ]
    assert rules.parse_bodystructure(struct) == [
        ("2", "facture.pdf"),
        ("3", "devis.PDF"),
    ]


def test_normalize_client_key_groups_variants():
    assert rules.normalize_client_key("Fabrice Chappet") == rules.normalize_client_key(
        "Mr Ecurie Chappet Fabrice"
    )
    assert rules.normalize_client_key(
        "SOCIETE D'ENTRAINEMENT HENRI FRANCOIS DEVIN SAS"
    ) == rules.normalize_client_key("SOCIETE ENTRAINEMENT DEVIN HENRI FRANCOIS")
    assert rules.normalize_client_key("Frédéric BERMAMN") == "bermamn frederic"
    assert rules.normalize_client_key("MADAME CAMPION FLORE") != rules.normalize_client_key(
        "Fabrice Chappet"
    )


def test_parse_extraction_vet_fields():
    ext = rules.parse_extraction(
        '{"client": "Ferme Dupont", "cheval": "Éclair", "veterinaire": "Dr Martin", "type_document": "analyse de laboratoire", "confiance": 0.9, "motif": "roles clairs"}'
    )
    assert ext.veterinaire == "Dr Martin"
    assert ext.type_document == "analyse de laboratoire"


def test_is_confident_rejects_vet_as_client():
    ext = rules.Extraction(client="Dr Martin", cheval="Éclair", confiance=0.99, motif="")
    assert not rules.is_confident(ext, 0.8)
    ext2 = rules.Extraction(client="Ferme Dupont", cheval="Éclair", confiance=0.9, motif="")
    assert rules.is_confident(ext2, 0.8)


def test_looks_like_vet():
    assert rules.looks_like_vet("Dr Martin")
    assert rules.looks_like_vet("Clinique vétérinaire du Sud")
    assert not rules.looks_like_vet("Ferme Dupont")
    assert not rules.looks_like_vet(None)
