#!/usr/bin/env python3
"""Correlate IAM Identity Center permission sets with the groups assigned to them.

Output: Excel (.xlsx) and HTML, same columns in each:
    A  Groups               comma-separated group display names
    B  (blank)
    C  PermissionSetName
    D  PermissionSetId      the ps-xxxxxxxxxxxxxxxx suffix of the permission set ARN

Read-only: makes no changes, so there is no --execute flag.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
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

HEADER = ["Groups", "", "PermissionSetName", "PermissionSetId"]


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


def write_xlsx(path: str, rows: list[PermissionSetRow], sep: str, header: bool) -> None:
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
    wb.save(path)
    log.info("Wrote %s", path)


def write_html(path: str, rows: list[PermissionSetRow], sep: str, header: bool, instance_label: str) -> None:
    esc = html.escape
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    thead = "<thead><tr>" + "".join(f"<th>{esc(h)}</th>" for h in HEADER) + "</tr></thead>" if header else ""
    body = "\n".join(
        "<tr>" + "".join(f"<td>{esc(v)}</td>" for v in r.row(sep)) + "</tr>" for r in rows
    )
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Identity Center: Permission Sets &rarr; Groups</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 2rem; color: #222; }}
  h1 {{ font-size: 1.3rem; margin-bottom: .2rem; }}
  p.meta {{ color: #666; margin-top: 0; font-size: .85rem; }}
  table {{ border-collapse: collapse; width: 100%; font-size: .9rem; }}
  th, td {{ border: 1px solid #ccc; padding: .35rem .6rem; text-align: left; vertical-align: top; }}
  th {{ background: #eee; position: sticky; top: 0; }}
  tr:nth-child(even) td {{ background: #fafafa; }}
  td:nth-child(2), th:nth-child(2) {{ width: 1.5rem; }}
  td:nth-child(4) {{ font-family: ui-monospace, monospace; white-space: nowrap; }}
</style>
</head>
<body>
<h1>Identity Center: Permission Sets &rarr; Groups</h1>
<p class="meta">{esc(instance_label)} &middot; {len(rows)} permission sets &middot; generated {generated}</p>
<table>
{thead}
<tbody>
{body}
</tbody>
</table>
</body>
</html>
"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    log.info("Wrote %s", path)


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
        "-o",
        "--output",
        default=os.getenv("PSMAP_OUTPUT") or "ps_group_map",
        help="Output path prefix; writes <prefix>.xlsx and <prefix>.html (default: ps_group_map)",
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

    log.debug("Using profile=%s region=%s", args.profile or "default", args.region)
    try:
        session = get_session(args.profile or None, args.region)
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
    if not args.no_xlsx:
        write_xlsx(f"{args.output}.xlsx", rows, args.separator, header)
    if not args.no_html:
        write_html(f"{args.output}.html", rows, args.separator, header, instance_arn)
    if args.json:
        json.dump([asdict(r) for r in rows], sys.stdout, indent=2)
        sys.stdout.write("\n")

    incomplete = [r.permission_set_name for r in rows if r.incomplete]
    if incomplete:
        log.warning("Groups may be incomplete (access denied) for: %s", ", ".join(incomplete))
    log.info("%d permission sets mapped", len(rows))


if __name__ == "__main__":
    main()
