# ps_group_map

Correlates IAM Identity Center (SSO) permission sets with the groups assigned to them, across every account each permission set is provisioned to. Writes an Excel workbook and a self-contained HTML page with the same four columns:

| A | B | C | D |
|---|---|---|---|
| Groups (comma-separated display names) | *(blank)* | Permission set name | Permission set ID (`ps-…`) |

One row per permission set. Groups are deduplicated across accounts and sorted. Permission sets with no group assignments get an empty column A (use `--assigned-only` to drop them). User (non-group) assignments are ignored: users assigned directly to a permission set are not listed, so column A can under-state who holds it.

Read-only — makes no changes, so there is no `--execute` flag.

## HTML report

A single offline file (inline CSS/JS, no CDN or network calls; a Content-Security-Policy blocks any external loads). In the page:

- **Filter**: a box for all columns plus one per column (case-insensitive substring); `Clear filters` resets.
- **Sort**: click any column label to cycle ascending, descending, original order (numeric-aware, stable).
- **Export**: `Export CSV` and `Export XLSX` save the *current* filtered and sorted view, built in the browser with no server or library. Exported CSV cells that start with `= + - @`, a tab or a carriage return get a leading `'` so spreadsheets do not run them as formulas.
- **Theme**: dark by default on first load (the OS setting is ignored); the `Switch to light mode` button toggles it and the choice is remembered in `localStorage` (if the browser blocks storage, the toggle still works but does not persist).
- Column B is shown as `(blank)`. Column labels stay visible even with `--no-header` (needed for sort/filter); that flag only drops the header row from the Excel file and from the page's CSV/XLSX exports.

The page embeds the report data (group and permission set names), so treat it like the report itself.

## Output layout

Each run writes into a date/account tree under `--output-dir` (default `./output`) and **never overwrites** an existing file:

```text
<output-dir>/<YYYY-MM-DD>/<account>/ps_group_map_<account-id>_<YYYYMMDDTHHMMSSZ>_<random>.xlsx
<output-dir>/<YYYY-MM-DD>/<account>/ps_group_map_<account-id>_<YYYYMMDDTHHMMSSZ>_<random>.html
```

| Part | Meaning |
|---|---|
| `<YYYY-MM-DD>` | UTC date of the run |
| `<account>` | 12-digit ID of the AWS account the credentials run in (from `sts:GetCallerIdentity`, which needs no IAM permission). One folder per run, not per assignment-target account. With `--account-alias NAME` it becomes `<account-id>-<alias>`; an alias that is not a valid AWS alias (3-63 chars of `a-z`, `0-9`, `-`, no leading/trailing `-`) is ignored with a warning, so it cannot add path separators |
| `<YYYYMMDDTHHMMSSZ>` | UTC start time of the run |
| `<random>` | 6 hex characters, so two runs in the same second still get different names |

The `.xlsx` and `.html` from one run share the same stem. Files are created in exclusive-create mode, so an existing file is never clobbered. The paths written are printed to stderr at the end of the run (even with `-q`), so `--json > map.json` still gets clean JSON on stdout. With `--no-xlsx --no-html --json` (JSON only) nothing is written and no folders are created. `--no-xlsx --no-html` without `--json` is rejected.

The alias is not looked up automatically: that would need `iam:ListAccountAliases`, which this tool does not request. Pass it with `--account-alias` or `PSMAP_ACCOUNT_ALIAS` if you want it in the folder name.

The reports contain group and permission set names. `.gitignore` excludes `output/`, `*.xlsx`, `*.csv` and `ps_group_map*.html`, so files from the default run and from `--output-dir reports` are ignored. A report renamed to anything else is not; do not commit it.

## Usage

```bash
python ps_group_map.py --profile mgmt --region us-east-1
# -> output/2026-12-07/123456789012/ps_group_map_123456789012_20261207T143015Z_a1b2c3.xlsx (+ .html)

python ps_group_map.py --output-dir reports --account-alias corp-mgmt --assigned-only
# -> reports/2026-12-07/123456789012-corp-mgmt/ps_group_map_123456789012_..._....xlsx (+ .html)
python ps_group_map.py --no-html --separator ","
python ps_group_map.py --json -q > map.json   # also writes xlsx/html
```

### Options

| Flag | Description |
|---|---|
| `--profile NAME` | AWS profile (overrides `AWS_PROFILE`) |
| `--region REGION` | Identity Center **home** region (overrides `AWS_REGION`) |
| `--instance-arn ARN` | IdC instance; auto-detected when only one exists |
| `--output-dir DIR` | Base output directory (default `./output`); see [Output layout](#output-layout) |
| `--account-alias NAME` | Append `-NAME` to the account folder (ignored if not filesystem-safe) |
| `-o` / `--output DIR` | **Deprecated** alias for `--output-dir` (it used to be a file-name prefix; now it names a directory and logs a warning) |
| `--no-xlsx` / `--no-html` | Skip a format |
| `--separator SEP` | Group separator in column A (default `", "`) |
| `--no-header` | Omit header row |
| `--assigned-only` | Drop permission sets with no group assignments |
| `--json` | Also print JSON (includes full permission set ARN) to stdout |
| `-v` / `--verbose` | Debug logging |
| `-q` / `--quiet` | Warnings/errors only |

## Requirements

- Python 3.11+. Unverified on 3.14: `truststore.inject_into_ssl()` raised `RecursionError` in testing. Use 3.11-3.13 if you see it.
- Credentials for the Identity Center management or delegated-admin account (delegated admins may be denied on management-account assignments). Affected permission sets are logged as warnings on stderr and flagged `incomplete` in `--json`. The xlsx and HTML do not mark them, so check stderr before relying on column A.

### Credentials

Use an SSO profile: `aws sso login --profile NAME`, then `--profile NAME`. Do not put access keys in `.env`; it holds settings only.

## Installation

```bash
pip install -r requirements.txt
```

Keep `ps_group_map.py`, `report.js` and `report_template.html` in the same directory. The script reads the other two at runtime.

## Configuration

`cp .env.example .env` at the repo root.

| Variable | Default | Description |
|---|---|---|
| `AWS_PROFILE` | (default chain) | AWS profile name |
| `AWS_REGION` | `us-east-1` | Identity Center home region |
| `IDC_INSTANCE_ARN` | auto | Instance ARN if more than one |
| `PSMAP_OUTPUT_DIR` | `./output` | Base output directory |
| `PSMAP_ACCOUNT_ALIAS` | (none) | Account alias appended to the account folder |
| `PSMAP_OUTPUT` | (none) | Deprecated alias for `PSMAP_OUTPUT_DIR` (now a directory, not a prefix) |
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

`test_ps_group_map_html.py` needs no AWS or moto. Its filter/sort/export tests run the page's JavaScript with `node` and are skipped if `node` is not installed.
