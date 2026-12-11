# role_policy_toggle

Temporarily removes IAM policies from roles and puts them back later. `remove` detaches managed policies and deletes inline policies. `restore` re-attaches the managed policies and re-creates the inline ones. Use it to cut a role's access for a while (incident response, testing least privilege, a maintenance window) without losing track of what to put back.

- **Role snapshot before any change:** on `--execute`, before touching a role, the tool writes a full snapshot of it to `role_snapshots/<role>__<stamp>__<op>.json`. The snapshot holds everything needed to rebuild the role and its associations:
  - role metadata: ARN, path, ID, trust policy, description, max session duration, create date, last used, and all tags (from `ListRoleTags`)
  - permissions boundary: ARN and type, plus the boundary policy's metadata and default-version document
  - attached managed policies: ARN and name, plus each policy's metadata and default-version document
  - every inline policy: name and document
  - instance profiles: name, ID, ARN, path, roles and tags

  If the snapshot can't be written, the tool makes no changes to that role. If one managed policy's document can't be read (for example a cross-account policy), the snapshot records that error and keeps the ARN.
- **Reciprocal command:** after either operation, the tool logs the exact command that undoes it, one per role, tagged `[RECIPROCAL]`. `remove` gives you a `restore` command and `restore` gives you a `remove` command. The command uses an absolute script path and absolute backup paths, carries `--profile` and `--region`, and works from any directory. It is logged at WARNING level so it still shows under `-q`. Reciprocals are logged even when a run is cut short (expired token, network error, Ctrl-C), and they cover whatever was already changed.
- **Audit log:** every run writes its own log file, `logs/role_policy_toggle_<stamp>_<op>.log`. Every action also goes to stderr. The log covers the run ID, the invocation, the caller identity and account, every would-do, did, skip and fail, the snapshot and backup paths, the reciprocal commands and a summary. The file always records INFO, even with `-q`. `--execute` refuses to run with the log turned off.
- **Timestamps:** everything is in UTC.
  - Log lines are stamped like `2026-12-10T15:04:05.123Z`.
  - Each run gets one stamp, like `20261210T150405.123Z`. It appears in that run's log, snapshot and backup file names, and in the `run` field of the `--json` output, so all files from one run can be matched up.
  - Snapshot and backup files also record `taken_at` / `saved_at` inside.
- **Inline policies:** IAM keeps no copy of a deleted inline policy, so `remove --inline` first writes the policy document to a JSON backup file, `policy_backups/<role>__<policy>__<stamp>.json`. It deletes the policy only after the backup is written; if the backup fails, the policy stays. `restore --inline-backup` re-creates the policy from that file.
- **Ticket (optional):** `--ticket CHG-1234` ties the run to a change or incident ticket. The ticket is:
  - tagged on every log line (`role_policy_toggle [ticket=CHG-1234] — …`)
  - added to the log file name (`…_<op>_CHG-1234.log`)
  - stored in snapshots and backups, and in the `--json` output
  - carried into the reciprocal command

  IDs can be up to 64 characters: letters, digits and `. _ : # / -`.
- **Restore only puts back what was removed:** `restore` attaches a managed policy only when the pre-`remove` snapshot of that role (`--from-snapshot`, written by `remove --execute`) shows it was attached before the removal. Otherwise:
  - an ARN missing from the snapshot is refused, and logged as `REFUSED`
  - a snapshot from a different account, or one taken before a `restore` rather than a `remove`, is rejected
  - with no `--from-snapshot` at all, the restore is refused unless you pass `--force`; a forced attach is logged as `[UNVERIFIED]`

  Inline policies were already restricted this way: they restore only from backup files that `remove` wrote. The reciprocal `restore` command includes `--from-snapshot` automatically.
- **Color-coded console:** errors (`FAILED`, `REFUSED`, interrupted runs) are bold red and warnings (`SKIP`, `[UNVERIFIED]`) are yellow. `[RECIPROCAL]` undo commands are cyan so they're easy to find. Color is on only when stderr is a terminal and turns off when `NO_COLOR` is set. Use `--color always|never` to override. Log files are always plain text.
- **Self-lockout guard:** if the caller's assumed role is one of the `--role` targets, `--execute` refuses unless you pass `--allow-self`.
- **Dry-run by default.** Pass `--execute` or `--apply` to make changes.

## Usage

```bash
# Dry-run: show what would be removed and the restore command
./role_policy_toggle.py remove --profile prod --role app-role \
    --policy AmazonS3FullAccess --inline extra-perms

# Remove for real
./role_policy_toggle.py remove --profile prod --role app-role --ticket CHG-1234 \
    --policy arn:aws:iam::aws:policy/AmazonS3FullAccess --inline extra-perms --execute
# ... [RECIPROCAL] To undo this remove on role app-role, run:
#     ./role_policy_toggle.py restore --profile prod --role app-role \
#       --policy arn:aws:iam::aws:policy/AmazonS3FullAccess \
#       --from-snapshot /abs/path/role_snapshots/app-role__20261210T150000.123Z__remove.json \
#       --inline-backup /abs/path/policy_backups/app-role__extra-perms__20261210T150000.123Z.json --execute

# Put it back (paste the reciprocal command)
./role_policy_toggle.py restore --profile prod --role app-role \
    --policy arn:aws:iam::aws:policy/AmazonS3FullAccess \
    --from-snapshot /abs/path/role_snapshots/app-role__20261210T150000.123Z__remove.json \
    --inline-backup /abs/path/policy_backups/app-role__extra-perms__20261210T150000.123Z.json --execute
# ... [RECIPROCAL] To undo this restore on role app-role, run:
#     ./role_policy_toggle.py remove --profile prod --role app-role --policy arn:... --inline extra-perms --execute

# Same policy off several roles; one reciprocal command per role
./role_policy_toggle.py remove --role a --role b --policy arn:aws:iam::123456789012:policy/Shared --execute
```

### Options

| Flag | Applies to | Description |
|---|---|---|
| `--role NAME` | both | Role name. Repeatable; the same policies apply to each role. Required. |
| `--policy ARN_OR_NAME` | both | Managed policy. `remove` takes an ARN or the name of an attached policy; `restore` takes ARNs only. Repeatable. |
| `--inline NAME` | remove | Inline policy to back up and delete. Repeatable. |
| `--backup-dir DIR` | remove | Where inline backups go (default `policy_backups`) |
| `--from-snapshot FILE` | restore | Pre-remove role snapshot, one per role. Managed policies are restored only if it shows them attached before the removal. |
| `--force` | restore | Attach managed policies without `--from-snapshot`; logged as `[UNVERIFIED]` |
| `--inline-backup FILE` | restore | Backup file from `remove --inline`. Repeatable. |
| `--execute` / `--apply` | both | Apply changes (default: dry-run) |
| `--profile NAME` | both | AWS profile (overrides `AWS_PROFILE`); carried into the reciprocal command |
| `--region REGION` | both | Session region (IAM is global; this only matters for the partition) |
| `--log-file PATH` | both | Audit log (default: a new file per run, `logs/role_policy_toggle_<stamp>_<op>.log`). An explicit path is appended to. `''` disables logging, which is allowed only on dry-runs. |
| `--snapshot-dir DIR` | both | Where pre-change role snapshots go (default `role_snapshots`) |
| `--ticket ID` | both | Optional ticket/change number, recorded in logs, file names, snapshots, backups, JSON and the reciprocal command |
| `--allow-self` | both | Allow changing the role the caller is currently using |
| `--json` | both | Print the results, including reciprocal commands, as JSON on stdout |
| `--color MODE` | both | `auto` (default; terminal only, off if `NO_COLOR` is set), `always`, or `never`. Log files are never colored. |
| `-v` / `--verbose` | both | Debug logging |
| `-q` / `--quiet` | both | Console shows warnings and errors only (the audit file still gets INFO) |

### Safety behaviour

- A policy that isn't attached (on `remove`) or is already attached (on `restore`) is skipped with a warning. It is left out of the reciprocal command, so undoing a run never adds or removes something the run didn't touch.
- `restore` will not overwrite an inline policy that already exists under the same name. It also refuses a backup whose role or account doesn't match.
- Backup files are opened with exclusive create, so the tool never overwrites one.
- Errors on one item (for example `UnmodifiableEntity` on a service-linked role, `LimitExceeded` on attach, or a transient network or credential error) are logged and the run moves on to the next item. The exit code is `1` if anything failed or the run was interrupted.
- If two backups for the same inline policy name are passed to one `restore`, only the first is applied; the second is skipped and nothing is overwritten.

## Requirements

- Python 3.11+
- AWS credentials for the account that owns the roles

## Installation

```bash
pip install -r requirements.txt
```

## Configuration

`cp .env.example .env` at the repo root.

| Variable | Default | Description |
|---|---|---|
| `AWS_PROFILE` | (default chain) | AWS profile name |
| `AWS_REGION` | `us-east-1` | Session region |
| `RPT_LOG_FILE` | per-run file under `logs/` | Audit log path |
| `RPT_BACKUP_DIR` | `policy_backups` | Inline policy backup directory |
| `RPT_COLOR` | `auto` | Console color mode |
| `RPT_SNAPSHOT_DIR` | `role_snapshots` | Pre-change role snapshot directory |

## Platform Notes

- **macOS**: System PKI truststore used automatically via Security.framework.
- **Windows**: Windows Certificate Store used automatically. Credentials at `%USERPROFILE%\.aws\credentials`. Reciprocal commands use POSIX shell quoting; paths or names with spaces may need their quotes adjusted for `cmd.exe`.
- **Linux**: System CA bundle via `truststore`. Ensure `ca-certificates` is installed.

## IAM Permissions

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "iam:GetRole",
        "iam:ListRoleTags",
        "iam:ListAttachedRolePolicies",
        "iam:ListRolePolicies",
        "iam:GetRolePolicy",
        "iam:DetachRolePolicy",
        "iam:AttachRolePolicy",
        "iam:DeleteRolePolicy",
        "iam:PutRolePolicy",
        "iam:ListInstanceProfilesForRole"
      ],
      "Resource": "arn:aws:iam::*:role/*"
    },
    {
      "Effect": "Allow",
      "Action": ["iam:GetPolicy", "iam:GetPolicyVersion"],
      "Resource": "arn:aws:iam::*:policy/*"
    },
    {
      "Effect": "Allow",
      "Action": ["iam:ListInstanceProfileTags"],
      "Resource": "arn:aws:iam::*:instance-profile/*"
    }
  ]
}
```

`sts:GetCallerIdentity` needs no permission. A dry-run needs only `ListAttachedRolePolicies` and `ListRolePolicies`. Snapshots, taken on `--execute`, need the `Get*` and `List*` actions above.

## Output

Log lines go to stderr and the per-run audit file in the format `2026-12-10T15:04:05.123Z LEVEL role_policy_toggle — [DRY-RUN|EXECUTE] message`. Reciprocal commands are logged as `[RECIPROCAL]` lines. `--json` writes the per-role results to stdout.

## Tests

```bash
pip install "moto>=5.0.20" pytest
pytest -q
```
