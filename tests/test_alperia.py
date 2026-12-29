import hashlib
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app import service
from app.alperia import AlperiaInvoice, parse_alperia_invoice_text
from app.config import load_config
from app.database import Database
from app.mail import parse_message


SUMMARY = """Dati di fatturazione
Data di emissione
04/04/2027
Numero della fattura elettronica
valida ai fini fiscali
AEL0000000123
Periodo di competenza della bolletta
01/03/2027 - 31/03/2027
Totale da pagare
42,30 €
Termine di pagamento: 24/04/2027
Data di scadenza dell'offerta: 01/01/2028"""


def _pdf(text: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    lines = [f"<{line.encode('cp1252').hex()}> Tj T*" for line in text.splitlines()]
    stream = DecodedStreamObject()
    stream.set_data(("BT /F1 12 Tf 14 TL 30 760 Td " + " ".join(lines) + " ET").encode())
    page.replace_contents(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_summary_ignores_consumption_history_and_offer_dates():
    invoice = parse_alperia_invoice_text(
        "Storico consumi dal 01/01/2026 al 31/12/2026\n"
        "Data di scadenza: 01/02/2026\n"
        "Data di scadenza delle condizioni economiche: 31/12/2027\n"
        "Totale spesa 11,00 €\n" + SUMMARY.replace("42,30 €", "1.042,30\u00a0€")
    )
    assert invoice == AlperiaInvoice(
        amount="1.042,30 €", due_date="2027-04-24", issue_date="2027-04-04",
        invoice_number="AEL0000000123", period_key="2027_03", period_description="marzo 2027",
    )


def test_header_fallback_and_partial_data():
    invoice = parse_alperia_invoice_text(
        "Bolletta n.AEL0000000456 del 5.2.2027\n"
        "Importo da pagare: € 0,00\n"
        "Data di scadenza dell'offerta: 10/03/2027\n"
        "Consumo annuo dal 01/01/2026 al 31/12/2026"
    )
    assert invoice == AlperiaInvoice(
        amount="0,00 €", invoice_number="AEL0000000456", issue_date="2027-02-05",
    )


@pytest.mark.parametrize("period", ["31/02/2027 - 30/03/2027", "30/03/2027 - 01/03/2027"])
def test_invalid_dates_are_omitted(period):
    invoice = parse_alperia_invoice_text(
        f"Periodo di fatturazione: {period} Termine di pagamento: 31/04/2027"
    )
    assert invoice == AlperiaInvoice()


@pytest.mark.parametrize(
    ("start", "key", "description"),
    [
        ("01/01/2027", "2027_01-02", "gennaio-febbraio 2027"),
        ("01/12/2026", "2026_12-2027_02", "dicembre 2026 - febbraio 2027"),
    ],
)
def test_period_across_months(start, key, description):
    invoice = parse_alperia_invoice_text(f"Periodo di riferimento dal {start} al 28/02/2027")
    assert (invoice.period_key, invoice.period_description) == (key, description)


def test_shared_formatter_keeps_iren_portal_fields():
    invoice = service.IrenInvoice(portal_id="123", invoice_number="456", due_date="2027-01-21")
    _, fields = service._invoice_notification_details(invoice)
    assert fields == {"portal_invoice_id": "123", "invoice_number": "456", "due_date": "21/01/2027"}


def test_alperia_attachments_webhook_and_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_FILE", str(Path("config/config.yaml").resolve()))
    config = load_config()
    rule = config["providers"]["alperia"]
    config["providers"] = {"alperia": rule}
    config["paths"] = {"data": tmp_path / "data", "archive": tmp_path / "archive"}
    config["runtime"].update(
        imap_username="synthetic", imap_password="synthetic", test_mode="off",
        test_provider="all", ha_webhook_url="https://example.invalid",
    )
    original = _pdf(SUMMARY)
    revised = _pdf(SUMMARY.replace("42,30", "52,30").replace("0123", "0124"))
    unreadable = _pdf("")
    message = EmailMessage()
    message["From"] = rule["sender"]
    message["Subject"] = rule["subject_prefix"] + " n.99999999"
    message["Date"] = "Mon, 05 Apr 2027 12:00:00 +0000"
    message.set_content("Totale da pagare 99,99 €")
    for i, data in enumerate([original, original, revised, unreadable]):
        message.add_attachment(data, maintype="application", subtype="pdf", filename=f"{i}.pdf")
    item = parse_message("101", message.as_bytes())
    imap = MagicMock()
    imap.__enter__.return_value.search.return_value = [item]
    monkeypatch.setattr(service, "GmailImapClient", Mock(return_value=imap))
    post = Mock()
    monkeypatch.setattr("app.notifications.requests.post", post)

    service.process_cycle(config)
    service.process_cycle(config)

    first, second, fallback = [call.kwargs["json"] for call in post.call_args_list]
    folder = tmp_path / "archive" / "Corrente"
    assert first["provider"] == "alperia"
    assert first["status"] == "archiviata"
    assert first["period"] == first["billing_period"] == "2027_03"
    assert first["file"] == str(folder / "27_03.pdf")
    assert Path(first["file"]).read_bytes() == original
    expected = {
        "amount": "42,30 €", "due_date": "24/04/2027", "issue_date": "04/04/2027",
        "invoice_number": "AEL0000000123", "billing_period_description": "marzo 2027",
    }
    for key, value in expected.items():
        assert first[key] == value
        assert value in first["message"]
    digest = hashlib.sha256(revised).hexdigest()
    assert second["file"] == str(folder / f"27_03_versione_{digest[:8]}.pdf")
    assert Path(second["file"]).read_bytes() == revised
    assert second["amount"] == "52,30 €"
    assert second["invoice_number"] == "AEL0000000124"
    assert fallback["status"] == "archiviata"
    assert fallback["file"] == str(folder / "27_04.pdf")
    assert not (expected.keys() | {"billing_period"}) & fallback.keys()
    db = Database(tmp_path / "data" / "bollette.sqlite3")
    assert db.message_status(item.key) == "done"
    assert db.find_document(digest)["period"] == "2027_03"
