"""Email sender: renders the HTML digest template and sends via SMTP or Outlook COM."""
from __future__ import annotations

import base64
import logging
import smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse

import keyring
from jinja2 import Environment, FileSystemLoader

from digest.config import EmailConfig, SmtpConfig
from digest.models import MgmtSection, SourceItem, SummarizedItem

log = logging.getLogger(__name__)

VALID_SOURCES = {"jira", "confluence", "teams", "outlook"}

GROUP_ORDER = ["confluence", "jira_mentions", "jira_comments", "new", "jira_changes", "updates"]
GROUP_ICONS: Dict[str, str] = {
    "confluence": "📄",
    "jira_mentions": "🔔",
    "jira_comments": "💬",
    "new": "✨",
    "jira_changes": "🔁",
    "updates": "🔄",
}
GROUP_LABELS: Dict[str, str] = {
    "confluence": "Confluence",
    "jira_mentions": "Jira: Erwähnungen",
    "jira_comments": "Jira: Kommentare & Beschreibungen",
    "new": "Jira: Neue Tickets",
    "jira_changes": "Jira: Feldänderungen",
    "updates": "Updates & Aktivität",
}

SOURCE_ICONS: Dict[str, str] = {
    "jira": "📋",
    "confluence": "📄",
    "teams": "💬",
    "outlook": "📧",
}
SOURCE_LABELS: Dict[str, str] = {
    "jira": "Jira",
    "confluence": "Confluence",
    "teams": "Teams",
    "outlook": "Outlook",
}

_NEW_KINDS = {"new_ticket"}
_JIRA_COMMENT_KINDS = {"comment", "description_change"}
_JIRA_CHANGE_KINDS = {"field_change", "assignment"}


def _kind_to_group(source: str, kind: str) -> str:
    if source == "confluence":
        return "confluence"
    if source == "jira":
        if kind == "mention":
            return "jira_mentions"
        if kind in _JIRA_COMMENT_KINDS:
            return "jira_comments"
        if kind in _JIRA_CHANGE_KINDS:
            return "jira_changes"
    if kind in _NEW_KINDS:
        return "new"
    return "updates"


def _build_sections(
    items: List[SummarizedItem],
    project_order: Optional[List[str]] = None,
) -> tuple:
    """Group items by (project, kind-group).

    Items without a project (Teams/Outlook, and any Confluence mention on a space
    outside every configured project) land in a shared `general` bucket rather than
    a synthetic project block. Project blocks are ordered per `project_order` (the
    order projects are declared in config) when given, else by first appearance.
    """
    by_project: Dict[str, Dict[str, List[SummarizedItem]]] = {}
    general: Dict[str, List[SummarizedItem]] = {}

    for item in items:
        group = _kind_to_group(item.source, item.kind)
        if item.project:
            by_project.setdefault(item.project, {}).setdefault(group, []).append(item)
        else:
            general.setdefault(group, []).append(item)

    if project_order:
        ordered_names = [name for name in project_order if name in by_project]
        ordered_names += [name for name in by_project if name not in ordered_names]
    else:
        ordered_names = list(by_project.keys())

    projects = [{"name": name, "groups": by_project[name]} for name in ordered_names]
    return projects, general


TEMPLATES_DIR = Path(__file__).parent / "templates"

_ALLOWED_URL_SCHEMES = {"http", "https"}

# Fail fast at import time if the template files are missing (deployment error).
assert (TEMPLATES_DIR / "digest.html.j2").exists(), (
    f"Email template missing: {TEMPLATES_DIR / 'digest.html.j2'}. "
    "Ensure the digest/templates/ directory is present."
)
assert (TEMPLATES_DIR / "mgmt_summary.html.j2").exists(), (
    f"Management summary template missing: {TEMPLATES_DIR / 'mgmt_summary.html.j2'}. "
    "Ensure the digest/templates/ directory is present."
)


def _safe_url(url: str) -> str:
    """Return url if scheme is http/https, else '#' to prevent javascript: injection."""
    try:
        scheme = urlparse(url).scheme.lower()
    except Exception:
        return "#"
    return url if scheme in _ALLOWED_URL_SCHEMES else "#"


def _format_timing_text(timing: dict) -> str:
    t_fetch = timing.get("t_fetch", 0)
    t_sum = timing.get("t_sum", 0)
    n_fetched = timing.get("n_fetched", 0)
    n_summarized = timing.get("n_summarized", 0)
    model_stats = timing.get("model_stats", {})

    sep = "  " + "─" * 30
    lines = [
        f"  {'fetch':<11} {t_fetch:5.1f}s   {n_fetched} item{'s' if n_fetched != 1 else ''}",
        f"  {'summarize':<11} {t_sum:5.1f}s   {n_summarized} item{'s' if n_summarized != 1 else ''}",
        sep,
        f"  {'total':<11} {t_fetch + t_sum:5.1f}s",
    ]

    if model_stats:
        model_times = model_stats.get("times", {})
        model_errors = model_stats.get("errors", {})
        all_models = sorted(set(model_times) | set(model_errors))
        if all_models:
            lines += ["", "  Model response times:"]
            for model in all_models:
                times = model_times.get(model, [])
                errs = model_errors.get(model, 0)
                avg_str = (
                    f"{sum(times)/len(times):.2f}s avg ({len(times)} call{'s' if len(times) != 1 else ''})"
                    if times else "no successful calls"
                )
                err_str = f", {errs} error{'s' if errs != 1 else ''}" if errs else ""
                lines.append(f"    {model}: {avg_str}{err_str}")

    return "\n".join(lines)


def _pluralise(count: int, singular: str, plural: Optional[str] = None) -> str:
    if plural is None:
        plural = singular + "s"
    return f"{count} {singular if count == 1 else plural}"


def _build_subject(prefix: str, now: datetime, n_items: int, n_sources: int) -> str:
    weekday = now.strftime("%a")          # "Thu"
    day = str(now.day)                    # "9" (no zero-pad)
    month = now.strftime("%b")            # "Apr"
    hhmm = now.strftime("%H:%M")          # "14:30"
    items_str = _pluralise(n_items, "item")
    sources_str = _pluralise(n_sources, "source")
    return f"{prefix} {weekday} {day} {month} · {hhmm} — {items_str} across {sources_str}"


def _render_html(
    projects: List[dict],
    general: Dict[str, List[SummarizedItem]],
    subject: str,
    notices: Optional[List[str]] = None,
    time_range: Optional[str] = None,
    timing: Optional[dict] = None,
    command_line: Optional[str] = None,
    info: Optional[List[str]] = None,
) -> str:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
    )
    env.filters["safe_url"] = _safe_url
    template = env.get_template("digest.html.j2")
    return template.render(
        subject=subject,
        projects=projects,
        general=general,
        group_order=GROUP_ORDER,
        group_icons=GROUP_ICONS,
        group_labels=GROUP_LABELS,
        source_icons=SOURCE_ICONS,
        source_labels=SOURCE_LABELS,
        notices=notices or [],
        info=info or [],
        time_range=time_range,
        timing_text=_format_timing_text(timing) if timing else None,
        command_line=command_line,
    )


def _smtp_send(
    smtp_cfg: SmtpConfig,
    recipient: str,
    subject: str,
    html_body: str,
    m365_token: Optional[str] = None,
) -> bool:
    sender = smtp_cfg.sender or smtp_cfg.username

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(html_body, "html"))

    if smtp_cfg.use_oauth2:
        if not m365_token:
            raise RuntimeError(
                "smtp.use_oauth2 requires an M365 token. "
                "Run: python digest/main.py --setup-auth"
            )
        xoauth2 = base64.b64encode(
            f"user={smtp_cfg.username}\x01auth=Bearer {m365_token}\x01\x01".encode()
        ).decode()
    else:
        password = keyring.get_password("digest-smtp", smtp_cfg.username)
        if password is None:
            raise RuntimeError(
                f"No SMTP password found in keyring for {smtp_cfg.username!r}. "
                "Run: python digest/main.py --setup-smtp-auth"
            )

    try:
        with smtplib.SMTP(smtp_cfg.host, smtp_cfg.port, timeout=30) as server:
            if smtp_cfg.use_tls:
                server.starttls()
            if smtp_cfg.use_oauth2:
                code, resp = server.docmd("AUTH", "XOAUTH2 " + xoauth2)
                if code != 235:
                    raise smtplib.SMTPAuthenticationError(code, resp)
            else:
                server.login(smtp_cfg.username, password)
            server.sendmail(sender, recipient, msg.as_string())
    except Exception as exc:
        log.error("Failed to send email via SMTP: %s", exc)
        return False

    return True


def send_via_smtp(
    items: List[SummarizedItem],
    config: EmailConfig,
    smtp_cfg: SmtpConfig,
    recipient: str,
    dry_run: bool = False,
    now: Optional[datetime] = None,
    notices: Optional[List[str]] = None,
    time_range: Optional[str] = None,
    timing: Optional[dict] = None,
    m365_token: Optional[str] = None,
    command_line: Optional[str] = None,
    project_order: Optional[List[str]] = None,
    info: Optional[List[str]] = None,
) -> bool:
    """Render and send the digest email via SMTP.

    dry_run=True sends to the configured sender (self-preview) rather than the
    real recipient, so the HTML email lands in your own inbox for inspection.
    """
    if not items:
        return False

    valid_items = [i for i in items if i.source in VALID_SOURCES]
    if not valid_items:
        return False

    projects, general = _build_sections(valid_items, project_order)

    n_items = len(valid_items)
    n_sources = len({it.source for it in valid_items})
    _now = now if now is not None else datetime.now().astimezone()
    subject = _build_subject(config.subject_prefix, _now, n_items, n_sources)
    html_body = _render_html(projects, general, subject, notices, time_range, timing, command_line, info)

    if dry_run:
        preview_to = smtp_cfg.sender or smtp_cfg.username
        print(f"\nDRY RUN — sending preview to {preview_to}\n{'─' * 60}")
        return _smtp_send(smtp_cfg, preview_to, subject, html_body, m365_token)

    return _smtp_send(smtp_cfg, recipient, subject, html_body, m365_token)


def send_mgmt_summary_via_smtp(
    sections: List[MgmtSection],
    subject: str,
    config: EmailConfig,
    smtp_cfg: SmtpConfig,
    recipient: str,
    dry_run: bool = False,
    time_range: Optional[str] = None,
    notices: Optional[List[str]] = None,
    m365_token: Optional[str] = None,
    command_line: Optional[str] = None,
    info: Optional[List[str]] = None,
) -> bool:
    html_body = _render_mgmt_html(sections, subject, time_range, notices, command_line, info)

    if dry_run:
        preview_to = smtp_cfg.sender or smtp_cfg.username
        print(f"\nDRY RUN — sending preview to {preview_to}\n{'─' * 60}")
        for section in sections:
            print(f"\n=== {section.name} ({section.label}) ===")
            print(section.narrative)
            print(f"\n[{len(section.jira_items)} Jira tickets, {len(section.confluence_items)} Confluence pages]")
        return _smtp_send(smtp_cfg, preview_to, subject, html_body, m365_token)

    return _smtp_send(smtp_cfg, recipient, subject, html_body, m365_token)


def send_html_via_smtp(
    subject: str, html_body: str, smtp_cfg: SmtpConfig, recipient: str, m365_token: Optional[str] = None,
) -> bool:
    """Send an already rendered HTML mail (used by modes that render their own template)."""
    return _smtp_send(smtp_cfg, recipient, subject, html_body, m365_token)


def send_html_via_com(subject: str, html_body: str, recipient: str, display_only: bool = False) -> bool:
    try:
        import win32com.client
    except ImportError:
        log.error("pywin32 is not installed — cannot send via Outlook COM. Run: pip install pywin32")
        return False

    try:
        outlook = win32com.client.Dispatch("Outlook.Application")
        mail = outlook.CreateItem(0)
        mail.To = recipient
        mail.Subject = subject
        mail.HTMLBody = html_body
        if display_only:
            mail.Display()
        else:
            mail.Send()
    except Exception as exc:
        log.error("Failed to send mail via Outlook COM: %s", exc)
        return False

    return True


def send_via_com(
    items: List[SummarizedItem],
    config: EmailConfig,
    recipient: str,
    dry_run: bool = False,
    now: Optional[datetime] = None,
    notices: Optional[List[str]] = None,
    time_range: Optional[str] = None,
    timing: Optional[dict] = None,
    command_line: Optional[str] = None,
    project_order: Optional[List[str]] = None,
    info: Optional[List[str]] = None,
) -> bool:
    """Render the digest and send (or preview as draft) via Outlook Classic COM.

    dry_run=True opens the draft in Outlook for review without sending.
    dry_run=False sends immediately via mail.Send().

    Requires pywin32 (`pip install pywin32`). Returns True on success, False if
    there are no items or if Outlook COM automation fails.
    """
    if not items:
        return False

    valid_items = [i for i in items if i.source in VALID_SOURCES]
    if not valid_items:
        return False

    projects, general = _build_sections(valid_items, project_order)

    n_items = len(valid_items)
    n_sources = len({it.source for it in valid_items})
    _now = now if now is not None else datetime.now().astimezone()
    subject = _build_subject(config.subject_prefix, _now, n_items, n_sources)
    html_body = _render_html(projects, general, subject, notices, time_range, timing, command_line, info)

    try:
        import win32com.client  # pywin32 — Windows only
    except ImportError:
        log.error(
            "pywin32 is not installed — cannot send via Outlook COM. "
            "Run: pip install pywin32"
        )
        return False

    try:
        outlook = win32com.client.Dispatch("Outlook.Application")
        mail = outlook.CreateItem(0)  # 0 = olMailItem
        mail.To = recipient
        mail.Subject = subject
        mail.HTMLBody = html_body
        if dry_run:
            mail.Display()
        else:
            mail.Send()
    except Exception as exc:
        log.error("Failed to send via Outlook COM: %s", exc)
        return False

    return True


def _render_mgmt_section(section: MgmtSection) -> dict:
    lines = [ln.strip() for ln in section.narrative.strip().splitlines() if ln.strip()]
    bullet_items = [ln[2:] for ln in lines if ln.startswith("- ")]
    if bullet_items:
        paragraphs = []
    else:
        paragraphs = [p.strip() for p in section.narrative.split("\n\n") if p.strip()]
        if not paragraphs:
            paragraphs = [section.narrative.strip()]

    return {
        "name": section.name,
        "label": section.label,
        "narrative_paragraphs": paragraphs,
        "bullet_items": bullet_items,
        "done_tickets": [i for i in section.jira_items if i.kind == "ticket_done"],
        "wip_tickets": [i for i in section.jira_items if i.kind == "ticket_wip"],
        "todo_tickets": [i for i in section.jira_items if i.kind == "ticket_todo"],
        "confluence_items": section.confluence_items,
        "ticket_queries": section.ticket_queries,
    }


def _render_mgmt_html(
    sections: List[MgmtSection],
    subject: str,
    time_range: Optional[str] = None,
    notices: Optional[List[str]] = None,
    command_line: Optional[str] = None,
    info: Optional[List[str]] = None,
) -> str:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    env.filters["safe_url"] = _safe_url
    template = env.get_template("mgmt_summary.html.j2")

    return template.render(
        subject=subject,
        time_range=time_range,
        notices=notices or [],
        info=info or [],
        sections=[_render_mgmt_section(s) for s in sections],
        command_line=command_line,
    )


def send_mgmt_summary_via_com(
    sections: List[MgmtSection],
    subject: str,
    config: EmailConfig,
    recipient: str,
    dry_run: bool = False,
    time_range: Optional[str] = None,
    notices: Optional[List[str]] = None,
    command_line: Optional[str] = None,
    info: Optional[List[str]] = None,
) -> bool:
    html_body = _render_mgmt_html(sections, subject, time_range, notices, command_line, info)

    try:
        import win32com.client
    except ImportError:
        log.error("pywin32 is not installed — cannot send via Outlook COM. Run: pip install pywin32")
        return False

    try:
        outlook = win32com.client.Dispatch("Outlook.Application")
        mail = outlook.CreateItem(0)
        mail.To = recipient
        mail.Subject = subject
        mail.HTMLBody = html_body
        if dry_run:
            mail.Display()
        else:
            mail.Send()
    except Exception as exc:
        log.error("Failed to send management summary via Outlook COM: %s", exc)
        return False

    return True
