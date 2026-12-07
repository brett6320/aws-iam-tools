# ps_group_map

Correlates IAM Identity Center (SSO) permission sets with the groups assigned to them, across every account each permission set is provisioned to. Writes an Excel workbook and an HTML page with the same four columns:

| A | B | C | D |
|---|---|---|---|
| Groups (comma-separated display names) | *(blank)* | Permission set name | Permission set ID (`ps-…`) |

One row per permission set. Groups are deduplicated across accounts and sorted. Permission sets with no group assignments get an empty column A (use `--assigned-only` to drop them). User (non-group) assignments are ignored.

Read-only — makes no changes, so there is no `--execute` flag.

## Usage

```bash
python ps_group_map.py --profile mgmt --region us-east-1
# -> ps_group_map.xlsx, ps_group_map.html

python ps_group_map.py -o reports/idc-2026-12 --assigned-only
python ps_group_map.py --no-html --separator ","
python ps_group_map.py --json -q > map.json   # also writes xlsx/html
```

### Options

| Flag | Description |
|---|---|
| `--profile NAME` | AWS profile (overrides `AWS_PROFILE`) |
| `--region REGION` | Identity Center **home** region (overrides `AWS_REGION`) |
| `--instance-arn ARN` | IdC instance; auto-detected when only one exists |
| `-o` / `--output PREFIX` | Output prefix; writes `PREFIX.xlsx` and `PREFIX.html` (default `ps_group_map`) |
| `--no-xlsx` / `--no-html` | Skip a format |
| `--separator SEP` | Group separator in column A (default `", "`) |
| `--no-header` | Omit header row |
| `--assigned-only` | Drop permission sets with no group assignments |
| `--json` | Also print JSON (includes full permission set ARN) to stdout |
| `-v` / `--verbose` | Debug logging |
| `-q` / `--quiet` | Warnings/errors only |

## Requirements

- Python 3.11+ (`truststore` needs ≥3.10)
- Credentials for the Identity Center management or delegated-admin account (delegated admins may be denied on management-account assignments; affected permission sets are logged and flagged `incomplete` in `--json`)

## Installation

```bash
pip install -r requirements.txt
```

## Configuration

`cp .env.example .env` at the repo root.

| Variable | Default | Description |
|---|---|---|
| `AWS_PROFILE` | (default chain) | AWS profile name |
| `AWS_REGION` | `us-east-1` | Identity Center home region |
| `IDC_INSTANCE_ARN` | auto | Instance ARN if more than one |
| `PSMAP_OUTPUT` | `ps_group_map` | Output path prefix |
| `PSMAP_SEPARATOR` | `", "` | Group separator |

## Platform Notes

- **macOS**: System PKI truststore used automatically via Security.framework.
- **Windows**: Windows Certificate Store used automatically. Credentials at `%USERPROFILE%\.aws\credentials`.
- **Linux**: System CA bundle via `truststore`. Ensure `ca-certificates` is installed.

## IAM Permissions

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "sso:ListInstances",
        "sso:ListPermissionSets",
        "sso:DescribePermissionSet",
        "sso:ListAccountsForProvisionedPermissionSet",
        "sso:ListAccountAssignments",
        "identitystore:DescribeGroup"
      ],
      "Resource": "*"
    }
  ]
}
```

## Performance

API calls ≈ permission sets × provisioned accounts. Large orgs may take a few minutes; adaptive retries handle throttling. Progress logs to stderr.

## Tests

```bash
pip install "moto>=5.0.20" pytest
pytest -q
```
