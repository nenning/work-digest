"""Main orchestrator: CLI entry point for the work-digest tool."""
from __future__ import annotations

import sys
from pathlib import Path

# When main.py is invoked directly (e.g. `python main.py` from digest/), Python adds
# digest/ to sys.path. We need its parent so that `from digest.X import Y` resolves.
# This mirrors what tests/conftest.py does for the test suite.
_root = str(Path(__file__).resolve().parent.parent)
if _root not in sys.path:
    sys.path.insert(0, _root)

# Piped/redirected stdout defaults to the ANSI codepage (cp1252) on Windows, which can't
# encode e.g. "→"; run_digest.py also decodes our output as UTF-8.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

import argparse
import concurrent.futures
import getpass
import keyring
import logging
import re
import shlex
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from digest import anonymizer, problems
from digest.auth.atlassian import get_auth_header, resolve_atlassian_config
from digest.auth.microsoft import get_token
from digest.config import MAX_LINK_DEPTH, heavy_llm, load_config
from digest.config_annotate import annotate_config
from digest.email_sender import (
    send_via_smtp, send_via_com,
    send_mgmt_summary_via_smtp, send_mgmt_summary_via_com,
)
from digest.models import MgmtSection, SourceItem, SummarizedItem
from digest.page_exclude import EXCLUDED_SCOPE
from digest.sources import confluence, jira, outlook, teams
from digest.sources.mgmt_jira import (
    build_ticket_queries,
    fetch_sprints,
    fetch_team_tickets,
    parse_sprint_specs,
    resolve_project_mgmt_config,
)
from digest.sources.mgmt_confluence import fetch_team_pages
from digest.state import get_last_run, load_state, process_lock, save_state
from digest.summarizer import LLMEndpointError, summarize_items, synthesize_mgmt_summary

log = logging.getLogger(__name__)

ALL_SOURCES = ["jira", "confluence", "teams", "outlook"]
_MAX_ENDPOINT_ATTEMPTS = 3


def _print_notices(notices: List[str]) -> None:
    if not notices:
        return
    print()
    print(f"  {len(notices)} problem(s) during this run:")
    for n in notices:
        print(f"    - {n}")


def _print_info(lines: List[str]) -> None:
    for line in lines:
        print(f"  Info: {line}")


def parse_since(s: str) -> datetime:
    """Parse a time offset or ISO 8601 string into a UTC-aware datetime.

    Accepts:
    - "2h"  → now - 2 hours
    - "7d"  → now - 7 days
    - "2w"  → now - 2 weeks
    - ISO 8601 string → parsed and forced to UTC if naive
    """
    s = s.strip()
    if s and s[-1] in ("h", "d", "w"):
        unit = s[-1]
        try:
            n = int(s[:-1])
        except ValueError:
            raise ValueError(f"Invalid time offset {s!r}: expected format like '2h', '7d', '2w'") from None
        if n <= 0:
            raise ValueError(f"Time offset must be positive, got {n!r}")
        delta = {"h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}[unit]
        return datetime.now(timezone.utc) - delta
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _print_model_stats(model_stats: dict) -> None:
    model_times = model_stats.get("times", {})
    model_errors = model_stats.get("errors", {})
    all_models = sorted(set(model_times) | set(model_errors))
    if not all_models:
        return
    print()
    print("  Model response times:")
    for model in all_models:
        times = model_times.get(model, [])
        errs = model_errors.get(model, 0)
        avg_str = f"{sum(times)/len(times):.2f}s avg ({len(times)} call{'s' if len(times) != 1 else ''})" if times else "no successful calls"
        err_str = f", {errs} error{'s' if errs != 1 else ''}" if errs else ""
        print(f"    {model}: {avg_str}{err_str}")


def _print_timing(t_fetch: float, t_sum: float, t_del: float, n_fetched: int, n_summarized: int) -> None:
    sep = "  " + "-" * 30
    print()
    print(f"  {'fetch':<11} {t_fetch:5.1f}s   {n_fetched} items")
    print(f"  {'summarize':<11} {t_sum:5.1f}s   {n_summarized} items")
    print(f"  {'deliver':<11} {t_del:5.1f}s")
    print(sep)
    print(f"  {'total':<11} {t_fetch + t_sum + t_del:5.1f}s")


def _positive_days(value: str) -> int:
    try:
        days = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"must be a positive whole number of days, got: {value!r}") from None
    if days < 1:
        raise argparse.ArgumentTypeError(f"must be a positive whole number of days, got: {value!r}")
    return days


_WEEK_FORMAT = re.compile(r"^\s*KW\d{1,2}[-\s]\d{4}\s*$", re.IGNORECASE)


def _week_text(value: str) -> str:
    if not _WEEK_FORMAT.match(value):
        raise argparse.ArgumentTypeError(f"must look like KW44-2026, got: {value!r}")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description="Work digest CLI")
    parser.add_argument(
        "--setup-auth",
        action="store_true",
        help="Authenticate with M365 only and exit",
    )
    parser.add_argument(
        "--setup-smtp-auth",
        action="store_true",
        help="Store SMTP password in OS keyring and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print digest to stdout instead of sending email",
    )
    parser.add_argument(
        "--source",
        choices=ALL_SOURCES,
        default=None,
        help="Fetch only this source",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Override state-based since timestamp (e.g. '2h', '7d', or ISO datetime)",
    )

    # Management summary mode
    parser.add_argument(
        "--mgmt-summary",
        action="store_true",
        help="Generate a team management summary instead of a personal digest",
    )
    parser.add_argument(
        "--from",
        dest="from_date",
        default=None,
        metavar="DATE",
        help="Start date for management summary (ISO 8601 or offset like '7d')",
    )
    parser.add_argument(
        "--to",
        dest="to_date",
        default=None,
        metavar="DATE",
        help="End date for management summary (ISO 8601, defaults to now)",
    )
    parser.add_argument(
        "--sprint",
        default=None,
        metavar="SPRINTS",
        help="Sprint name, sprint id or 'current' for management summary; comma-separate several "
             "(e.g. 'Sprint 225,226,227') for one combined view. Dates are derived from the Jira board.",
    )
    parser.add_argument(
        "--assume-done",
        action="store_true",
        help="In management summary: treat in-progress tickets as completed in the narrative",
    )
    parser.add_argument(
        "--combine-subtasks",
        action="store_true",
        help="In management summary: fold sub-tasks into their parent ticket instead of listing "
             "them separately, so the summary covers each parent and its sub-tasks as one unit",
    )
    parser.add_argument(
        "--short",
        action="store_true",
        help="In management summary: produce a very short executive bullet list instead of paragraphs",
    )
    # Spec source monitor mode
    parser.add_argument(
        "--spec-monitor",
        action="store_true",
        help="Check the sources of the Confluence detail specs for changes and generate "
             "change request + delta spec (see docs/architecture/spec-monitor.md)",
    )
    parser.add_argument(
        "--spec",
        default=None,
        metavar="TITLE_OR_ID",
        help="In spec monitor: restrict to one spec (page title or page id)",
    )
    parser.add_argument(
        "--publish-page",
        action="store_true",
        help="In spec monitor and page watch: also create a Confluence page with the collected details",
    )
    parser.add_argument(
        "--page-watch",
        action="store_true",
        help="Report what changed on the configured Confluence page tree (page_watch block) in the last N days: "
             "changes per page, overall summary, change request, delta spec, effort "
             "(see docs/architecture/page-watch.md)",
    )
    parser.add_argument(
        "--days",
        type=_positive_days,
        default=None,
        metavar="N",
        help="With --page-watch: rolling window of N days up to now (default: page_watch.window_days if set, "
             "else the previous calendar week)",
    )
    parser.add_argument(
        "--week",
        type=_week_text,
        default=None,
        metavar="KWnn-YYYY",
        help="With --page-watch: report this calendar week (Monday to Sunday) instead of the previous one; "
             "not combinable with --days",
    )
    parser.add_argument(
        "--page-watch-apply",
        nargs="?",
        const="",
        default=None,
        metavar="TARGET",
        help="Act on the boxes ticked on --page-watch report pages (frozen label, Jira ticket, CR file): "
             "TARGET is KW45-2026, a page id or a page URL; without TARGET every report page of the last 8 "
             "weeks (see docs/architecture/page-watch.md)",
    )
    parser.add_argument(
        "--all-states",
        action="store_true",
        help="In spec monitor: give every spec the full analysis, whatever its status "
             "(ignores spec_monitor.analysis_states)",
    )
    parser.add_argument(
        "--check-references",
        action="store_true",
        help="With --spec-monitor: instead of the source-change analysis, check every spec for references in its "
             "text (ADRs, eCH standards, pages, links, documents) that its Quellen table does not list. "
             "Not part of the standard run; checks all specs whatever their status",
    )
    parser.add_argument(
        "--link-depth",
        type=int,
        choices=range(0, MAX_LINK_DEPTH + 1),
        default=None,
        metavar="N",
        help="With --check-references: how many link levels to follow from the pages listed in the Quellen table to "
             f"suggest missing source pages (0 = off, max {MAX_LINK_DEPTH}; default: spec_monitor.reference_check.link_depth, "
             "else 1)",
    )
    parser.add_argument(
        "--draft",
        action="store_true",
        help="With --check-references: open the report as an unsent Outlook mail draft (COM) instead of sending it",
    )
    parser.add_argument(
        "--create-ticket",
        default=None,
        metavar="TITLE_OR_ID",
        help="Spec monitor follow-up: analyse this spec and create a Jira ticket with its delta "
             "(with --dry-run only a local draft is written)",
    )
    parser.add_argument(
        "--update-spec",
        nargs="?",
        const="*",
        default=None,
        metavar="TITLE_ID_OR_URL",
        help="Spec monitor follow-up: create an updated copy of a spec (Quellen table and text-only "
             "affected sections brought up to the latest source versions) as a NEW sibling Confluence page "
             "with the date in the title; the original is never modified. Give a page title, page id or "
             "Confluence URL to update only that spec; without a value every analysed spec gets a copy "
             "(with --dry-run only previews are written)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log every HTTP request/response (method, URL, timing) to find where a fetch is slow or stuck",
    )
    args = parser.parse_args()

    # Reconstructed as "python digest/main.py ..." rather than sys.argv[0] so the
    # email footer never leaks the local machine's absolute interpreter/script path.
    command_line = "python digest/main.py" + ((" " + shlex.join(sys.argv[1:])) if sys.argv[1:] else "")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.verbose:
        # http.client logs the raw request line and response status as they happen,
        # which is what actually shows which request a hang is stuck in -- urllib3's
        # own debug logging only logs after a request completes.
        import http.client
        http.client.HTTPConnection.debuglevel = 1
        logging.getLogger("urllib3").setLevel(logging.DEBUG)

    # Load config.yaml from the same directory as main.py so it works regardless of CWD.
    # This ensures Task Scheduler can invoke `python path\to\main.py` without needing to
    # set the working directory separately.
    config_path = Path(__file__).parent / "config.yaml"
    config = load_config(config_path)
    config.atlassian = resolve_atlassian_config(config.atlassian)

    data_dir = config.data_dir
    state_file = data_dir / "state.json"
    cache_file = data_dir / "token_cache.bin"

    # --setup-auth: authenticate then exit
    if args.setup_auth:
        if not config.m365.enabled:
            print("M365 is disabled in config (m365.enabled: false). Nothing to authenticate.")
            return
        get_token(config.m365.tenant_id, cache_file, client_id=config.m365.client_id)
        print("M365 authentication successful.")
        return

    # --setup-smtp-auth: store SMTP password in OS keyring then exit
    if args.setup_smtp_auth:
        if config.smtp is None:
            raise RuntimeError(
                "No smtp block configured. Add an smtp: block to config.yaml first."
            )
        password = getpass.getpass(f"SMTP password for {config.smtp.username}: ")
        keyring.set_password("digest-smtp", config.smtp.username, password)
        print("SMTP authentication stored successfully.")
        return

    apply_mode = args.page_watch_apply is not None
    spec_mode = (args.spec_monitor or bool(args.create_ticket) or bool(args.update_spec) or args.page_watch
                 or apply_mode)
    if sum([bool(args.spec_monitor), bool(args.create_ticket), bool(args.update_spec), args.page_watch,
            apply_mode]) > 1:
        parser.error("--spec-monitor, --create-ticket, --update-spec, --page-watch and --page-watch-apply "
                     "are mutually exclusive")
    if apply_mode and (args.publish_page or args.days is not None or args.week is not None):
        parser.error("--page-watch-apply cannot be combined with --publish-page, --days or --week")
    if spec_mode and args.mgmt_summary:
        parser.error("the spec monitor modes, --page-watch and --mgmt-summary are mutually exclusive")
    if args.spec and not args.spec_monitor:
        parser.error("--spec requires --spec-monitor")
    if args.publish_page and not (args.spec_monitor or args.page_watch):
        parser.error("--publish-page requires --spec-monitor or --page-watch")
    if args.days is not None and not args.page_watch:
        parser.error("--days requires --page-watch")
    if args.week is not None and not args.page_watch:
        parser.error("--week requires --page-watch")
    if args.week is not None and args.days is not None:
        parser.error("--week and --days are mutually exclusive")
    if args.check_references and not args.spec_monitor:
        parser.error("--check-references requires --spec-monitor")
    if args.draft and not args.check_references:
        parser.error("--draft requires --check-references")
    if args.link_depth is not None and not args.check_references:
        parser.error("--link-depth requires --check-references")
    if args.check_references and args.all_states:
        parser.error("--all-states has no effect with --check-references (every spec is always checked)")
    if args.all_states and not (args.spec_monitor or args.update_spec):
        parser.error("--all-states requires --spec-monitor or --update-spec")

    with process_lock(data_dir):
        annotate_config(config_path, config)
        try:
            anonymizer.setup(config, get_auth_header(config.atlassian))
        except anonymizer.DirectoryError as exc:
            raise RuntimeError(
                f"Anonymization is enabled but the user directory could not be loaded: {exc}. "
                "Nothing was sent to an LLM. Fix the Atlassian access, or set anonymize.on_directory_failure: continue "
                "to run with reduced anonymization."
            ) from exc
        if spec_mode:
            from digest.spec_monitor.cli import dispatch
            dispatch(args, config, cache_file, command_line)
        elif args.mgmt_summary:
            _run_mgmt_summary(args, config, cache_file, command_line)
        else:
            # Bounded: the scheduled task is killed after an hour without any error shown, so an
            # endless wait on a dead LLM endpoint would end as a silent non-run.
            for attempt in range(1, _MAX_ENDPOINT_ATTEMPTS + 1):
                try:
                    _run(args, config, state_file, cache_file, command_line)
                    break
                except LLMEndpointError as exc:
                    if attempt == _MAX_ENDPOINT_ATTEMPTS:
                        raise RuntimeError(
                            f"{exc} -- gave up after {attempt} attempts; no digest was sent and state was not updated"
                        ) from exc
                    log.warning("%s -- waiting 10 min before retry (%d/%d)", exc, attempt, _MAX_ENDPOINT_ATTEMPTS)
                    time.sleep(600)


def _run_mgmt_summary(args, config, cache_file: Path, command_line: str) -> None:
    mgmt_projects = [p for p in config.atlassian.projects if p.mgmt_summary]
    if not mgmt_projects:
        raise RuntimeError(
            "No project in atlassian.projects has a mgmt_summary block configured. "
            "Add one to at least one project to use --mgmt-summary."
        )

    # Validate mutually exclusive time options
    sprint_specs = parse_sprint_specs(args.sprint) if args.sprint else []
    has_sprint = bool(sprint_specs)
    has_range = bool(args.from_date or args.to_date)
    has_since = bool(args.since)
    if sum([has_sprint, has_range, has_since]) > 1:
        raise ValueError("--sprint, --since, and --from/--to are mutually exclusive")
    if not has_sprint and not has_range and not has_since:
        raise ValueError(
            "Management summary requires a time range. "
            "Use --sprint 'Sprint Name', --since 7d, or --from/--to."
        )

    if has_sprint:
        missing_board = [p.name for p in mgmt_projects if p.mgmt_summary.jira_board_id is None]
        if missing_board:
            raise ValueError(
                "--sprint requires mgmt_summary.jira_board_id set on every enabled project. "
                f"Missing on: {', '.join(missing_board)}"
            )

    atlassian_auth = get_auth_header(config.atlassian)
    needs_token = config.m365.enabled or (config.smtp and config.smtp.use_oauth2)
    if needs_token:
        m365_token: Optional[str] = get_token(
            config.m365.tenant_id, cache_file, client_id=config.m365.client_id
        )
    else:
        m365_token = None

    now_utc = datetime.now(timezone.utc)

    # --- Run-level label for subject/header (per-project sprint dates can differ,
    # so this is a description of the run, not a single resolved date span) ---
    if has_sprint:
        run_label = ", ".join(sprint_specs)
    elif has_since:
        run_label = f"{parse_since(args.since).strftime('%Y-%m-%d')} - {now_utc.strftime('%Y-%m-%d')}"
    else:
        since_preview = parse_since(args.from_date)
        until_preview = parse_since(args.to_date) if args.to_date else now_utc
        run_label = f"{since_preview.strftime('%Y-%m-%d')} - {until_preview.strftime('%Y-%m-%d')}"

    _tz_label = now_utc.astimezone().strftime('%z')
    _tz_fmt = f"{_tz_label[:3]}:{_tz_label[3:]}" if len(_tz_label) == 5 else _tz_label
    time_range = f"{run_label} ({_tz_fmt})"
    subject = f"[Team Summary] {run_label}"
    if args.assume_done:
        subject += " (as-if done)"

    print(f"Projects: {', '.join(p.name for p in mgmt_projects)}")
    if args.assume_done:
        print("  assume-done: in-progress tickets treated as completed")
    print()

    sections: List[MgmtSection] = []
    notices: List[str] = []
    excluded_info: List[str] = []
    problems.clear()

    for project in mgmt_projects:
        print(f"=== {project.name} ===")
        pconf = config.atlassian.for_project(project)

        # --- Resolve this project's own time range ---
        if has_sprint:
            print(f"  Looking up sprint(s) {', '.join(sprint_specs)} on board {project.mgmt_summary.jira_board_id}...")
            sprint_ids, since, until, sprint_names = fetch_sprints(
                pconf, atlassian_auth, project.mgmt_summary.jira_board_id, sprint_specs
            )
            sprint_label = ", ".join(sprint_names)
            label = f"{sprint_label} ({since.date()} - {until.date()})"
            print(f"    Sprint(s) found: {label}")
        else:
            sprint_ids = None
            if has_since:
                since = parse_since(args.since)
                until = now_utc
            else:
                since = parse_since(args.from_date)
                until = parse_since(args.to_date) if args.to_date else now_utc
            label = f"{since.strftime('%Y-%m-%d')} - {until.strftime('%Y-%m-%d')}"

        # --- Fetch Jira team tickets ---
        mgmt_cfg = resolve_project_mgmt_config(project, config.mgmt_summary)
        jira_items, team_account_ids = fetch_team_tickets(
            pconf, atlassian_auth, mgmt_cfg, since, until, sprint_ids=sprint_ids,
            combine_subtasks=args.combine_subtasks,
        )
        anonymizer.note_items(jira_items)
        done_n = sum(1 for i in jira_items if i.kind == "ticket_done")
        wip_n  = sum(1 for i in jira_items if i.kind == "ticket_wip")
        todo_n = sum(1 for i in jira_items if i.kind == "ticket_todo")
        print(f"  {len(jira_items)} ticket(s)  ({done_n} done, {wip_n} in-progress, {todo_n} todo)")
        print(f"  {len(team_account_ids)} unique team member(s)")

        # --- Fetch Confluence team pages ---
        try:
            confluence_items = fetch_team_pages(
                pconf, atlassian_auth, mgmt_cfg, since, until, team_account_ids
            )
            print(f"  {len(confluence_items)} page(s) with team changes")
        except Exception as exc:
            msg = f"{project.name}: Confluence fetch failed ({exc.__class__.__name__}: {exc}); pages are missing from the summary"
            print(f"  WARNING: {msg}")
            notices.append(msg)
            confluence_items = []
        anonymizer.note_items(confluence_items)
        notices.extend(f"{project.name}: {m}" for m in problems.take("mgmt-confluence")[0])
        excluded_info.extend(f"{project.name}: {m}" for m in problems.take(EXCLUDED_SCOPE)[0])

        # Reuse the personal digest's per-item LLM summarization so each page (including
        # brand-new ones, diffed against an empty baseline) gets the same 1-2 sentence
        # summary and cosmetic-only changes are skipped the same way.
        if confluence_items:
            confluence_items = summarize_items(
                confluence_items, heavy_llm(config.llm), notices=notices, language=config.language
            )
            print(f"  {len(confluence_items)} page(s) summarized")

        if not jira_items and not confluence_items:
            print(f"  Nothing found for {project.name} in this time range.")
            print()
            continue

        print(f"  Synthesizing narrative for {project.name}...")
        t_syn_start = time.monotonic()
        narrative = synthesize_mgmt_summary(
            jira_items,
            confluence_items,
            heavy_llm(config.llm),
            label=label,
            assume_done=args.assume_done,
            language=config.language,
            short=args.short,
        )
        print(f"    Done ({time.monotonic() - t_syn_start:.1f}s)")
        print()

        sections.append(MgmtSection(
            name=project.name,
            label=label,
            narrative=narrative,
            jira_items=jira_items,
            confluence_items=confluence_items,
            ticket_queries=build_ticket_queries(jira_items, pconf.url, assume_done=args.assume_done),
        ))

    if not sections:
        all_notices = notices + anonymizer.take_notices()
        _print_notices(all_notices)
        _print_info(excluded_info)
        if notices:
            raise RuntimeError("Nothing found and errors occurred:\n  - " + "\n  - ".join(all_notices))
        print("Nothing found for the given time range.")
        return

    notices.extend(anonymizer.take_notices())

    # --- Deliver: one email with one section per project that had content ---
    recipient = config.mgmt_summary.recipient or config.email.recipient
    if not recipient:
        raise RuntimeError(
            "email.recipient (or mgmt_summary.recipient) must be set in config.yaml"
        )

    if config.smtp:
        if not args.dry_run:
            print(f"Sending via SMTP to {recipient}...")
        sent = send_mgmt_summary_via_smtp(
            sections,
            subject, config.email, config.smtp, recipient,
            dry_run=args.dry_run, time_range=time_range, notices=notices, info=excluded_info,
            m365_token=m365_token, command_line=command_line,
        )
    elif sys.platform == "win32":
        if not args.dry_run:
            print(f"Sending via Outlook COM to {recipient}...")
        sent = send_mgmt_summary_via_com(
            sections,
            subject, config.email, recipient,
            dry_run=args.dry_run, time_range=time_range, notices=notices, info=excluded_info,
            command_line=command_line,
        )
    else:
        raise RuntimeError(
            "No smtp block configured and COM is Windows-only. "
            "Add an smtp: block to config.yaml and run --setup-smtp-auth."
        )

    _print_notices(notices)
    _print_info(excluded_info)
    if not sent:
        raise RuntimeError("Management summary could not be delivered (see the 'Failed to send' error above).")


def _run(args, config, state_file: Path, cache_file: Path, command_line: str) -> None:
    problems.clear()  # a retry after LLMEndpointError must not inherit the previous attempt's problems
    anonymizer.reset_reported()
    notices: List[str] = []
    state = load_state(state_file)
    notices.extend(problems.take("state")[0])

    # Authenticate with both backends
    atlassian_auth = get_auth_header(config.atlassian)
    needs_token = config.m365.enabled or (config.smtp and config.smtp.use_oauth2)
    if needs_token:
        m365_token: Optional[str] = get_token(
            config.m365.tenant_id, cache_file, client_id=config.m365.client_id
        )
    else:
        m365_token = None

    # Determine which sources to run
    _M365_SOURCES = {"teams", "outlook"}
    sources_to_run: List[str] = [args.source] if args.source else ALL_SOURCES
    if not config.m365.enabled:
        excluded = [s for s in sources_to_run if s in _M365_SOURCES]
        if excluded:
            log.info("M365 disabled -- skipping sources: %s", ", ".join(excluded))
        sources_to_run = [s for s in sources_to_run if s not in _M365_SOURCES]
    if not sources_to_run:
        print("No sources to fetch (all requested sources require M365 which is disabled).")
        return

    def _fetch_source(src: str) -> List[SourceItem]:
        since = parse_since(args.since) if args.since else get_last_run(state, src)
        if src == "jira":
            return jira.fetch(config.atlassian, atlassian_auth, since)
        elif src == "confluence":
            return confluence.fetch(config.atlassian, atlassian_auth, since)
        elif src == "teams":
            return teams.fetch(m365_token, since)
        elif src == "outlook":
            return outlook.fetch(m365_token, since)
        else:
            raise ValueError(f"Unknown source: {src!r}")

    # --- Print active time range ---
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone()  # system local timezone; used for all display
    if args.since:
        since_override = parse_since(args.since)
        range_start = since_override
        print(f"Range:  {since_override.strftime('%Y-%m-%d %H:%M')} -> {now_utc.strftime('%Y-%m-%d %H:%M')} UTC  (--since {args.since})")
    else:
        range_start = min(get_last_run(state, src) for src in sources_to_run)
        print(f"Range:  (per source, now = {now_utc.strftime('%Y-%m-%d %H:%M')} UTC)")
        for src in sources_to_run:
            since_src = get_last_run(state, src)
            since_str = since_src.strftime('%Y-%m-%d %H:%M') if since_src.year > 1970 else "never"
            print(f"  {src:<12} since {since_str}")

    _tz_label = now_local.strftime('%z')  # e.g. '+0200'
    _tz_fmt = f"{_tz_label[:3]}:{_tz_label[3:]}" if len(_tz_label) == 5 else _tz_label
    if range_start.year > 1970:
        _start_local = range_start.astimezone()
        time_range = f"{_start_local.strftime('%Y-%m-%d %H:%M')} -> {now_local.strftime('%Y-%m-%d %H:%M')} ({_tz_fmt})"
    else:
        time_range = f"All time -> {now_local.strftime('%Y-%m-%d %H:%M')} ({_tz_fmt})"
    print()

    # --- Fetch ---
    print("Fetching...")
    all_items: List[SourceItem] = []
    fetched_sources: List[str] = []
    t_fetch_start = time.monotonic()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        future_to_src = {
            executor.submit(_fetch_source, src): src for src in sources_to_run
        }
        for future in concurrent.futures.as_completed(future_to_src):
            src = future_to_src[future]
            try:
                items = future.result()
            except Exception as exc:
                log.warning("Failed to fetch %s: %s", src, exc)
                notices.append(f"Could not fetch {src}: {exc.__class__.__name__}: {exc}")
                notices.extend(problems.take(src)[0])
                print(f"  {src:<12} FAILED")
                continue
            src_notices, lossy = problems.take(src)
            notices.extend(src_notices)
            all_items.extend(items)
            if lossy:
                # Part of this source's window is missing; keep its last-run timestamp so the
                # next run covers the same window again instead of losing that data for good.
                notices.append(f"{src}: result is incomplete, last-run time not advanced -- the next run retries this window")
                print(f"  {src:<12} {len(items):>3} item(s)  (INCOMPLETE)")
            else:
                print(f"  {src:<12} {len(items):>3} item(s)")
                fetched_sources.append(src)

    t_fetch_end = time.monotonic()
    excluded_info = problems.take(EXCLUDED_SCOPE)[0]

    if not all_items:
        _print_info(excluded_info)
        if notices:
            # Nothing to mail, but silently exiting 0 would hide that the run was broken.
            _print_notices(notices)
            raise RuntimeError(
                "No items fetched and errors occurred, so 'nothing new' cannot be trusted:\n  - "
                + "\n  - ".join(notices)
            )
        print(f"Nothing new since last run. ({t_fetch_end - t_fetch_start:.1f}s)")
        return

    # --- Summarize ---
    print()
    t_sum_start = time.monotonic()
    model_stats: dict = {}
    anonymizer.note_items(all_items)
    summarized: List[SummarizedItem] = summarize_items(all_items, config.llm, notices=notices, language=config.language, model_stats=model_stats)
    anonymize_notices = anonymizer.take_notices()
    if summarized:
        notices.extend(anonymize_notices)
    t_sum_end = time.monotonic()

    # --- Deliver ---
    print()
    t_del_start = time.monotonic()

    timing = {
        "t_fetch": t_fetch_end - t_fetch_start,
        "t_sum": t_sum_end - t_sum_start,
        "n_fetched": len(all_items),
        "n_summarized": len(summarized),
        "model_stats": model_stats,
    }

    recipient = config.email.recipient
    if not recipient:
        raise RuntimeError("email.recipient must be set in config.yaml")

    if config.smtp:
        if not args.dry_run:
            print(f"Sending via SMTP to {recipient}...")
        sent = send_via_smtp(
            summarized,
            config.email,
            config.smtp,
            recipient,
            dry_run=args.dry_run,
            now=now_local,
            notices=notices,
            info=excluded_info,
            time_range=time_range,
            timing=timing,
            m365_token=m365_token,
            command_line=command_line,
            project_order=[p.name for p in config.atlassian.projects],
        )
    elif sys.platform == "win32":
        if not args.dry_run:
            print(f"Sending via Outlook COM to {recipient}...")
        sent = send_via_com(
            summarized,
            config.email,
            recipient,
            dry_run=args.dry_run,
            now=now_local,
            notices=notices,
            info=excluded_info,
            time_range=time_range,
            timing=timing,
            command_line=command_line,
            project_order=[p.name for p in config.atlassian.projects],
        )
    else:
        raise RuntimeError(
            "No smtp block configured and COM is Windows-only. "
            "Add an smtp: block to config.yaml and run --setup-smtp-auth."
        )

    t_del_end = time.monotonic()

    if not sent:
        _print_notices(notices)
        if summarized:
            raise RuntimeError(
                "Digest could not be delivered (see the 'Failed to send' error above); "
                "state was not updated, so the next run covers the same items again."
            )
        if notices:
            raise RuntimeError("Nothing could be reported and errors occurred:\n  - "
                               + "\n  - ".join(notices + anonymize_notices))
        _print_notices(anonymize_notices)
        _print_info(excluded_info)
        print("Nothing to report after summarizing (all changes were cosmetic).")
        return

    # Update state only on real sends. Note: send_digest returns True even on dry-run,
    # so the `not args.dry_run` guard is what prevents state update in that case.
    if not args.dry_run:
        now = datetime.now(timezone.utc)
        new_state: Dict[str, datetime] = dict(state)
        for src in fetched_sources:
            new_state[src] = now
        save_state(state_file, new_state)

    _print_timing(
        t_fetch_end - t_fetch_start,
        t_sum_end - t_sum_start,
        t_del_end - t_del_start,
        len(all_items),
        len(summarized),
    )
    _print_model_stats(model_stats)
    _print_notices(notices)
    _print_info(excluded_info)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log.exception("Fatal error: %s", exc)
        input("\nPress Enter to exit...")
        sys.exit(1)
