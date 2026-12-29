from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from .pdf_utils import MONTHS

_MONTH_NAMES = {number: name for name, number in MONTHS.items()}
_DATE = r"(\d{1,2}[./-]\d{1,2}[./-]\d{4})(?!\d)"
_NUMBER = r"([A-Z0-9][A-Z0-9/-]{0,30}\d)\b"


@dataclass(frozen=True)
class AlperiaInvoice:
    amount: str = ""
    due_date: str = ""
    issue_date: str = ""
    invoice_number: str = ""
    period_key: str = ""
    period_description: str = ""


def _date(value: str) -> date | None:
    try:
        return datetime.strptime(re.sub(r"[.-]", "/", value), "%d/%m/%Y").date()
    except ValueError:
        return None


def _billing_period(text: str) -> tuple[str, str]:
    # The PDF also contains historical consumption and individual tariff ranges.
    match = re.search(
        r"\bPeriodo di (?:competenza(?: della bolletta)?|fatturazione|riferimento)"
        r"\s*:?\s*(?:dal )?" + _DATE + r"\s*(?:[-–—]|al)\s*" + _DATE,
        text, re.IGNORECASE,
    )
    if not match:
        return "", ""
    start, end = map(_date, match.groups())
    if not start or not end or end < start:
        return "", ""

    first, last = _MONTH_NAMES[start.month], _MONTH_NAMES[end.month]
    if start.year != end.year:
        return f"{start:%Y_%m}-{end:%Y_%m}", f"{first} {start.year} - {last} {end.year}"
    if start.month != end.month:
        return f"{start:%Y_%m}-{end:%m}", f"{first}-{last} {end.year}"
    return f"{end:%Y_%m}", f"{last} {end.year}"


def parse_alperia_invoice_text(text: str) -> AlperiaInvoice:
    """Read the labeled billing summary independently of the archive period."""
    text = " ".join(text.split())
    total = re.search(
        r"\b(?:Totale|Importo) da pagare\s*:?\s*(?:€\s*)?"
        r"(-?(?:\d{1,3}(?:[. ]\d{3})+|\d+),\d{2})(?!\d)",
        text, re.IGNORECASE,
    )
    due = re.search(r"\bTermine di pagamento\s*:?\s*" + _DATE, text, re.IGNORECASE)
    if not due:
        due = re.search(r"\b(?:Data di scadenza|Scade il)\s*:?\s*" + _DATE, text, re.IGNORECASE)
    issued = re.search(r"\bData di emissione\s*:?\s*" + _DATE, text, re.IGNORECASE)
    number = re.search(
        r"\bNumero (?:della )?fattura(?: elettronica)?(?: valida ai fini fiscali)?"
        r"\s*:?\s*" + _NUMBER,
        text, re.IGNORECASE,
    )
    header = re.search(
        r"\b(?:Bolletta|Fattura) n[.°]?\s*" + _NUMBER + r" del " + _DATE,
        text, re.IGNORECASE,
    )
    due_date = _date(due[1]) if due else None
    issue_date = _date(issued[1]) if issued else None
    invoice_number = number[1] if number else ""
    if header:
        invoice_number = invoice_number or header[1]
        issue_date = issue_date or _date(header[2])
    period_key, period_description = _billing_period(text)
    return AlperiaInvoice(
        amount=f"{total[1].replace(' ', '.')} €" if total else "",
        due_date=due_date.isoformat() if due_date else "",
        issue_date=issue_date.isoformat() if issue_date else "",
        invoice_number=invoice_number,
        period_key=period_key,
        period_description=period_description,
    )
