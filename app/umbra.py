from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from email.message import Message
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

log = logging.getLogger(__name__)
UMBRA_HOST = "bollettainterattiva.umbraacque.com"
MONTH_NAMES = {
    1: "gennaio", 2: "febbraio", 3: "marzo", 4: "aprile",
    5: "maggio", 6: "giugno", 7: "luglio", 8: "agosto",
    9: "settembre", 10: "ottobre", 11: "novembre", 12: "dicembre",
}


class UmbraAcqueError(RuntimeError):
    pass


class UmbraBillingPeriodError(UmbraAcqueError):
    pass


@dataclass(frozen=True)
class UmbraInvoice:
    invoice_number: str
    amount: str
    issue_date: str
    due_date: str
    start_date: date
    end_date: date
    filename: str
    period_key: str
    period_description: str

    def notification_details(self) -> tuple[str, dict[str, str]]:
        lines: list[str] = []
        extra: dict[str, str] = {}

        if self.amount:
            lines.append(f"Importo da pagare: {self.amount}")
            extra["amount"] = self.amount
        if self.due_date:
            lines.append(f"Scadenza: {_format_date(self.due_date)}")
            extra["due_date"] = _format_date(self.due_date)
        if self.issue_date:
            lines.append(f"Data emissione: {_format_date(self.issue_date)}")
            extra["issue_date"] = _format_date(self.issue_date)
        if self.invoice_number:
            lines.append(f"Numero fattura: {self.invoice_number}")
            extra["invoice_number"] = self.invoice_number

        extra["billing_period"] = self.period_key
        extra["billing_period_description"] = self.period_description
        return "\n".join(lines), extra


@dataclass(frozen=True)
class UmbraDownload:
    content: bytes
    suggested_filename: str
    page_text: str


def _decode_part(part: Message) -> str:
    try:
        value = part.get_content()
        if isinstance(value, str):
            return value
        if isinstance(value, bytes):
            charset = part.get_content_charset() or "utf-8"
            return value.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError, AttributeError):
        pass

    payload = part.get_payload(decode=True)
    if not payload:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def extract_umbra_invoice_link(message: Message) -> str:
    """Find the direct Umbria Acque interactive-invoice URL without logging its token."""
    candidates: list[str] = []
    parts = message.walk() if message.is_multipart() else [message]

    for part in parts:
        if part.get_content_type() not in {"text/plain", "text/html"}:
            continue
        body = html.unescape(_decode_part(part))
        for raw_url in re.findall(r"https?://[^\s<>\"']+", body, flags=re.IGNORECASE):
            candidate = raw_url.rstrip(".,;:!?)]}")
            try:
                parsed = urlsplit(candidate)
                if parsed.scheme.lower() != "https":
                    continue
                if (parsed.hostname or "").lower() != UMBRA_HOST:
                    continue
                candidates.append(candidate)
            except ValueError:
                continue

    unique = list(dict.fromkeys(candidates))
    if not unique:
        raise UmbraAcqueError(
            f"Nell'email non è presente un link HTTPS diretto a {UMBRA_HOST}"
        )
    if len(unique) > 1:
        raise UmbraAcqueError(
            f"Nell'email sono presenti {len(unique)} link diversi al portale Umbra Acque; "
            "non è possibile scegliere in sicurezza quello della fattura"
        )

    log.info("Link diretto al portale Umbra Acque individuato nell'email")
    return unique[0]


def _parse_date(value: str) -> date | None:
    value = value.strip()
    for fmt in (
        "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y",
        "%d/%m/%y", "%d-%m-%y", "%d.%m.%y",
    ):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _format_date(value: str) -> str:
    parsed = _parse_date(value)
    return parsed.strftime("%d/%m/%Y") if parsed else value


def _month_before(value: date) -> tuple[int, int]:
    if value.month == 1:
        return value.year - 1, 12
    return value.year, value.month - 1


def _billing_period_end(start: date, end: date) -> tuple[int, int]:
    # Umbra Acque shows the reading-period end date at the start of the following
    # month (e.g. 08/10 for the August-September bill). That partial end month is
    # a closing/reading date, not an additional month of competence.
    last_year, last_month = end.year, end.month
    if end.day <= 15 and (end.year, end.month) != (start.year, start.month):
        last_year, last_month = _month_before(end)

    month_count = (last_year - start.year) * 12 + last_month - start.month + 1
    if month_count > 3:
        raise UmbraBillingPeriodError(
            "Il periodo di fatturazione Umbra Acque supera tre mesi; "
            "verificare le date prima di creare il nome del PDF"
        )
    if month_count != 2:
        raise UmbraBillingPeriodError(
            "Il periodo di fatturazione Umbra Acque non corrisponde a due mesi di competenza"
        )
    return last_year, last_month


def parse_umbra_invoice_text(text: str) -> UmbraInvoice:
    """Extract invoice metadata and the bimonthly archive name from page/PDF text."""
    normalized = re.sub(r"\s+", " ", text or "").strip()

    date_pattern = r"(\d{1,2}[./-]\d{1,2}[./-](?:\d{4}|\d{2}))(?!\d)"
    periods = re.findall(
        r"\bPeriodo\s+di\s+(?:riferimento|fatturazione)\s*:?\s*(?:dal\s*)?"
        + date_pattern + r"\s*(?:al\b|[-–—])\s*" + date_pattern,
        normalized,
        flags=re.IGNORECASE,
    )
    if not periods:
        periods = re.findall(
            r"\bdal\s*" + date_pattern + r"\s*al\b\s*" + date_pattern,
            normalized,
            flags=re.IGNORECASE,
        )
    if not periods:
        raise UmbraBillingPeriodError(
            "Non riesco a ricavare il periodo di fatturazione dalla pagina o dal PDF Umbra Acque"
        )

    date_ranges = {(_parse_date(first), _parse_date(last)) for first, last in periods}
    if len(date_ranges) != 1:
        raise UmbraBillingPeriodError(
            "Ho trovato più periodi di fatturazione diversi nella pagina o nel PDF Umbra Acque"
        )
    start, end = date_ranges.pop()
    if not start or not end or end < start:
        raise UmbraBillingPeriodError("Le date del periodo di fatturazione Umbra Acque non sono valide")

    last_year, last_month = _billing_period_end(start, end)
    month_tokens = f"{start.month:02d}-{last_month:02d}"
    filename = f"{start.year % 100:02d}_{month_tokens}.pdf"
    period_key = f"{start.year:04d}_{month_tokens}"

    first_name = MONTH_NAMES[start.month]
    last_name = MONTH_NAMES[last_month]
    if start.year == last_year:
        period_description = f"{first_name}-{last_name} {start.year}"
    else:
        period_description = f"{first_name} {start.year} - {last_name} {last_year}"

    invoice_match = re.search(
        r"\bFattura\s*n\.?\s*([0-9]{8,24})",
        normalized,
        flags=re.IGNORECASE,
    )
    invoice_number = invoice_match.group(1) if invoice_match else ""

    amount_match = re.search(
        r"Quanto\s+devo\s+pagare\?\s*([0-9][0-9. ]*,[0-9]{2})\s*€",
        normalized,
        flags=re.IGNORECASE,
    )
    amount = f"{amount_match.group(1).strip()} €" if amount_match else ""

    due_match = re.search(
        r"(?:Scade\s+il|Data\s+di\s+scadenza)\s*:?\s*" + date_pattern,
        normalized,
        flags=re.IGNORECASE,
    )
    if not due_match:
        due_match = re.search(
            date_pattern + r"\s+(?:Data\s+di\s+scadenza)",
            normalized,
            flags=re.IGNORECASE,
        )

    issue_match = re.search(
        r"(?:Data\s+di\s+emissione|Emessa\s+il)\s*:?\s*" + date_pattern,
        normalized,
        flags=re.IGNORECASE,
    )
    if not issue_match:
        issue_match = re.search(
            date_pattern + r"\s+(?:Data\s+di\s+emissione)",
            normalized,
            flags=re.IGNORECASE,
        )

    return UmbraInvoice(
        invoice_number=invoice_number,
        amount=amount,
        issue_date=issue_match.group(1) if issue_match else "",
        due_date=due_match.group(1) if due_match else "",
        start_date=start,
        end_date=end,
        filename=filename,
        period_key=period_key,
        period_description=period_description,
    )


UMBRA_TUTORIAL_CLOSE_LABEL = (
    "Clicca qui per chiudere il tutorial e visualizzare la tua bolletta"
)


def _dismiss_umbra_tutorial(page) -> bool:
    """Close the first-visit tutorial overlay before locating the PDF download control."""
    body_text = page.locator("body").inner_text(timeout=10000)
    if UMBRA_TUTORIAL_CLOSE_LABEL.casefold() not in body_text.casefold():
        log.info("Tutorial iniziale Umbra Acque non presente")
        return False

    close_instruction = page.get_by_text(
        re.compile(re.escape(UMBRA_TUTORIAL_CLOSE_LABEL), re.IGNORECASE)
    ).last
    if not close_instruction.count() or not close_instruction.is_visible():
        raise UmbraAcqueError(
            "Tutorial iniziale Umbra Acque visualizzato, ma il comando per chiuderlo "
            "non è individuabile"
        )

    close_instruction.click(timeout=10000)
    try:
        close_instruction.wait_for(state="hidden", timeout=10000)
    except PlaywrightTimeoutError as exc:
        raise UmbraAcqueError(
            "Il clic sul comando di chiusura del tutorial Umbra Acque non lo ha chiuso"
        ) from exc

    page.wait_for_timeout(700)
    remaining_text = page.locator("body").inner_text(timeout=10000)
    if UMBRA_TUTORIAL_CLOSE_LABEL.casefold() in remaining_text.casefold():
        raise UmbraAcqueError(
            "Il tutorial Umbra Acque risulta ancora visibile dopo il comando di chiusura"
        )

    log.info("Tutorial iniziale Umbra Acque chiuso; bolletta visualizzata")
    return True


UMBRA_COOKIE_BANNER_MARKERS = (
    "Questo sito usa cookie tecnici",
    "Questo sito web utilizza i cookie",
)
COOKIEBOT_DIALOG_SELECTOR = "#CybotCookiebotDialog"
COOKIEBOT_REJECT_SELECTORS = (
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinDeclineAll",
    "#CybotCookiebotDialogBodyButtonDecline",
)
UMBRA_COOKIE_SETTINGS_LINK = re.compile(r"^\s*clicca\s+qui[.!]?\s*$", re.IGNORECASE)
UMBRA_COOKIE_REJECT_LABELS = (
    re.compile(r"^\s*rifiuta\s+tutti(?:\s+i\s+cookie)?\s*$", re.IGNORECASE),
    re.compile(r"^\s*rifiuta\s+(?:i\s+)?cookie\s+non\s+necessari\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:solo\s+)?cookie\s+necessari(?:\s+soltanto)?\s*$", re.IGNORECASE),
    re.compile(r"^\s*continua\s+senza\s+accettare\s*$", re.IGNORECASE),
    re.compile(r"^\s*rifiuta\s*$", re.IGNORECASE),
)
UMBRA_OPTIONAL_COOKIE_LABEL = re.compile(
    r"analytics|analitic|statistic|marketing|pubblicit|profilaz|social|terze\s+parti|"
    r"misurazione|tracciamento|personalizzaz",
    re.IGNORECASE,
)
UMBRA_COOKIE_SAVE_LABELS = (
    re.compile(r"^\s*salva\s+(?:le\s+)?preferenze\s*$", re.IGNORECASE),
    re.compile(r"^\s*conferma\s+(?:le\s+)?(?:mie\s+)?scelte\s*$", re.IGNORECASE),
    re.compile(r"^\s*salva\s+le\s+mie\s+scelte\s*$", re.IGNORECASE),
)


def _is_optional_cookie_label(label: str) -> bool:
    return bool(UMBRA_OPTIONAL_COOKIE_LABEL.search(label or ""))


def _click_first_visible_named_control(page, patterns) -> bool:
    for pattern in patterns:
        for role in ("button", "link"):
            try:
                control = page.get_by_role(role, name=pattern).last
                if control.count() and control.is_visible():
                    control.click(timeout=8000)
                    return True
            except Exception:  # noqa: BLE001
                continue
    return False


def _disable_optional_cookie_checkboxes(page) -> tuple[int, list[str]]:
    """Uncheck only controls whose accessible labels clearly identify optional tracking."""
    checkboxes = page.locator('input[type="checkbox"]')
    try:
        count = checkboxes.count()
    except Exception:  # noqa: BLE001
        return 0, []

    changed = 0
    changed_labels: list[str] = []
    for index in range(count):
        checkbox = checkboxes.nth(index)
        try:
            details = checkbox.evaluate(
                """el => {
                    const id = el.id;
                    const labels = [];
                    if (id) {
                        document.querySelectorAll('label[for="' + CSS.escape(id) + '"]')
                            .forEach(label => labels.push(label.innerText || label.textContent || ""));
                    }
                    const wrapping = el.closest("label");
                    if (wrapping) labels.push(wrapping.innerText || wrapping.textContent || "");
                    const aria = el.getAttribute("aria-label");
                    if (aria) labels.push(aria);
                    return {
                        checked: !!el.checked,
                        disabled: !!el.disabled,
                        label: labels.join(" ").replace(/\\s+/g, " ").trim()
                    };
                }"""
            )
            label = str(details.get("label", "")).strip()
            if not label or details.get("disabled") or not details.get("checked"):
                continue
            if not _is_optional_cookie_label(label):
                continue
            checkbox.uncheck(timeout=5000)
            changed += 1
            changed_labels.append(label[:100])
        except Exception:  # noqa: BLE001
            continue
    return changed, changed_labels


def _contains_umbra_cookie_banner_text(body_text: str) -> bool:
    normalized = (body_text or "").casefold()
    return any(marker.casefold() in normalized for marker in UMBRA_COOKIE_BANNER_MARKERS)


def _visible_umbra_cookie_banner(page) -> bool:
    """Check known CMP dialogs and visible banner text, not hidden residual DOM text."""
    try:
        cookiebot = page.locator(COOKIEBOT_DIALOG_SELECTOR)
        if cookiebot.count() and cookiebot.last.is_visible():
            return True
    except Exception:  # noqa: BLE001
        pass

    try:
        for marker_text in UMBRA_COOKIE_BANNER_MARKERS:
            marker = page.get_by_text(
                re.compile(re.escape(marker_text), re.IGNORECASE)
            ).last
            if marker.count() and marker.is_visible():
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _continue_after_cookie_rejection(page, output_dir: Path) -> bool:
    """Leave the portal's residual notice untouched and continue after explicit opt-out."""
    if not _visible_umbra_cookie_banner(page):
        return False

    _save_umbra_diagnostics(page, output_dir, prefix="umbra-cookie-after-reject")
    log.warning(
        "Umbra Acque: rifiuto dei cookie opzionali completato; il banner separato del portale "
        "resta visibile. Proseguo verso il download senza cliccare 'Chiudi' "
        "(autorizzazione esplicita dell'utente)."
    )
    return True


def _click_cookiebot_reject(page) -> bool:
    """Use Cookiebot's documented opt-out control before any generic text fallback."""
    for selector in COOKIEBOT_REJECT_SELECTORS:
        try:
            control = page.locator(selector).last
            if control.count() and control.is_visible():
                control.click(timeout=10000)
                log.info("Umbra Acque: selezionato il comando Cookiebot di rifiuto")
                return True
        except Exception:  # noqa: BLE001
            continue

    # Some Cookiebot themes change button IDs but preserve the visible Italian label.
    try:
        control = page.get_by_role(
            "button", name=re.compile(r"^\s*Rifiuta\s*$", re.IGNORECASE)
        ).last
        if control.count() and control.is_visible():
            control.click(timeout=10000)
            log.info("Umbra Acque: selezionato il pulsante Cookiebot Rifiuta")
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _wait_for_cookiebot_to_close(page, timeout: int = 10000) -> None:
    dialog = page.locator(COOKIEBOT_DIALOG_SELECTOR)
    if dialog.count():
        dialog.last.wait_for(state="hidden", timeout=timeout)
        return

    for marker_text in UMBRA_COOKIE_BANNER_MARKERS:
        marker = page.get_by_text(re.compile(re.escape(marker_text), re.IGNORECASE)).last
        if marker.count() and marker.is_visible():
            marker.wait_for(state="hidden", timeout=timeout)
            return


def _cookie_preferences_scope(page, origin_url: str, is_popup: bool):
    """Return a safe scope for consent controls; never search the invoice page globally."""
    if is_popup or page.url != origin_url:
        return page

    for selector in (
        '[role="dialog"]',
        'dialog[open]',
        '[aria-modal="true"]',
        '[id*="cookie" i][class*="modal" i]',
        '[class*="cookie" i][class*="modal" i]',
    ):
        try:
            candidates = page.locator(selector)
            for index in range(candidates.count() - 1, -1, -1):
                candidate = candidates.nth(index)
                if candidate.is_visible():
                    return candidate
        except Exception:  # noqa: BLE001
            continue

    # Some consent managers render a preferences panel without dialog semantics.
    # Only accept the whole page as a scope if it visibly presents preferences UI.
    try:
        body = page.locator("body").inner_text(timeout=3000).casefold()
        has_preferences_heading = any(
            phrase in body
            for phrase in (
                "preferenze cookie",
                "impostazioni cookie",
                "gestisci i cookie",
                "personalizza il consenso",
            )
        )
        has_checkbox = page.locator('input[type="checkbox"]').count() > 0
        if has_preferences_heading and has_checkbox:
            return page
    except Exception:  # noqa: BLE001
        pass
    return None


def _return_to_umbra_invoice_after_cookie_choice(page, origin_url: str) -> None:
    """Return to the original invoice link after saving choices on a same-tab settings route."""
    try:
        if page.url != origin_url:
            page.goto(origin_url, wait_until="domcontentloaded", timeout=30000)
        else:
            page.reload(wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(800)
        _dismiss_umbra_tutorial(page)
    except Exception as exc:  # noqa: BLE001
        raise UmbraAcqueError(
            f"Preferenze cookie salvate, ma impossibile tornare alla pagina fattura ({type(exc).__name__})"
        ) from exc


def _safe_umbra_page_location(page) -> str:
    """Return origin/path only, redacting opaque invoice identifiers and fragments."""
    try:
        parsed = urlsplit(page.url)
        path = parsed.path
        if path.startswith("/mi/"):
            path = "/mi/<id-redacted>"
        return f"{parsed.scheme}://{parsed.netloc}{path}"
    except Exception:  # noqa: BLE001
        return "<url-unavailable>"


def _collect_umbra_consent_state(context, pages: list) -> str:
    """Collect cookie names/domains and storage key names only; never read values."""
    lines: list[str] = []
    try:
        cookies = context.cookies()
    except Exception as exc:  # noqa: BLE001
        cookies = []
        lines.append(f"cookies_error={type(exc).__name__}")

    lines.append("COOKIES (names/domains/flags only; values deliberately omitted)")
    for cookie in sorted(cookies, key=lambda item: (item.get("domain", ""), item.get("name", ""))):
        lines.append(
            "cookie="
            + repr({
                "name": cookie.get("name", ""),
                "domain": cookie.get("domain", ""),
                "path": cookie.get("path", ""),
                "secure": cookie.get("secure", False),
                "httpOnly": cookie.get("httpOnly", False),
                "sameSite": cookie.get("sameSite", ""),
            })
        )

    for index, page in enumerate(pages):
        if page is None:
            continue
        try:
            if page.is_closed():
                continue
        except Exception:  # noqa: BLE001
            continue

        lines.append(f"PAGE_{index}_LOCATION={_safe_umbra_page_location(page)}")
        try:
            storage = page.evaluate(
                """() => ({
                    local: Object.keys(window.localStorage || {}),
                    session: Object.keys(window.sessionStorage || {})
                })"""
            )
            lines.append(f"PAGE_{index}_LOCAL_STORAGE_KEYS={storage.get('local', [])!r}")
            lines.append(f"PAGE_{index}_SESSION_STORAGE_KEYS={storage.get('session', [])!r}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"PAGE_{index}_STORAGE_KEYS_ERROR={type(exc).__name__}")

        try:
            lines.append(
                f"PAGE_{index}_CUSTOM_BANNER_VISIBLE="
                f"{_visible_umbra_cookie_banner(page)}"
            )
        except Exception:  # noqa: BLE001
            pass

    return "\n".join(lines) + "\n"


def _save_umbra_consent_state(context, pages: list, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "umbra-consent-state.txt"
    path.write_text(
        _collect_umbra_consent_state(context, pages),
        encoding="utf-8",
    )
    log.warning(
        "Diagnostica consenso Umbra Acque salvata in %s "
        "(nomi/domìni cookie e chiavi storage; valori esclusi)",
        path,
    )
    return path


def _manage_umbra_cookie_consent(page, output_dir: Path) -> None:
    """Use Cookiebot's explicit Rifiuta action; never accept all or close the banner."""
    body_text = page.locator("body").inner_text(timeout=10000)
    if not _contains_umbra_cookie_banner_text(body_text):
        log.info("Banner cookie Umbra Acque non presente")
        return

    settings_link = page.get_by_role("link", name=UMBRA_COOKIE_SETTINGS_LINK).last
    if not settings_link.count() or not settings_link.is_visible():
        _save_umbra_diagnostics(page, output_dir, prefix="umbra-cookie-preferences")
        raise UmbraAcqueError(
            "Banner cookie Umbra Acque presente, ma il link 'clicca qui' non è cliccabile. "
            "Nessun consenso è stato prestato."
        )

    try:
        link_info = settings_link.evaluate(
            """el => ({
                target: el.getAttribute("target") || "",
                href: el.getAttribute("href") || ""
            })"""
        )
    except Exception:  # noqa: BLE001
        link_info = {"target": "", "href": ""}

    # URLs can contain an opaque invoice/session token: log only the hostname.
    safe_target = ""
    try:
        parsed_target = urlsplit(str(link_info.get("href", "")))
        safe_target = f"{parsed_target.scheme}://{parsed_target.netloc}" if parsed_target.netloc else ""
    except ValueError:
        pass

    origin_url = page.url
    opened_pages = []
    consent_context = page.context
    page.context.on("page", lambda opened: opened_pages.append(opened))
    log.info(
        "Umbra Acque: apro il collegamento alle preferenze cookie (target=%s, destinazione=%s)",
        link_info.get("target") or "stessa scheda",
        safe_target or "gestita dal sito",
    )
    settings_link.click(timeout=10000)
    page.wait_for_timeout(1200)

    preferences_page = opened_pages[-1] if opened_pages else page
    is_popup = preferences_page is not page
    if is_popup:
        try:
            preferences_page.wait_for_load_state("domcontentloaded", timeout=10000)
        except PlaywrightTimeoutError:
            pass

    _save_umbra_diagnostics(
        preferences_page, output_dir, prefix="umbra-cookie-preferences"
    )

    # The supplied screenshot shows Cookiebot's three-button banner:
    # "Accetta tutti", "Accetta selezionati", and the explicit "Rifiuta" action.
    # Cookiebot documents the following IDs for the opt-out action.
    if _click_cookiebot_reject(preferences_page):
        try:
            _wait_for_cookiebot_to_close(preferences_page, timeout=10000)
        except PlaywrightTimeoutError as exc:
            _save_umbra_diagnostics(
                preferences_page, output_dir, prefix="umbra-cookie-after-reject"
            )
            raise UmbraAcqueError(
                "Cookiebot ha ricevuto il comando Rifiuta, ma il banner non si è chiuso"
            ) from exc

        if is_popup:
            try:
                preferences_page.close()
            except Exception:  # noqa: BLE001
                pass

        # The "clicca qui" link can have navigated the current tab to the Privacy page.
        # Always return to the original one-time invoice URL after persisting the choice.
        if is_popup or page.url != origin_url:
            _return_to_umbra_invoice_after_cookie_choice(page, origin_url)
        else:
            page.wait_for_timeout(700)

        _save_umbra_consent_state(
            consent_context,
            [page, preferences_page],
            output_dir,
        )
        _continue_after_cookie_rejection(page, output_dir)
        log.info(
            "Umbra Acque: rifiuto Cookiebot completato; continuo con il download della fattura"
        )
        return

    # Generic CMP fallback: only operate on an actual preferences dialog/screen.
    scope = _cookie_preferences_scope(preferences_page, origin_url, is_popup)
    if scope is not None:
        if _click_first_visible_named_control(scope, UMBRA_COOKIE_REJECT_LABELS):
            preferences_page.wait_for_timeout(700)
            if is_popup:
                try:
                    preferences_page.close()
                except Exception:  # noqa: BLE001
                    pass
            if is_popup or page.url != origin_url:
                _return_to_umbra_invoice_after_cookie_choice(page, origin_url)

            _continue_after_cookie_rejection(page, output_dir)
            log.info("Umbra Acque: cookie opzionali rifiutati; continuo con il download")
            return

        changed, labels = _disable_optional_cookie_checkboxes(scope)
        if changed and _click_first_visible_named_control(scope, UMBRA_COOKIE_SAVE_LABELS):
            preferences_page.wait_for_timeout(700)
            if is_popup:
                try:
                    preferences_page.close()
                except Exception:  # noqa: BLE001
                    pass
            if is_popup or page.url != origin_url:
                _return_to_umbra_invoice_after_cookie_choice(page, origin_url)
            _continue_after_cookie_rejection(page, output_dir)
            log.info(
                "Umbra Acque: disattivate categorie cookie opzionali (%d): %s; continuo con il download",
                changed,
                labels,
            )
            return

    _save_umbra_diagnostics(
        preferences_page, output_dir, prefix="umbra-cookie-preferences"
    )
    raise UmbraAcqueError(
        "Non ho trovato un controllo esplicito per rifiutare i cookie opzionali. "
        "Non ho premuto Accetta tutti, Accetta selezionati o Chiudi; "
        "screenshot e testo delle preferenze sono stati salvati."
    )

def _safe_network_url(url: str) -> dict[str, str]:
    """Return only scheme, host, and a redacted path; never query or fragment."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        raw_segments = [segment for segment in parsed.path.split("/") if segment]
        safe_segments = []
        for index, segment in enumerate(raw_segments):
            if (index == 1 and raw_segments[0].lower() == "mi") or len(segment) >= 24 or (
                segment.isdigit() and len(segment) >= 7
            ):
                safe_segments.append("<redacted>")
            else:
                safe_segments.append(segment[:80])
        path = "/" + "/".join(safe_segments) if safe_segments else "/"
        return {
            "scheme": parsed.scheme.lower(),
            "host": host,
            "path": path,
        }
    except Exception:  # noqa: BLE001
        return {"scheme": "", "host": "", "path": "<unavailable>"}


def _is_umbra_first_party(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host == "umbraacque.com" or host.endswith(".umbraacque.com")


def _umbra_tracking_block_reason(url: str) -> str | None:
    """Return a reason for a narrowly-scoped tracking resource, otherwise None."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None

    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "/").lower()

    # Doxee interaction telemetry endpoint observed in the real invoice page trace.
    if host == "api-headlight.doxee.com":
        return "Doxee Headlight interaction telemetry"

    # Matomo tracker host and its bootstrap/init script observed in the trace.
    if host == "matomo.doxeeplatform.com":
        return "Matomo analytics"
    if host == "media-platform.doxee.com" and path.startswith("/static/matomo/"):
        return "Matomo initialization script"

    # Block only the exact FingerprintJS asset, not the whole jsDelivr CDN.
    if (
        host == "cdn.jsdelivr.net"
        and path == "/npm/@fingerprintjs/fingerprintjs@3.0.6/dist/fp.min.js"
    ):
        return "FingerprintJS browser fingerprinting library"

    # Google Tag Manager is intentionally not blocked yet: the trace only showed
    # the library being loaded, not a subsequent analytics/ads transmission.
    return None


def _install_umbra_tracking_block(context, tracker: dict) -> None:
    """Abort only observed tracking endpoints; keep portal/CDN/application traffic intact."""
    def handle_route(route) -> None:
        request = route.request
        reason = _umbra_tracking_block_reason(request.url)
        if reason:
            safe = _safe_network_url(request.url)
            key = (safe["host"], safe["path"], reason)
            tracker["blocked_requests"][key] = (
                tracker["blocked_requests"].get(key, 0) + 1
            )
            log.info(
                "Umbra Acque: bloccata risorsa tracking (%s) %s%s",
                reason,
                safe["host"],
                safe["path"],
            )
            route.abort("blockedbyclient")
            return
        route.continue_()

    context.route("**/*", handle_route)
    log.info(
        "Filtro tracking Umbra Acque attivo: Headlight, Matomo e FingerprintJS specifico"
    )


def _new_umbra_network_tracker(context):
    """Collect request metadata only: no headers, bodies, cookie values, or query strings."""
    tracker = {
        "requests": {},
        "response_statuses": {},
        "request_failures": {},
        "pages": [],
        "cookie_names": [],
        "blocked_requests": {},
        "_page_objects": [],
    }
    attached_pages: set[int] = set()

    def add_page(page) -> None:
        identity = id(page)
        if identity in attached_pages:
            return
        attached_pages.add(identity)
        tracker["_page_objects"].append(page)
        try:
            tracker["pages"].append(_safe_network_url(page.url))
        except Exception:  # noqa: BLE001
            pass

        def record_request(request) -> None:
            safe = _safe_network_url(request.url)
            host = safe["host"]
            key = (
                host,
                safe["path"],
                str(request.resource_type or "other"),
                str(request.method or "GET"),
                not _is_umbra_first_party(host),
            )
            entry = tracker["requests"].setdefault(
                key,
                {"host": host, "path": safe["path"], "resource_type": key[2],
                 "method": key[3], "third_party": key[4], "count": 0},
            )
            entry["count"] += 1

        def record_response(response) -> None:
            safe = _safe_network_url(response.url)
            key = (safe["host"], safe["path"], int(response.status))
            tracker["response_statuses"][key] = tracker["response_statuses"].get(key, 0) + 1

            # Record only cookie names from Set-Cookie response headers, never their values.
            try:
                set_cookie = response.headers.get("set-cookie", "")
                for line in re.split(r",(?=\s*[^;,=\s]+=[^;,]*)", set_cookie):
                    first = line.split(";", 1)[0]
                    name = first.split("=", 1)[0].strip()
                    if name and name not in tracker["cookie_names"]:
                        tracker["cookie_names"].append(name)
            except Exception:  # noqa: BLE001
                pass

        def record_failure(request) -> None:
            safe = _safe_network_url(request.url)
            key = (safe["host"], safe["path"], str(request.resource_type or "other"))
            tracker["request_failures"][key] = tracker["request_failures"].get(key, 0) + 1

        page.on("request", record_request)
        page.on("response", record_response)
        page.on("requestfailed", record_failure)

    context.on("page", add_page)
    return tracker, add_page


def _save_umbra_network_diagnostics(context, tracker: dict, pages: list, output_dir: Path) -> None:
    """Persist aggregated network inventory and cookie names, excluding secrets and content."""
    try:
        cookies = []
        for cookie in context.cookies():
            cookies.append({
                "name": cookie.get("name", ""),
                "domain": cookie.get("domain", ""),
                "path": cookie.get("path", ""),
                "secure": bool(cookie.get("secure", False)),
                "httpOnly": bool(cookie.get("httpOnly", False)),
                "sameSite": cookie.get("sameSite", ""),
            })

        rendered_pages = []
        for page in pages:
            try:
                if page.is_closed():
                    continue
                rendered_pages.append({
                    "location": _safe_network_url(page.url),
                    "scripts": page.evaluate(
                        """() => Array.from(document.scripts)
                            .map(s => s.src).filter(Boolean)
                            .map(u => ({host: new URL(u).hostname}))"""
                    ),
                    "iframes": page.evaluate(
                        """() => Array.from(document.querySelectorAll("iframe"))
                            .map(f => f.src).filter(Boolean)
                            .map(u => {
                                const x = new URL(u);
                                return {host: x.hostname, path: x.pathname};
                            })"""
                    ),
                })
            except Exception as exc:  # noqa: BLE001
                rendered_pages.append({"inspection_error": type(exc).__name__})

        request_rows = sorted(
            tracker["requests"].values(),
            key=lambda item: (item["host"], item["resource_type"], item["path"]),
        )
        response_rows = [
            {"host": key[0], "path": key[1], "status": key[2], "count": count}
            for key, count in sorted(tracker["response_statuses"].items())
        ]
        failure_rows = [
            {"host": key[0], "path": key[1], "resource_type": key[2], "count": count}
            for key, count in sorted(tracker["request_failures"].items())
        ]

        report = {
            "privacy_note": (
                "No request query strings, fragments, headers, bodies, cookie values, "
                "or invoice page text are stored."
            ),
            "requests": request_rows,
            "responses": response_rows,
            "request_failures": failure_rows,
            "blocked_requests": [
                {"host": key[0], "path": key[1], "reason": key[2], "count": count}
                for key, count in sorted(tracker["blocked_requests"].items())
            ],
            "set_cookie_names": sorted(tracker["cookie_names"]),
            "browser_cookies": sorted(cookies, key=lambda item: (item["domain"], item["name"])),
            "pages": rendered_pages,
        }
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "umbra-network-diagnostic.json"
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log.warning("Inventario rete Umbra Acque salvato in %s", path)
    except Exception as exc:  # noqa: BLE001
        log.warning("Diagnostica rete Umbra Acque non riuscita (%s)", type(exc).__name__)


def _save_umbra_diagnostics(
    page, output_dir: Path, prefix: str = "umbra-error"
) -> None:
    """Save screenshot and rendered text locally; never persist the secret invoice URL."""
    screenshot = output_dir / f"{prefix}.png"
    text_file = output_dir / f"{prefix}.txt"
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(screenshot), full_page=True)
        body_text = page.locator("body").inner_text(timeout=5000)
        text_file.write_text(body_text, encoding="utf-8")
        log.warning(
            "Diagnostica Umbra Acque salvata: %s e %s",
            screenshot,
            text_file,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "Salvataggio diagnostica Umbra Acque non riuscito (%s)",
            type(exc).__name__,
        )


def _umbra_download_click_target(page, text_locator, output_dir: Path):
    """Resolve the PDF link/button beside the label and save a token-safe DOM inventory."""
    details = text_locator.evaluate(
        """el => {
            const semantic = 'a,button,[role="button"],[onclick],[tabindex]';
            const visible = node => {
                const r = node.getBoundingClientRect();
                const s = getComputedStyle(node);
                return r.width > 0 && r.height > 0 &&
                    s.display !== "none" && s.visibility !== "hidden";
            };
            const safeUrl = raw => {
                if (!raw) return "";
                try {
                    const u = new URL(raw, location.href);
                    if (!["http:", "https:"].includes(u.protocol)) return "<non-http-link>";
                    const parts = u.pathname.split("/");
                    for (let i = 0; i < parts.length; i++) {
                        if ((i === 2 && parts[1] === "mi") ||
                            parts[i].length >= 24 || /^[0-9]{7,}$/.test(parts[i])) {
                            parts[i] = "<redacted>";
                        }
                    }
                    return u.origin + parts.join("/");
                } catch (_) {
                    return "<invalid-link>";
                }
            };
            const describe = node => {
                const s = getComputedStyle(node);
                const r = node.getBoundingClientRect();
                return {
                    tag: node.tagName.toLowerCase(),
                    id: (node.id || "").slice(0, 100),
                    role: node.getAttribute("role") || "",
                    type: node.getAttribute("type") || "",
                    className: (typeof node.className === "string" ? node.className : "").slice(0, 180),
                    ariaLabel: (node.getAttribute("aria-label") || "").slice(0, 120),
                    title: (node.getAttribute("title") || "").slice(0, 120),
                    alt: (node.getAttribute("alt") || "").slice(0, 100),
                    href: safeUrl(node.getAttribute("href")),
                    downloadAttribute: node.hasAttribute("download"),
                    hasOnclick: node.hasAttribute("onclick"),
                    tabindex: node.getAttribute("tabindex") || "",
                    cursor: s.cursor,
                    pointerEvents: s.pointerEvents,
                    visible: visible(node),
                    rect: {
                        x: Math.round(r.x), y: Math.round(r.y),
                        width: Math.round(r.width), height: Math.round(r.height)
                    }
                };
            };
            const cssPath = node => {
                const parts = [];
                let current = node;
                while (current && current.nodeType === Node.ELEMENT_NODE &&
                       current !== document.documentElement) {
                    let part = current.tagName.toLowerCase();
                    if (current.id) {
                        part += "#" + CSS.escape(current.id);
                        parts.unshift(part);
                        break;
                    }
                    if (current.parentElement) {
                        const same = Array.from(current.parentElement.children)
                            .filter(x => x.tagName === current.tagName);
                        if (same.length > 1) part += ':nth-of-type(' +
                            (same.indexOf(current) + 1) + ')';
                    }
                    if (typeof current.className === "string" && current.className.trim()) {
                        const cls = current.className.trim().split(/\s+/)
                            .filter(x => /^[A-Za-z_-][A-Za-z0-9_-]*$/.test(x)).slice(0, 2);
                        if (cls.length) part += "." + cls.map(CSS.escape).join(".");
                    }
                    parts.unshift(part);
                    current = current.parentElement;
                }
                return parts.join(" > ");
            };

            const ancestors = [];
            let current = el;
            for (let depth = 0; current && depth < 7; depth++, current = current.parentElement) {
                ancestors.push(describe(current));
            }
            const root = el.closest(".c-downloads__wrapper") ||
                el.closest(".c-downloads__body") || el.parentElement;
            const rootInfo = root ? describe(root) : null;
            const descendants = root
                ? Array.from(root.querySelectorAll("*")).filter(visible).slice(0, 80)
                : [];
            const controls = descendants
                .filter(node => node.matches(semantic) || getComputedStyle(node).cursor === "pointer")
                .map(node => ({
                    ...describe(node),
                    selector: cssPath(node),
                    outsideLabel: !node.contains(el) && node !== el
                }));

            const nearestSemantic = el.closest(semantic);
            let chosen = nearestSemantic;
            let selectedBy = nearestSemantic ? "semantic ancestor" : "";
            if (!chosen && root) {
                const candidates = descendants.filter(node =>
                    node !== el && !node.contains(el) &&
                    (node.matches(semantic) || getComputedStyle(node).cursor === "pointer")
                );
                const score = node => {
                    const d = describe(node);
                    const wording = [
                        d.className, d.ariaLabel, d.title, d.alt, d.href
                    ].join(" ").toLowerCase();
                    let value = 0;
                    if (d.downloadAttribute) value += 100;
                    if (/scarica|download|pdf|fattura/.test(wording)) value += 50;
                    if (d.href && d.href !== "<invalid-link>" &&
                        /\\.pdf(?:$|[?#])|download|scarica|fattur/i.test(d.href)) value += 30;
                    if (node.matches("a,button,[role='button'],[onclick]")) value += 10;
                    if (d.cursor === "pointer") value += 5;
                    return value;
                };
                const ranked = candidates.map(node => ({node, score: score(node)}))
                    .sort((a, b) => b.score - a.score);
                if (ranked.length && ranked[0].score > 0 &&
                    (ranked.length === 1 || ranked[0].score > ranked[1].score)) {
                    chosen = ranked[0].node;
                    selectedBy = "unique or highest-ranked control inside downloads wrapper";
                }
            }
            if (!chosen && root && getComputedStyle(root).cursor === "pointer") {
                chosen = root;
                selectedBy = "downloads wrapper has pointer cursor";
            }

            return {
                ancestors,
                root: rootInfo,
                controls,
                selectedBy: selectedBy || "visible text only",
                target: chosen ? describe(chosen) : null,
                selector: chosen ? cssPath(chosen) : ""
            };
        }"""
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "umbra-download-control.txt").write_text(
        json.dumps(details, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    selector = str(details.get("selector") or "").strip()
    if selector:
        try:
            candidate = page.locator(selector).last
            if candidate.count() and candidate.is_visible():
                target = details.get("target") or {}
                log.info(
                    "Umbra Acque: controllo download individuato (%s, tag=%s, classe=%s)",
                    details.get("selectedBy", "selettore DOM"),
                    target.get("tag", "n/d"),
                    target.get("className", "")[:80],
                )
                return candidate
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "Umbra Acque: selettore del controllo download non utilizzabile (%s); "
                "uso il testo visibile",
                type(exc).__name__,
            )

    log.warning(
        "Umbra Acque: nessun controllo download univoco nel contenitore; "
        "uso il testo visibile. Dettagli in /data/tmp/umbra-download-control.txt"
    )
    return text_locator


def download_umbra_invoice(
    invoice_url: str,
    output_dir: Path,
    config: dict,
    debug_screenshot: bool = False,
) -> UmbraDownload:
    """Open the single-use email link and click the portal's direct PDF download."""
    parsed = urlsplit(invoice_url)
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != UMBRA_HOST:
        raise UmbraAcqueError("Il link della fattura non appartiene al dominio Umbra Acque atteso")

    portal_cfg = config.get("umbraacque", {})
    timeout = int(portal_cfg.get("navigation_timeout_ms", 45000))
    download_timeout = int(portal_cfg.get("download_timeout_ms", 45000))
    output_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=bool(portal_cfg.get("headless", True)),
            args=["--disable-dev-shm-usage"],
        )
        page = None
        context = None
        tracker = None
        tracked_pages = []
        try:
            context = browser.new_context(accept_downloads=True)
            tracker, attach_network_tracking = _new_umbra_network_tracker(context)
            if bool(config.get("runtime", {}).get("umbra_block_tracking", False)):
                _install_umbra_tracking_block(context, tracker)
            page = context.new_page()
            attach_network_tracking(page)
            tracked_pages = [page]
            page.set_default_timeout(timeout)
            page.goto(invoice_url, wait_until="domcontentloaded", timeout=timeout)
            # The first visit can display a full-screen tutorial before the invoice page.
            page.wait_for_timeout(1200)
            _dismiss_umbra_tutorial(page)
            _manage_umbra_cookie_consent(page, output_dir)
            tracked_pages = list(tracker["_page_objects"])

            current_host = (urlsplit(page.url).hostname or "").lower()
            if current_host != UMBRA_HOST:
                raise UmbraAcqueError(
                    "Il link Umbra Acque ha reindirizzato a un dominio diverso; download interrotto"
                )

            download_link = page.get_by_text(
                re.compile(r"^\s*Scarica\s+la\s+tua\s+bolletta\s+in\s+pdf\s*$", re.IGNORECASE)
            ).last
            download_link.wait_for(state="visible", timeout=timeout)
            page_text = page.locator("body").inner_text(timeout=10000)
            download_target = _umbra_download_click_target(
                page, download_link, output_dir
            )

            with page.expect_download(timeout=download_timeout) as download_info:
                download_target.click(timeout=15000)
            download = download_info.value

            suggested = Path(download.suggested_filename or "umbra-acque-bolletta.pdf").name
            temporary = output_dir / f"umbra-download-{suggested}"
            try:
                download.save_as(str(temporary))
                content = temporary.read_bytes()
            finally:
                temporary.unlink(missing_ok=True)

            if not content.startswith(b"%PDF-"):
                raise UmbraAcqueError(
                    "Il portale Umbra Acque non ha restituito un PDF valido"
                )
            return UmbraDownload(content, suggested, page_text)

        except Exception as exc:  # noqa: BLE001
            if debug_screenshot and page is not None:
                _save_umbra_diagnostics(page, output_dir)
                if context is not None and tracker is not None:
                    _save_umbra_network_diagnostics(
                        context,
                        tracker,
                        tracked_pages,
                        output_dir,
                    )
            if isinstance(exc, UmbraAcqueError):
                raise
            if isinstance(exc, PlaywrightTimeoutError):
                raise UmbraAcqueError(
                    "Timeout durante apertura pagina o download della bolletta Umbra Acque"
                ) from exc
            raise UmbraAcqueError(
                f"Download Umbra Acque non riuscito ({type(exc).__name__})"
            ) from exc
        finally:
            browser.close()
