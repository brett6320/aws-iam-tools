#!/usr/bin/env python3
"""Correlate IAM Identity Center permission sets with the groups assigned to them.

Output: Excel (.xlsx) and a self-contained HTML page (filter, sort, CSV/XLSX export), same columns in each:
    A  Groups               comma-separated group display names
    B  (blank)
    C  PermissionSetName
    D  PermissionSetId      the ps-xxxxxxxxxxxxxxxx suffix of the permission set ARN

Files are written to <output-dir>/<YYYY-MM-DD>/<account>/ps_group_map_<account-id>_<YYYYMMDDTHHMMSSZ>_<random>.<ext>
(UTC date, account the credentials run in) and are never overwritten.

Read-only: makes no changes, so there is no --execute flag.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import truststore

truststore.inject_into_ssl()

import boto3  # noqa: E402
from botocore.config import Config  # noqa: E402
from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from openpyxl import Workbook  # noqa: E402
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402

ACCESS_DENIED = {"AccessDeniedException", "AccessDenied"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stderr,
)
log = logging.getLogger("ps_group_map")

HERE = Path(__file__).resolve().parent
HEADER = ["Groups", "", "PermissionSetName", "PermissionSetId"]
DEFAULT_OUTPUT_DIR = "./output"
ACCOUNT_ID_RE = re.compile(r"\d{12}")
ACCOUNT_ALIAS_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")  # AWS account alias: 3-63 chars, lowercase, digits, hyphen


@dataclass
class PermissionSetRow:
    permission_set_name: str
    permission_set_id: str
    permission_set_arn: str
    groups: list[str] = field(default_factory=list)
    incomplete: bool = False  # True if some accounts could not be read (access denied)

    def row(self, sep: str) -> list[str]:
        return [sep.join(self.groups), "", self.permission_set_name, self.permission_set_id]


def get_session(profile: str | None, region: str) -> boto3.Session:
    return boto3.Session(profile_name=profile, region_name=region)


def get_client(service: str, session: boto3.Session):
    config = Config(retries={"max_attempts": 10, "mode": "adaptive"})
    return session.client(service, config=config)


def get_account_id(session: boto3.Session) -> str:
    """Account the credentials belong to (sts:GetCallerIdentity needs no IAM permission)."""
    account = get_client("sts", session).get_caller_identity()["Account"]
    if not ACCOUNT_ID_RE.fullmatch(account):
        raise SystemExit(f"Unexpected account ID from STS: {account!r}")
    return account


def account_folder(account_id: str, alias: str | None) -> str:
    """12-digit account ID, with '-<alias>' appended only when the alias is filesystem-safe."""
    if alias:
        if ACCOUNT_ALIAS_RE.fullmatch(alias):
            return f"{account_id}-{alias}"
        log.warning("Ignoring account alias %r: not a valid AWS alias (3-63 chars of a-z, 0-9, '-')", alias)
    return account_id


def output_paths(
    output_dir: str, account_id: str, alias: str | None, now: datetime, extensions: list[str]
) -> dict[str, Path]:
    """<output_dir>/<YYYY-MM-DD>/<account>/ps_group_map_<account_id>_<YYYYMMDDTHHMMSSZ>_<random>.<ext>

    `now` must be UTC. One stem is shared by all extensions and none of the paths exists yet.
    """
    folder = Path(output_dir) / now.strftime("%Y-%m-%d") / account_folder(account_id, alias)
    while True:
        stem = f"ps_group_map_{account_id}_{now.strftime('%Y%m%dT%H%M%SZ')}_{secrets.token_hex(3)}"
        paths = {ext: folder / f"{stem}.{ext}" for ext in extensions}
        if not any(p.exists() for p in paths.values()):
            return paths


def resolve_instance(sso, instance_arn: str | None) -> tuple[str, str]:
    """Return (InstanceArn, IdentityStoreId). Picks the only instance if not specified."""
    instances = [
        i
        for p in sso.get_paginator("list_instances").paginate()
        for i in p["Instances"]
        if i.get("Status", "ACTIVE") == "ACTIVE"
    ]
    if not instances:
        raise SystemExit("No IAM Identity Center instance found. Check --region (must be the IdC home region).")
    if instance_arn:
        for i in instances:
            if i["InstanceArn"] == instance_arn:
                return i["InstanceArn"], i["IdentityStoreId"]
        raise SystemExit(f"Instance {instance_arn} not found in this account/region.")
    if len(instances) > 1:
        arns = ", ".join(i["InstanceArn"] for i in instances)
        raise SystemExit(f"Multiple instances found; pass --instance-arn. Found: {arns}")
    return instances[0]["InstanceArn"], instances[0]["IdentityStoreId"]


def list_permission_sets(sso, instance_arn: str) -> Iterator[str]:
    for page in sso.get_paginator("list_permission_sets").paginate(InstanceArn=instance_arn):
        yield from page["PermissionSets"]


def list_provisioned_accounts(sso, instance_arn: str, ps_arn: str) -> Iterator[str]:
    paginator = sso.get_paginator("list_accounts_for_provisioned_permission_set")
    for page in paginator.paginate(InstanceArn=instance_arn, PermissionSetArn=ps_arn):
        yield from page["AccountIds"]


def list_group_principals(sso, instance_arn: str, account_id: str, ps_arn: str) -> Iterator[str]:
    paginator = sso.get_paginator("list_account_assignments")
    for page in paginator.paginate(InstanceArn=instance_arn, AccountId=account_id, PermissionSetArn=ps_arn):
        for a in page["AccountAssignments"]:
            if a["PrincipalType"] == "GROUP":
                yield a["PrincipalId"]


class GroupNameCache:
    def __init__(self, idstore, identity_store_id: str):
        self._idstore = idstore
        self._store_id = identity_store_id
        self._cache: dict[str, str] = {}

    def name(self, group_id: str) -> str:
        if group_id not in self._cache:
            try:
                resp = self._idstore.describe_group(IdentityStoreId=self._store_id, GroupId=group_id)
                self._cache[group_id] = resp.get("DisplayName") or group_id
            except ClientError as e:
                if e.response["Error"]["Code"] == "ResourceNotFoundException":
                    log.warning("Group %s not found in identity store (deleted?); using ID", group_id)
                    self._cache[group_id] = group_id
                else:
                    raise
        return self._cache[group_id]


def build_rows(session: boto3.Session, instance_arn: str | None) -> tuple[str, list[PermissionSetRow]]:
    sso = get_client("sso-admin", session)
    idstore = get_client("identitystore", session)

    instance_arn, store_id = resolve_instance(sso, instance_arn)
    log.info("Instance %s (identity store %s)", instance_arn, store_id)
    groups = GroupNameCache(idstore, store_id)

    rows: list[PermissionSetRow] = []
    ps_arns = list(list_permission_sets(sso, instance_arn))
    log.info("Found %d permission sets", len(ps_arns))

    for n, ps_arn in enumerate(ps_arns, 1):
        ps = sso.describe_permission_set(InstanceArn=instance_arn, PermissionSetArn=ps_arn)["PermissionSet"]
        name = ps["Name"]
        log.info("[%d/%d] %s", n, len(ps_arns), name)

        group_ids: set[str] = set()
        incomplete = False
        try:
            account_ids = list(list_provisioned_accounts(sso, instance_arn, ps_arn))
        except ClientError as e:
            if e.response["Error"]["Code"] not in ACCESS_DENIED:
                raise
            log.warning("Access denied listing accounts for %s; groups column will be incomplete", name)
            account_ids, incomplete = [], True
        for account_id in account_ids:
            log.debug("  account %s", account_id)
            try:
                group_ids.update(list_group_principals(sso, instance_arn, account_id, ps_arn))
            except ClientError as e:
                if e.response["Error"]["Code"] not in ACCESS_DENIED:
                    raise
                log.warning("Access denied on account %s for %s; skipping that account", account_id, name)
                incomplete = True

        rows.append(
            PermissionSetRow(
                permission_set_name=name,
                permission_set_id=ps_arn.rsplit("/", 1)[-1],
                permission_set_arn=ps_arn,
                groups=sorted({groups.name(g) for g in group_ids}, key=str.lower),
                incomplete=incomplete,
            )
        )

    rows.sort(key=lambda r: r.permission_set_name.lower())
    return instance_arn, rows


def write_xlsx(path: str | Path, rows: list[PermissionSetRow], sep: str, header: bool) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "PermissionSets"
    if header:
        ws.append(HEADER)
        fill = PatternFill("solid", fgColor="DDDDDD")
        for cell in ws[1]:
            cell.font = Font(bold=True)
            cell.fill = fill
        ws.freeze_panes = "A2"
    for r in rows:
        ws.append([ILLEGAL_CHARACTERS_RE.sub("", v) for v in r.row(sep)])
        for cell in ws[ws.max_row]:
            # Names come from the IdP and may start with "=": force text so they never become formulas.
            if isinstance(cell.value, str) and cell.value:
                cell.data_type = "s"
    for cell in ws["A"]:
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions["A"].width = 60
    ws.column_dimensions["B"].width = 4
    ws.column_dimensions["C"].width = max([len(r.permission_set_name) for r in rows] + [20]) + 2
    ws.column_dimensions["D"].width = 22
    if header and rows:
        ws.auto_filter.ref = f"A1:D{len(rows) + 1}"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "xb") as f:  # exclusive create: never overwrite an existing file
        wb.save(f)


def _embed_json(obj) -> str:
    """JSON safe to inline in a <script> block (no raw <, >, & or line separators)."""
    text = json.dumps(obj, ensure_ascii=False)
    for ch, esc in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(ch, esc)
    return text


def render_html(rows: list[PermissionSetRow], sep: str, header: bool, instance_label: str) -> str:
    """Self-contained page (inline CSS/JS, no network): filter, sort, export CSV/XLSX of the current view."""
    template = (HERE / "report_template.html").read_text(encoding="utf-8")
    script = (HERE / "report.js").read_text(encoding="utf-8")
    data = {
        "header": HEADER,
        "rows": [r.row(sep) for r in rows],
        "sep": sep,  # display-only: the page wraps column A between groups
        "exportHeader": header,  # column labels stay visible for sort/filter; --no-header only drops them from exports
        "meta": {"instance": instance_label, "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")},
    }
    # Data is substituted last so its content is never re-scanned for placeholders.
    return template.replace("/*REPORT_JS*/", script, 1).replace("/*REPORT_DATA*/null", _embed_json(data), 1)


def write_html(path: str | Path, rows: list[PermissionSetRow], sep: str, header: bool, instance_label: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "x", encoding="utf-8") as f:  # exclusive create: never overwrite an existing file
        f.write(render_html(rows, sep, header, instance_label))


def main() -> None:
    load_dotenv()
    # An empty AWS_PROFILE (e.g. "AWS_PROFILE=" in .env) makes botocore look for a profile named "".
    if os.environ.get("AWS_PROFILE") == "":
        del os.environ["AWS_PROFILE"]

    parser = argparse.ArgumentParser(
        description="Map IAM Identity Center permission sets to assigned groups (xlsx/html: Groups, blank, PS name, PS id)."
    )
    parser.add_argument("--profile", default=os.getenv("AWS_PROFILE"), help="AWS profile name")
    parser.add_argument(
        "--region", default=os.getenv("AWS_REGION", "us-east-1"), help="Identity Center home region"
    )
    parser.add_argument("--instance-arn", default=os.getenv("IDC_INSTANCE_ARN"), help="IdC instance ARN (auto if one)")
    parser.add_argument(
        "--output-dir",
        default=os.getenv("PSMAP_OUTPUT_DIR") or DEFAULT_OUTPUT_DIR,
        help=(
            "Base output directory (default: %(default)s). Files go to "
            "<output-dir>/<YYYY-MM-DD>/<account>/ps_group_map_<account-id>_<YYYYMMDDTHHMMSSZ>_<random>.xlsx|.html "
            "(UTC date; <account> is the 12-digit account ID, plus -<alias> if --account-alias is given). "
            "Files are never overwritten."
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        default=os.getenv("PSMAP_OUTPUT") or None,
        help="Deprecated alias for --output-dir (was a file-name prefix; now a directory)",
    )
    parser.add_argument(
        "--account-alias",
        default=os.getenv("PSMAP_ACCOUNT_ALIAS") or None,
        help="Account alias to append to the account folder name (<id>-<alias>); ignored with a warning if not "
        "filesystem-safe. Not looked up automatically: that would need iam:ListAccountAliases.",
    )
    parser.add_argument("--no-xlsx", action="store_true", help="Skip Excel output")
    parser.add_argument("--no-html", action="store_true", help="Skip HTML output")
    parser.add_argument(
        "--separator", default=os.getenv("PSMAP_SEPARATOR") or ", ", help='Group separator (default ", ")'
    )
    parser.add_argument("--no-header", action="store_true", help="Omit header row")
    parser.add_argument("--assigned-only", action="store_true", help="Skip permission sets with no group assignments")
    parser.add_argument("--json", action="store_true", help="Also print JSON to stdout")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-q", "--quiet", action="store_true")
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    elif args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    if args.no_xlsx and args.no_html and not args.json:
        parser.error("--no-xlsx and --no-html together leave nothing to output (add --json)")

    output_dir = args.output_dir
    if args.output:
        log.warning("-o/--output is deprecated and now names a directory; use --output-dir")
        output_dir = args.output
    run_time = datetime.now(timezone.utc)
    extensions = [ext for ext, skip in (("xlsx", args.no_xlsx), ("html", args.no_html)) if not skip]

    log.debug("Using profile=%s region=%s", args.profile or "default", args.region)
    try:
        session = get_session(args.profile or None, args.region)
        paths = {}
        if extensions:
            paths = output_paths(output_dir, get_account_id(session), args.account_alias, run_time, extensions)
        instance_arn, rows = build_rows(session, args.instance_arn)
    except ClientError as e:
        log.error("AWS error %s: %s", e.response["Error"]["Code"], e.response["Error"]["Message"])
        sys.exit(1)
    except BotoCoreError as e:
        # NoCredentialsError, ProfileNotFound, expired SSO token, etc.
        log.error("AWS credential/config error: %s", e)
        sys.exit(1)

    if args.assigned_only:
        rows = [r for r in rows if r.groups]

    header = not args.no_header
    if "xlsx" in paths:
        write_xlsx(paths["xlsx"], rows, args.separator, header)
    if "html" in paths:
        write_html(paths["html"], rows, args.separator, header, instance_arn)
    if args.json:
        json.dump([asdict(r) for r in rows], sys.stdout, indent=2)
        sys.stdout.write("\n")

    incomplete = [r.permission_set_name for r in rows if r.incomplete]
    if incomplete:
        log.warning("Groups may be incomplete (access denied) for: %s", ", ".join(incomplete))
    log.info("%d permission sets mapped", len(rows))
    # stderr, not stdout, so `--json > map.json` stays clean; printed even with -q.
    for path in paths.values():
        print(f"Wrote {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
