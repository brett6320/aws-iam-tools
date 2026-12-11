#!/usr/bin/env python3
"""Temporarily remove policies from IAM roles, and put them back.

    remove   detach managed policies / delete inline policies (inline documents are backed up first)
    restore  re-attach managed policies / re-create inline policies from their backup files

Before changing a role, a full snapshot of it is written to disk: role metadata (path, trust
policy, description, max session, tags), permissions boundary (ARN + policy document), attached
managed policies (ARN + metadata + default version document), every inline policy document, and
instance profiles (with tags).
If the snapshot fails the role is left untouched.

Every run logs each action to stderr and appends it to an audit log file. After either
operation, the reciprocal command (the one that undoes it) is logged so it can be copied
and run later.

Dry-run by default: pass --execute (or --apply) to change anything.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import truststore

truststore.inject_into_ssl()

import boto3  # noqa: E402
from botocore.config import Config  # noqa: E402
from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

# All timestamps are UTC (ISO 8601, millisecond precision, "Z" suffix).
LOG_FORMAT = "%(asctime)s.%(msecs)03dZ %(levelname)-8s %(name)s%(ticket_tag)s — %(message)s"
# Ticket IDs land in log lines and file names: keep them to a safe, single-line character set.
TICKET_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:#/-]{0,63}")
DATE_FORMAT = "%Y-%m-%dT%H:%M:%S"
DEFAULT_LOG_DIR = "logs"
DEFAULT_BACKUP_DIR = "policy_backups"
BACKUP_FORMAT = "role_policy_toggle/inline-v1"
SNAPSHOT_FORMAT = "role_policy_toggle/role-snapshot-v1"
DEFAULT_SNAPSHOT_DIR = "role_snapshots"
DRY_RUN_BACKUP_PLACEHOLDER = "<backup-path-logged-by-execute-run>"
DRY_RUN_SNAPSHOT_PLACEHOLDER = "<snapshot-path-logged-by-execute-run>"

log = logging.getLogger("role_policy_toggle")


@dataclass
class RoleResult:
    """What happened (or would happen) to one role. Feeds the reciprocal command."""

    role: str
    managed_arns: list[str] = field(default_factory=list)  # changed (or would change) successfully
    inline_names: list[str] = field(default_factory=list)  # remove: deleted inline policy names
    backup_files: list[str] = field(default_factory=list)  # remove: backups written; restore: backups applied
    ticket: str | None = None  # optional change/incident ticket for this activity
    snapshot_file: str | None = None  # full pre-change state of the role (execute only)
    failures: int = 0
    skipped: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.managed_arns or self.inline_names or self.backup_files)


# --------------------------------------------------------------------------- setup


class TicketFilter(logging.Filter):
    """Adds ' [ticket=X]' (or '') to every record so each log line carries the ticket."""

    def __init__(self, ticket: str | None):
        super().__init__()
        self.tag = f" [ticket={ticket}]" if ticket else ""

    def filter(self, record: logging.LogRecord) -> bool:
        record.ticket_tag = self.tag
        return True


# ANSI colors for the console only; the audit file always stays plain text.
ANSI_RESET = "\033[0m"
LEVEL_COLORS = {
    logging.CRITICAL: "\033[1;37;41m",  # bold white on red
    logging.ERROR: "\033[1;31m",        # bold red
    logging.WARNING: "\033[33m",        # yellow
    logging.DEBUG: "\033[2m",           # dim
}
RECIPROCAL_COLOR = "\033[1;36m"         # bold cyan: the undo command is not a problem, but should stand out


class ColorFormatter(logging.Formatter):
    """Colors the whole line by level so errors stand out; [RECIPROCAL] lines get their own color."""

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        if isinstance(record.msg, str) and record.msg.startswith("[RECIPROCAL]"):
            color = RECIPROCAL_COLOR
        else:
            color = LEVEL_COLORS.get(record.levelno)
        return f"{color}{line}{ANSI_RESET}" if color else line


def _enable_windows_ansi() -> bool:
    """Turn on VT escape processing for the Windows console (Windows 10+). False if unavailable."""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-12)  # STD_ERROR_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        return False


def use_color(mode: str, stream=None) -> bool:
    """auto: color only on an interactive terminal, honouring NO_COLOR and TERM=dumb."""
    stream = stream or sys.stderr
    if mode == "never":
        return False
    if mode == "auto":
        if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
            return False
        if not (hasattr(stream, "isatty") and stream.isatty()):
            return False
    if sys.platform == "win32":
        return _enable_windows_ansi() or mode == "always"
    return True


def setup_logging(verbose: bool, quiet: bool, log_file: str | None, ticket: str | None = None,
                  color: bool = False) -> None:
    """Console honours -v/-q; the audit file always records INFO and above."""
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter(LOG_FORMAT, DATE_FORMAT)
    fmt.converter = time.gmtime  # UTC, matching the "Z" suffix

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO)
    if color:
        cfmt = ColorFormatter(LOG_FORMAT, DATE_FORMAT)
        cfmt.converter = time.gmtime
        console.setFormatter(cfmt)
    else:
        console.setFormatter(fmt)
    console.addFilter(TicketFilter(ticket))
    root.addHandler(console)

    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG if verbose else logging.INFO)
        fh.setFormatter(fmt)
        fh.addFilter(TicketFilter(ticket))
        root.addHandler(fh)

    # boto internals are noisy at DEBUG and add nothing to the audit trail
    for noisy in ("botocore", "boto3", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def run_stamp() -> str:
    """UTC, filename-safe, millisecond precision: 20261210T150405.123Z"""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y%m%dT%H%M%S") + f".{now.microsecond // 1000:03d}Z"


def get_session(profile: str | None, region: str) -> boto3.Session:
    return boto3.Session(profile_name=profile, region_name=region)


def get_client(service: str, session: boto3.Session):
    config = Config(retries={"max_attempts": 10, "mode": "adaptive"})
    return session.client(service, config=config)


def aws_error(e: ClientError) -> str:
    err = e.response.get("Error", {})
    return f"{err.get('Code', '?')}: {err.get('Message', '')}"


AWS_ERRORS = (ClientError, BotoCoreError)


def err_msg(e: BaseException) -> str:
    return aws_error(e) if isinstance(e, ClientError) else f"{type(e).__name__}: {e}"


def error_code(e: ClientError) -> str:
    return e.response.get("Error", {}).get("Code", "")


# --------------------------------------------------------------------------- IAM reads


def attached_managed(iam, role: str) -> dict[str, str]:
    """{PolicyArn: PolicyName} currently attached to the role."""
    out: dict[str, str] = {}
    for page in iam.get_paginator("list_attached_role_policies").paginate(RoleName=role):
        for p in page["AttachedPolicies"]:
            out[p["PolicyArn"]] = p["PolicyName"]
    log.debug("Role %s has %d attached managed policies", role, len(out))
    return out


def inline_names(iam, role: str) -> set[str]:
    out: set[str] = set()
    for page in iam.get_paginator("list_role_policies").paginate(RoleName=role):
        out.update(page["PolicyNames"])
    log.debug("Role %s has %d inline policies", role, len(out))
    return out


def resolve_managed_ref(ref: str, attached: dict[str, str]) -> str | None:
    """Accept a policy ARN or a policy name; return the attached ARN or None."""
    if ref.startswith("arn:"):
        return ref if ref in attached else None
    matches = [arn for arn, name in attached.items() if name == ref]
    if len(matches) > 1:  # same name under different paths/accounts
        raise ValueError(f"policy name {ref!r} is ambiguous; use the ARN: {', '.join(sorted(matches))}")
    return matches[0] if matches else None


# --------------------------------------------------------------------------- backups


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9+=,.@_-]", "_", s)


def backup_path(backup_dir: str, role: str, policy_name: str, stamp: str) -> Path:
    return Path(backup_dir).resolve() / f"{_safe(role)}__{_safe(policy_name)}__{stamp}.json"


def write_backup(path: Path, account: str, role: str, policy_name: str, document: dict | str,
                 ticket: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "format": BACKUP_FORMAT,
        "account": account,
        "role": role,
        "policy_name": policy_name,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "ticket": ticket,
        "document": document,
    }
    # "x": never overwrite an existing backup
    with open(path, "x", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def read_snapshot(path: str) -> dict:
    """Load a pre-remove role snapshot, used as proof of what was attached before removal."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != SNAPSHOT_FORMAT or not data.get("role"):
        raise ValueError(f"{path} is not a role_policy_toggle role snapshot")
    if data.get("taken_before") != "remove":
        raise ValueError(f"{path} was taken before a {data.get('taken_before')!r}, not a 'remove'; "
                         "only pre-remove snapshots prove a policy was removed")
    if not isinstance(data.get("attached_managed_policies"), list):
        raise ValueError(f"{path} has no attached_managed_policies list")
    return data


def read_backup(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != BACKUP_FORMAT or not data.get("role") or not data.get("policy_name"):
        raise ValueError(f"{path} is not a role_policy_toggle inline policy backup")
    if "document" not in data:
        raise ValueError(f"{path} has no policy document")
    return data


def snapshot_role(iam, role: str, account: str, snapshot_dir: str, stamp: str, op: str,
                  ticket: str | None = None) -> Path:
    """Write the role's full pre-change state to disk and return the path.

    Includes role metadata (trust policy, permissions boundary, tags, ...), attached managed
    policies, every inline policy with its document, and instance profiles.
    """
    # Role core: path, trust policy, description, max session, permissions boundary, tags, last used.
    # Any failure here aborts the snapshot (and therefore all changes to the role).
    role_info = iam.get_role(RoleName=role)["Role"]
    role_info["Tags"] = [  # get_role may truncate tags; list_role_tags is authoritative
        t for page in iam.get_paginator("list_role_tags").paginate(RoleName=role) for t in page["Tags"]
    ]
    attached = [
        {"PolicyArn": arn, "PolicyName": name, **managed_policy_detail(iam, arn)}
        for arn, name in sorted(attached_managed(iam, role).items())
    ]
    inline = {
        name: iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]
        for name in sorted(inline_names(iam, role))
    }

    boundary = None
    if role_info.get("PermissionsBoundary"):
        b_arn = role_info["PermissionsBoundary"]["PermissionsBoundaryArn"]
        boundary = {
            "PermissionsBoundaryArn": b_arn,
            "PermissionsBoundaryType": role_info["PermissionsBoundary"].get("PermissionsBoundaryType"),
            **managed_policy_detail(iam, b_arn),
        }

    profiles = []
    for page in iam.get_paginator("list_instance_profiles_for_role").paginate(RoleName=role):
        for p in page["InstanceProfiles"]:
            prof = {
                "InstanceProfileName": p["InstanceProfileName"],
                "InstanceProfileId": p.get("InstanceProfileId"),
                "Arn": p["Arn"],
                "Path": p.get("Path"),
                "CreateDate": p.get("CreateDate"),
                "Roles": [r["RoleName"] for r in p.get("Roles", [])],
            }
            try:
                prof["Tags"] = [
                    t
                    for tp in iam.get_paginator("list_instance_profile_tags").paginate(
                        InstanceProfileName=p["InstanceProfileName"])
                    for t in tp["Tags"]
                ]
            except ClientError as e:
                log.warning("Snapshot: cannot read tags of instance profile %s — %s",
                            p["InstanceProfileName"], aws_error(e))
                prof["TagsError"] = aws_error(e)
            profiles.append(prof)

    data = {
        "format": SNAPSHOT_FORMAT,
        "account": account,
        "role": role,
        "taken_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "taken_before": op,
        "ticket": ticket,
        "role_info": role_info,
        "permissions_boundary": boundary,
        "attached_managed_policies": attached,
        "inline_policies": inline,
        "instance_profiles": profiles,
    }
    path = Path(snapshot_dir).resolve() / f"{_safe(role)}__{stamp}__{op}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)  # default=str: CreateDate etc. are datetimes
        f.write("\n")
    log.info("[EXECUTE] Snapshot of role %s (%d managed, %d inline policies, boundary=%s, %d instance profiles) "
             "written to %s", role, len(attached), len(inline),
             boundary["PermissionsBoundaryArn"] if boundary else "none", len(profiles), path)
    return path


def managed_policy_detail(iam, arn: str) -> dict:
    """Policy metadata + default version document, so a customer-managed policy can be re-created.

    Failures are recorded in the snapshot rather than aborting it: the ARN alone is enough to
    re-attach an existing policy.
    """
    try:
        pol = iam.get_policy(PolicyArn=arn)["Policy"]
        ver = iam.get_policy_version(PolicyArn=arn, VersionId=pol["DefaultVersionId"])["PolicyVersion"]
        return {"Policy": pol, "DefaultVersionDocument": ver["Document"]}
    except ClientError as e:
        log.warning("Snapshot: cannot read policy %s — %s (ARN still recorded)", arn, aws_error(e))
        return {"PolicyDetailError": aws_error(e)}


def take_snapshot_or_fail(iam, res: RoleResult, account: str, snapshot_dir: str, stamp: str,
                          op: str, n_items: int, execute: bool) -> bool:
    """Snapshot before any change. Returns False (and records failures) if the role must be left alone."""
    if not execute:
        path = Path(snapshot_dir).resolve() / f"{_safe(res.role)}__{stamp}__{op}.json"
        log.info("[DRY-RUN] Would snapshot role %s (metadata, managed + inline policies) to %s", res.role, path)
        return True
    try:
        res.snapshot_file = str(snapshot_role(iam, res.role, account, snapshot_dir, stamp, op, res.ticket))
        return True
    except (*AWS_ERRORS, OSError) as e:
        msg = err_msg(e)
        # fail closed: no snapshot, no changes to this role
        log.error("[EXECUTE] FAILED snapshotting role %s; making no changes to it — %s", res.role, msg)
        res.failures += n_items
        return False


def document_text(doc: dict | str) -> str:
    return doc if isinstance(doc, str) else json.dumps(doc)


# --------------------------------------------------------------------------- operations


def remove_from_role(
    iam,
    res: RoleResult,
    managed_refs: list[str],
    inline_refs: list[str],
    execute: bool,
    backup_dir: str,
    account: str,
    stamp: str,
    snapshot_dir: str,
) -> RoleResult:
    tag = "[EXECUTE]" if execute else "[DRY-RUN]"
    role = res.role
    n_items = len(managed_refs) + len(inline_refs)

    try:
        attached = attached_managed(iam, role) if managed_refs else {}
        existing_inline = inline_names(iam, role) if inline_refs else set()
    except AWS_ERRORS as e:
        log.error("%s Cannot read role %s — %s", tag, role, err_msg(e))
        res.failures += n_items
        return res
    if not take_snapshot_or_fail(iam, res, account, snapshot_dir, stamp, "remove", n_items, execute):
        return res

    for ref in managed_refs:
        try:
            arn = resolve_managed_ref(ref, attached)
        except ValueError as e:
            log.error("%s role=%s %s", tag, role, e)
            res.failures += 1
            continue
        if arn is None:
            log.warning("%s SKIP role=%s managed policy %s is not attached", tag, role, ref)
            res.skipped += 1
            continue
        if arn in res.managed_arns:
            continue
        if not execute:
            log.info("%s Would detach managed policy %s from role %s", tag, arn, role)
            res.managed_arns.append(arn)
            continue
        log.info("%s Detaching managed policy %s from role %s", tag, arn, role)
        try:
            iam.detach_role_policy(RoleName=role, PolicyArn=arn)
        except AWS_ERRORS as e:
            log.error("%s FAILED detach %s from role %s — %s", tag, arn, role, err_msg(e))
            res.failures += 1
            continue
        log.info("%s Detached managed policy %s from role %s", tag, arn, role)
        res.managed_arns.append(arn)

    for name in dict.fromkeys(inline_refs):
        if name not in existing_inline:
            log.warning("%s SKIP role=%s inline policy %s does not exist", tag, role, name)
            res.skipped += 1
            continue
        path = backup_path(backup_dir, role, name, stamp)
        if not execute:
            log.info("%s Would back up inline policy %s of role %s to %s/<role>__<policy>__<stamp>.json, "
                     "then delete it", tag, name, role, path.parent)
            res.inline_names.append(name)
            res.backup_files.append(DRY_RUN_BACKUP_PLACEHOLDER)
            continue
        try:
            doc = iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]
            write_backup(path, account, role, name, doc, res.ticket)
        except (*AWS_ERRORS, OSError) as e:
            msg = err_msg(e)
            # fail closed: no backup, no delete
            log.error("%s FAILED backing up inline policy %s of role %s; not deleting — %s", tag, name, role, msg)
            res.failures += 1
            continue
        log.info("%s Backed up inline policy %s of role %s to %s", tag, name, role, path)
        log.info("%s Deleting inline policy %s from role %s", tag, name, role)
        try:
            iam.delete_role_policy(RoleName=role, PolicyName=name)
        except AWS_ERRORS as e:
            log.error("%s FAILED delete inline policy %s from role %s — %s (backup kept at %s)",
                      tag, name, role, err_msg(e), path)
            res.failures += 1
            continue
        log.info("%s Deleted inline policy %s from role %s", tag, name, role)
        res.inline_names.append(name)
        res.backup_files.append(str(path))

    return res


def restore_to_role(
    iam,
    res: RoleResult,
    managed_arns: list[str],
    backups: list[str],
    execute: bool,
    account: str,
    stamp: str,
    snapshot_dir: str,
    removal_snapshot: tuple[str, dict] | None = None,
    force: bool = False,
) -> RoleResult:
    """Re-attach managed policies and re-create inline policies.

    Managed policies are only attached if a pre-remove snapshot of this role (same account)
    shows them attached, i.e. this tool removed them. Without a snapshot, --force is required.
    Inline policies already require a backup written by 'remove'.
    """
    tag = "[EXECUTE]" if execute else "[DRY-RUN]"
    role = res.role
    n_items = len(managed_arns) + len(backups)

    # Provenance: which managed ARNs were attached before the removal?
    previously_attached: set[str] | None = None
    if removal_snapshot is not None:
        snap_path, snap = removal_snapshot
        if snap.get("account") and account and snap["account"] != account:
            log.error("%s FAILED snapshot %s is from account %s, current account is %s; refusing managed restores",
                      tag, snap_path, snap["account"], account)
            previously_attached = set()  # fail closed: nothing is verified
        else:
            previously_attached = {p["PolicyArn"] for p in snap["attached_managed_policies"]}
            log.info("%s Verifying managed restores for role %s against removal snapshot %s (taken %s)",
                     tag, role, snap_path, snap.get("taken_at"))

    try:
        attached = attached_managed(iam, role) if managed_arns else {}
        existing_inline = inline_names(iam, role) if backups else set()
    except AWS_ERRORS as e:
        log.error("%s Cannot read role %s — %s", tag, role, err_msg(e))
        res.failures += n_items
        return res
    if not take_snapshot_or_fail(iam, res, account, snapshot_dir, stamp, "restore", n_items, execute):
        return res

    for arn in dict.fromkeys(managed_arns):
        if arn in attached:
            log.warning("%s SKIP role=%s managed policy %s is already attached", tag, role, arn)
            res.skipped += 1
            continue
        if previously_attached is None:
            if not force:
                log.error("%s REFUSED role=%s managed policy %s: no --from-snapshot to prove it was removed "
                          "(pass the snapshot from the remove run, or --force to attach unverified)", tag, role, arn)
                res.failures += 1
                continue
            log.warning("%s [UNVERIFIED] --force: attaching %s to role %s with no record that it was removed",
                        tag, arn, role)
        elif arn not in previously_attached:
            log.error("%s REFUSED role=%s managed policy %s was not attached before the removal "
                      "(per snapshot); restore only puts back what was removed", tag, role, arn)
            res.failures += 1
            continue
        if not execute:
            log.info("%s Would attach managed policy %s to role %s", tag, arn, role)
            res.managed_arns.append(arn)
            continue
        log.info("%s Attaching managed policy %s to role %s", tag, arn, role)
        try:
            iam.attach_role_policy(RoleName=role, PolicyArn=arn)
        except AWS_ERRORS as e:
            log.error("%s FAILED attach %s to role %s — %s", tag, arn, role, err_msg(e))
            res.failures += 1
            continue
        log.info("%s Attached managed policy %s to role %s", tag, arn, role)
        res.managed_arns.append(arn)

    for path in dict.fromkeys(backups):
        try:
            data = read_backup(path)
        except (OSError, ValueError) as e:
            log.error("%s FAILED reading backup %s — %s", tag, path, e)
            res.failures += 1
            continue
        name = data["policy_name"]
        if data["role"] != role:
            log.error("%s FAILED backup %s belongs to role %s, not %s", tag, path, data["role"], role)
            res.failures += 1
            continue
        if data.get("account") and account and data["account"] != account:
            log.error("%s FAILED backup %s is from account %s, current account is %s",
                      tag, path, data["account"], account)
            res.failures += 1
            continue
        if name in existing_inline:
            # put_role_policy would silently overwrite whatever is there now
            log.warning("%s SKIP role=%s inline policy %s already exists; not overwriting", tag, role, name)
            res.skipped += 1
            continue
        if not execute:
            log.info("%s Would re-create inline policy %s on role %s from %s", tag, name, role, path)
            existing_inline.add(name)
            res.inline_names.append(name)
            res.backup_files.append(path)
            continue
        log.info("%s Re-creating inline policy %s on role %s from %s", tag, name, role, path)
        try:
            iam.put_role_policy(RoleName=role, PolicyName=name, PolicyDocument=document_text(data["document"]))
        except AWS_ERRORS as e:
            log.error("%s FAILED put inline policy %s on role %s — %s", tag, name, role, err_msg(e))
            res.failures += 1
            continue
        log.info("%s Re-created inline policy %s on role %s", tag, name, role)
        existing_inline.add(name)
        res.inline_names.append(name)
        res.backup_files.append(path)

    return res


# --------------------------------------------------------------------------- reciprocal


def reciprocal_command(prog: str, op: str, res: RoleResult, profile: str | None,
                       region: str | None = None, snapshot_dir: str | None = None) -> list[str] | None:
    """The command that undoes what `op` did to this role (None if nothing changed)."""
    if not res.changed:
        return None
    cmd = [prog, "restore" if op == "remove" else "remove"]
    if profile:
        cmd += ["--profile", profile]
    if region:
        cmd += ["--region", region]
    if snapshot_dir:
        cmd += ["--snapshot-dir", str(Path(snapshot_dir).resolve())]
    cmd += ["--role", res.role]
    for arn in res.managed_arns:
        cmd += ["--policy", arn]
    if op == "remove":
        if res.managed_arns:  # restore needs the pre-remove snapshot to verify managed policies
            cmd += ["--from-snapshot", res.snapshot_file or DRY_RUN_SNAPSHOT_PLACEHOLDER]
        for path in res.backup_files:
            cmd += ["--inline-backup", path]
    else:
        for name in res.inline_names:
            cmd += ["--inline", name]
    if res.ticket:
        cmd += ["--ticket", res.ticket]
    return cmd + ["--execute"]


def caller_role_name(caller_arn: str) -> str | None:
    """Role name from arn:aws:sts::123:assumed-role/<Role>/<session> (None for users/root)."""
    parts = caller_arn.split(":", 5)
    if len(parts) == 6 and parts[5].startswith("assumed-role/"):
        return parts[5].split("/")[1]
    return None


# --------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--profile", default=os.getenv("AWS_PROFILE") or None, help="AWS profile name")
    common.add_argument("--region", default=os.getenv("AWS_REGION", "us-east-1"),
                        help="Region for the session (IAM is global; matters only for partition/endpoint)")
    common.add_argument("--role", action="append", required=True, metavar="ROLE_NAME",
                        help="IAM role name (repeatable; the same policies apply to each role)")
    common.add_argument("--policy", action="append", default=[], metavar="ARN_OR_NAME",
                        help="Managed policy ARN (restore: ARN only; remove: ARN or attached policy name). Repeatable.")
    common.add_argument("--log-file", default=os.getenv("RPT_LOG_FILE") or None,
                        help=f"Audit log, appended (default: new timestamped file per run, "
                             f"{DEFAULT_LOG_DIR}/role_policy_toggle_<UTC stamp>_<op>.log; '' to disable)")
    common.add_argument("--snapshot-dir", default=os.getenv("RPT_SNAPSHOT_DIR") or DEFAULT_SNAPSHOT_DIR,
                        help=f"Where full pre-change role snapshots are written (default {DEFAULT_SNAPSHOT_DIR})")
    common.add_argument("--ticket", default=None, metavar="ID",
                        help="Optional ticket/change number for this activity; recorded in every log line, "
                             "the log file name, snapshots, backups, JSON output and the reciprocal command")
    common.add_argument("--allow-self", action="store_true",
                        help="Allow changing the role the caller is currently using (can lock you out)")
    common.add_argument("--execute", action="store_true", help="Apply changes (default: dry-run)")
    common.add_argument("--apply", action="store_true", help="Alias for --execute")
    common.add_argument("--json", action="store_true", help="Print results (incl. reciprocal commands) as JSON")
    common.add_argument("-v", "--verbose", action="store_true")
    common.add_argument("-q", "--quiet", action="store_true")
    common.add_argument("--color", choices=("auto", "always", "never"), default=os.getenv("RPT_COLOR") or "auto",
                        help="Color console output: errors red, warnings yellow, reciprocal commands cyan "
                             "(default auto: only on a terminal, off if NO_COLOR is set). Log files are never colored.")

    parser = argparse.ArgumentParser(
        description="Temporarily remove policies from IAM roles, and restore them. Dry-run by default."
    )
    sub = parser.add_subparsers(dest="op", required=True)

    rm = sub.add_parser("remove", parents=[common], help="Detach managed / delete inline policies")
    rm.add_argument("--inline", action="append", default=[], metavar="POLICY_NAME",
                    help="Inline policy name to delete (backed up first). Repeatable.")
    rm.add_argument("--backup-dir", default=os.getenv("RPT_BACKUP_DIR") or DEFAULT_BACKUP_DIR,
                    help=f"Where inline policy backups are written (default {DEFAULT_BACKUP_DIR})")

    rs = sub.add_parser("restore", parents=[common], help="Re-attach managed / re-create inline policies")
    rs.add_argument("--from-snapshot", action="append", default=[], metavar="FILE",
                    help="Pre-remove role snapshot written by 'remove --execute' (one per role). Managed policies "
                         "are only restored if this snapshot shows them attached before the removal.")
    rs.add_argument("--force", action="store_true",
                    help="Attach managed policies without a --from-snapshot (logged as UNVERIFIED)")
    rs.add_argument("--inline-backup", action="append", default=[], metavar="FILE",
                    help="Backup file written by 'remove --inline'. Repeatable.")
    return parser


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    load_dotenv()
    # An empty AWS_PROFILE (e.g. "AWS_PROFILE=" in .env) makes botocore look for a profile named "".
    if os.environ.get("AWS_PROFILE") == "":
        del os.environ["AWS_PROFILE"]

    parser = build_parser()
    args = parser.parse_args(argv)
    prog = prog or os.path.abspath(sys.argv[0])
    execute = args.execute or args.apply
    inline_args = args.inline if args.op == "remove" else args.inline_backup

    if not args.policy and not inline_args:
        parser.error("nothing to do: pass --policy and/or "
                     + ("--inline" if args.op == "remove" else "--inline-backup"))
    if args.op == "restore":
        bad = [p for p in args.policy if not p.startswith("arn:")]
        if bad:
            parser.error(f"restore needs full policy ARNs, got: {', '.join(bad)}")
    removal_snapshots: dict[str, tuple[str, dict]] = {}
    if args.op == "restore":
        for sp in args.from_snapshot:
            try:
                data = read_snapshot(sp)
            except (OSError, ValueError) as e:
                parser.error(f"--from-snapshot {sp}: {e}")
            if data["role"] not in args.role:
                parser.error(f"--from-snapshot {sp} is for role {data['role']!r}, which is not a --role target")
            if data["role"] in removal_snapshots:
                parser.error(f"more than one --from-snapshot for role {data['role']!r}")
            removal_snapshots[data["role"]] = (os.path.abspath(sp), data)

    if execute and args.log_file == "":
        parser.error("--execute requires an audit log; do not pass --log-file ''")

    if args.ticket is not None and not TICKET_RE.fullmatch(args.ticket):
        parser.error("--ticket must be 1-64 chars: letters, digits and . _ : # / - (starting with a letter/digit)")

    # One UTC run stamp shared by this run's log file, snapshots and backups, so they correlate.
    stamp = run_stamp()
    if args.log_file is None:
        suffix = f"_{_safe(args.ticket)}" if args.ticket else ""
        args.log_file = str(Path(DEFAULT_LOG_DIR) / f"role_policy_toggle_{stamp}_{args.op}{suffix}.log")
    setup_logging(args.verbose, args.quiet, args.log_file or None, args.ticket, use_color(args.color))
    tag = "[EXECUTE]" if execute else "[DRY-RUN]"
    log.info("%s Run %s started (UTC); ticket=%s", tag, stamp, args.ticket or "none")
    log.info("%s Invoked: %s", tag, shlex.join([prog, *(argv if argv is not None else sys.argv[1:])]))
    if not execute:
        log.info("Dry-run mode. Pass --execute or --apply to apply changes.")

    try:
        session = get_session(args.profile, args.region)
        ident = get_client("sts", session).get_caller_identity()
        iam = get_client("iam", session)
    except ClientError as e:
        log.error("AWS error %s", aws_error(e))
        return 1
    except BotoCoreError as e:
        log.error("AWS credential/config error: %s", e)
        return 1
    account = ident["Account"]
    log.info("%s op=%s profile=%s region=%s account=%s caller=%s", tag, args.op, args.profile or "default",
             args.region, account, ident["Arn"])

    caller_role = caller_role_name(ident["Arn"])
    if caller_role and caller_role in args.role:
        if not args.allow_self and not execute:
            log.warning("%s Caller is using target role %s; --execute will refuse without --allow-self",
                        tag, caller_role)
        elif not args.allow_self:
            log.error("%s Refusing: caller is using role %s, which is a target; changing it can revoke this "
                      "session's own IAM access mid-run. Pass --allow-self to override.", tag, caller_role)
            return 1
        else:
            log.warning("%s --allow-self: modifying the caller's own role %s", tag, caller_role)

    results: list[RoleResult] = []
    reciprocals: dict[str, str] = {}
    interrupted = False
    try:
        for role in dict.fromkeys(args.role):
            res = RoleResult(role, ticket=args.ticket)
            results.append(res)  # before any change, so partial progress still gets a reciprocal
            if args.op == "remove":
                remove_from_role(iam, res, args.policy, args.inline, execute, args.backup_dir, account, stamp,
                                 args.snapshot_dir)
            else:
                restore_to_role(iam, res, args.policy, args.inline_backup, execute, account, stamp,
                                args.snapshot_dir, removal_snapshots.get(role), args.force)
    except BaseException as e:  # incl. KeyboardInterrupt: still emit reciprocals for what was done
        interrupted = True
        log.error("%s Run interrupted: %s — changes made so far are listed below", tag, err_msg(e))
        if results:
            results[-1].failures += 1
        if not isinstance(e, Exception):
            raise
    finally:
        for res in results:
            cmd = reciprocal_command(prog, args.op, res, args.profile, args.region, args.snapshot_dir)
            if cmd is None:
                log.info("%s role=%s: no changes; no reciprocal command", tag, res.role)
                continue
            line = shlex.join(cmd)
            reciprocals[res.role] = line
            # WARNING so it still shows on the console under -q
            if execute:
                log.warning("[RECIPROCAL] To undo this %s on role %s, run:\n    %s", args.op, res.role, line)
            else:
                log.warning("[RECIPROCAL] After running with --execute, undo on role %s with "
                            "(inline backup paths are logged by the execute run):\n    %s", res.role, line)

    changed = sum(len(r.managed_arns) + len(r.inline_names) for r in results)
    failed = sum(r.failures for r in results)
    skipped = sum(r.skipped for r in results)
    log.info("%s Summary: run=%s op=%s roles=%d %s=%d skipped=%d failed=%d%s", tag, stamp, args.op, len(results),
             "changed" if execute else "would_change", changed, skipped, failed,
             " INTERRUPTED" if interrupted else "")
    if args.log_file:
        log.info("Audit log: %s", os.path.abspath(args.log_file))

    if args.json:
        json.dump(
            {
                "run": stamp,
                "ticket": args.ticket,
                "op": args.op,
                "interrupted": interrupted,
                "execute": execute,
                "account": account,
                "roles": [
                    {
                        "role": r.role,
                        "managed_policies": r.managed_arns,
                        "inline_policies": r.inline_names,
                        "backup_files": r.backup_files,
                        "snapshot_file": r.snapshot_file,
                        "skipped": r.skipped,
                        "failures": r.failures,
                        "reciprocal": reciprocals.get(r.role),
                    }
                    for r in results
                ],
            },
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
    return 1 if failed or interrupted else 0


if __name__ == "__main__":
    sys.exit(main())
