from datetime import datetime, timezone
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from pypdf import PdfWriter

from app import service
from app.config import load_config
from app.database import Database
from app.mail import MailItem
from app.umbra import UmbraBillingPeriodError, UmbraDownload, parse_umbra_invoice_text


@pytest.mark.parametrize("separator", ["-", "–"])
def test_reference_period_takes_precedence_over_consumption_history(separator):
    invoice = parse_umbra_invoice_text(
        "Storico consumi dal 01/01/2026 al 31/05/2026\n"
        "Emessa il 08/10/2026\nPeriodicità fatturazione bimestrale\n"
        f"Periodo di riferimento 12/08/2026 {separator} 08/10/2026\n"
        "Periodo di riferimento dal 12/08/26 al 08/10/26"
    )

    assert invoice.filename == "26_08-09.pdf"
    assert invoice.period_key == "2026_08-09"
    assert invoice.issue_date == "08/10/2026"


def test_legacy_period_across_year_boundary():
    invoice = parse_umbra_invoice_text("Fattura sintetica dal 12/12/26 al 08/02/27")

    assert invoice.filename == "26_12-01.pdf"


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("Periodo di riferimento 01/08/2026 - 30/08/2026", "due mesi di competenza"),
        ("Periodo di riferimento 01/08/2026 - 30/10/2026", "due mesi di competenza"),
        ("Periodo di riferimento 01/07/2026 - 30/10/2026", "supera tre mesi"),
        (
            "Periodo di riferimento 12/08/2026 - 08/10/2026 "
            "Periodo di fatturazione 01/06/2026 - 08/08/2026",
            "più periodi di fatturazione",
        ),
    ],
)
def test_rejects_non_bimonthly_or_ambiguous_period(text, error):
    with pytest.raises(UmbraBillingPeriodError, match=error):
        parse_umbra_invoice_text(text)


def test_retries_period_errors_without_repeating_home_assistant_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_FILE", str(Path(__file__).resolve().parents[1] / "config/config.yaml"))
    config = load_config()
    rule = config["providers"]["umbraacque"]
    config["providers"] = {"umbraacque": rule}
    config["paths"] = {"data": tmp_path / "data", "archive": tmp_path / "archive"}
    config["runtime"].update(
        imap_username="synthetic", imap_password="synthetic", test_mode="off",
        test_provider="all", umbra_enabled=True, umbra_retry_seconds=0,
    )
    item = MailItem(
        uid="100", message_id="<test@example.invalid>", sender=rule["sender"],
        subject=rule["subject_prefix"] + "fattura sintetica",
        date=datetime(2026, 10, 8, tzinfo=timezone.utc), attachments=[], raw_message=EmailMessage(),
    )
    imap = MagicMock()
    imap.__enter__.return_value = imap
    imap.search.return_value = [item]
    monkeypatch.setattr(service, "GmailImapClient", Mock(return_value=imap))
    monkeypatch.setattr(service, "extract_umbra_invoice_link", Mock(return_value="https://example.invalid"))
    notifier = Mock()
    monkeypatch.setattr(service, "HomeAssistantNotifier", Mock(return_value=notifier))

    stream = BytesIO()
    pdf = PdfWriter()
    pdf.add_blank_page(width=100, height=100)
    pdf.write(stream)
    content = stream.getvalue()
    long_period = UmbraDownload(content, "sintetica.pdf", "dal 01/07/2026 al 30/10/2026")
    missing_period = UmbraDownload(content, "sintetica.pdf", "Periodo non disponibile")
    valid_period = UmbraDownload(content, "sintetica.pdf", "Periodo di riferimento 12/08/2026 - 08/10/2026")
    download = Mock(side_effect=[long_period, long_period, missing_period, valid_period])
    monkeypatch.setattr(service, "download_umbra_invoice", download)

    for _ in range(5):
        service.process_cycle(config)

    assert download.call_count == 4
    assert [call.kwargs["status"] for call in notifier.send.call_args_list] == [
        "errore", "errore", "archiviata",
    ]
    assert (config["paths"]["archive"] / rule["archive_subdir"] / "26_08-09.pdf").read_bytes() == content
    assert Database(config["paths"]["data"] / "bollette.sqlite3").message_status(item.key) == "done"
