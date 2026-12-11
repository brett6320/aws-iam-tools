"""moto-backed tests. Run: pip install "moto>=5.0.20" pytest && pytest -q"""
from __future__ import annotations

import glob
import json
import logging
import re
import shlex

import boto3
import pytest
from moto import mock_aws

import role_policy_toggle as m

TRUST = json.dumps({
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"}, "Action": "sts:AssumeRole"}],
})
INLINE_DOC = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "*"}]}
STAMP_RE = r"\d{8}T\d{6}\.\d{3}Z"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    # keep a real repo-root .env from leaking a profile/log path into tests
    monkeypatch.setattr(m, "load_dotenv", lambda *a, **k: None)
    for var in ("AWS_PROFILE", "AWS_REGION", "RPT_LOG_FILE", "RPT_BACKUP_DIR", "RPT_SNAPSHOT_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.chdir(tmp_path)
    yield
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()


def _seed():
    iam = boto3.client("iam", region_name="us-east-1")
    iam.create_role(RoleName="app", AssumeRolePolicyDocument=TRUST)
    arn = iam.create_policy(PolicyName="AppAccess", PolicyDocument=json.dumps(INLINE_DOC))["Policy"]["Arn"]
    iam.attach_role_policy(RoleName="app", PolicyArn=arn)
    iam.put_role_policy(RoleName="app", PolicyName="extra", PolicyDocument=json.dumps(INLINE_DOC))
    return iam, arn


def _run(capsys, *argv) -> tuple[int, dict]:
    rc = m.main(list(argv) + ["--json"], prog="role_policy_toggle.py")
    out = capsys.readouterr().out
    assert out, f"no JSON output (rc={rc})"
    return rc, json.loads(out)


def _attached(iam):
    return [p["PolicyArn"] for p in iam.list_attached_role_policies(RoleName="app")["AttachedPolicies"]]


def _logs(tmp_path) -> str:
    return "".join(open(f).read() for f in sorted(glob.glob(str(tmp_path / "logs" / "*.log"))))


@mock_aws
def test_dry_run_changes_nothing(capsys, tmp_path):
    iam, arn = _seed()
    rc, out = _run(capsys, "remove", "--role", "app", "--policy", "AppAccess", "--inline", "extra")
    assert rc == 0
    assert _attached(iam) == [arn]
    assert iam.list_role_policies(RoleName="app")["PolicyNames"] == ["extra"]
    assert not (tmp_path / "policy_backups").exists()
    assert not (tmp_path / "role_snapshots").exists()
    r = out["roles"][0]
    assert r["managed_policies"] == [arn] and r["inline_policies"] == ["extra"]
    assert r["snapshot_file"] is None
    assert r["reciprocal"].split()[1] == "restore"
    assert m.DRY_RUN_BACKUP_PLACEHOLDER in r["reciprocal"]
    log = _logs(tmp_path)
    assert "[DRY-RUN] Would detach managed policy" in log
    assert "[DRY-RUN] Would snapshot role app" in log
    assert "[RECIPROCAL]" in log


@mock_aws
def test_remove_then_reciprocal_restore_roundtrip(capsys, tmp_path):
    iam, arn = _seed()
    rc, out = _run(capsys, "remove", "--role", "app", "--policy", "AppAccess", "--inline", "extra", "--execute")
    assert rc == 0
    assert _attached(iam) == []
    assert iam.list_role_policies(RoleName="app")["PolicyNames"] == []

    r = out["roles"][0]
    backup = r["backup_files"][0]
    assert backup.startswith(str(tmp_path))  # absolute, so the reciprocal works from any cwd
    assert re.search(rf"app__extra__{STAMP_RE}\.json$", backup)
    assert json.loads(open(backup).read())["document"] == INLINE_DOC

    recip = shlex.split(r["reciprocal"])
    assert recip[:2] == ["role_policy_toggle.py", "restore"]
    assert recip[-1] == "--execute"
    assert ["--region", "us-east-1"] == recip[recip.index("--region"):recip.index("--region") + 2]
    assert ["--policy", arn] == recip[recip.index("--policy"):recip.index("--policy") + 2]
    assert recip[recip.index("--from-snapshot") + 1] == r["snapshot_file"]

    # Run exactly the logged reciprocal command
    rc, out2 = _run(capsys, *recip[1:])
    assert rc == 0
    assert _attached(iam) == [arn]
    assert iam.get_role_policy(RoleName="app", PolicyName="extra")["PolicyDocument"] == INLINE_DOC
    assert out2["roles"][0]["snapshot_file"].endswith("__restore.json")

    # ...and the restore offers the remove back
    recip2 = shlex.split(out2["roles"][0]["reciprocal"])
    assert recip2[1] == "remove" and "--inline" in recip2 and arn in recip2

    assert len(glob.glob(str(tmp_path / "logs" / "role_policy_toggle_*Z_remove.log"))) == 1
    assert len(glob.glob(str(tmp_path / "logs" / "role_policy_toggle_*Z_restore.log"))) == 1
    log = _logs(tmp_path)
    for needle in ("[EXECUTE] Snapshot of role app", "[EXECUTE] Detached managed policy",
                   "[EXECUTE] Deleted inline policy", "[EXECUTE] Attached managed policy",
                   "[EXECUTE] Re-created inline policy"):
        assert needle in log
    # snapshot is logged before the first change
    assert log.index("[EXECUTE] Snapshot of role app") < log.index("[EXECUTE] Detaching managed policy")


@mock_aws
def test_snapshot_captures_full_role_state(capsys, tmp_path):
    iam, arn = _seed()
    boundary = iam.create_policy(PolicyName="Boundary", PolicyDocument=json.dumps(INLINE_DOC))["Policy"]["Arn"]
    iam.put_role_permissions_boundary(RoleName="app", PermissionsBoundary=boundary)
    iam.tag_role(RoleName="app", Tags=[{"Key": "team", "Value": "x"}])
    iam.create_instance_profile(InstanceProfileName="app-ip")
    iam.add_role_to_instance_profile(InstanceProfileName="app-ip", RoleName="app")

    rc, out = _run(capsys, "remove", "--role", "app", "--policy", arn, "--execute")
    assert rc == 0
    snap_path = out["roles"][0]["snapshot_file"]
    assert re.search(rf"app__{STAMP_RE}__remove\.json$", snap_path)
    assert out["run"] in snap_path
    snap = json.load(open(snap_path))

    # taken before the change: the detached policy is still in it
    assert [p["PolicyArn"] for p in snap["attached_managed_policies"]] == [arn]
    assert snap["attached_managed_policies"][0]["DefaultVersionDocument"] == INLINE_DOC
    assert snap["inline_policies"] == {"extra": INLINE_DOC}
    assert snap["permissions_boundary"]["PermissionsBoundaryArn"] == boundary
    assert snap["permissions_boundary"]["DefaultVersionDocument"] == INLINE_DOC
    assert snap["role_info"]["AssumeRolePolicyDocument"]["Statement"][0]["Action"] == "sts:AssumeRole"
    assert {"Key": "team", "Value": "x"} in snap["role_info"]["Tags"]
    assert [p["InstanceProfileName"] for p in snap["instance_profiles"]] == ["app-ip"]
    assert snap["taken_at"].endswith("+00:00")


@mock_aws
def test_snapshot_failure_leaves_role_untouched(capsys, monkeypatch):
    iam, arn = _seed()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(m, "snapshot_role", boom)
    rc, out = _run(capsys, "remove", "--role", "app", "--policy", arn, "--execute")
    assert rc == 1
    assert _attached(iam) == [arn]
    assert out["roles"][0]["reciprocal"] is None


@mock_aws
def test_log_lines_are_utc_timestamped(capsys, tmp_path):
    _seed()
    _run(capsys, "remove", "--role", "app", "--policy", "AppAccess")
    first = _logs(tmp_path).splitlines()[0]
    assert re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z ", first)


@mock_aws
def test_interrupted_run_still_logs_reciprocal(capsys, monkeypatch, tmp_path):
    iam, arn = _seed()
    real = m.remove_from_role

    def crash_after(iam_, res, *a, **k):
        real(iam_, res, *a, **k)
        raise RuntimeError("token expired")

    monkeypatch.setattr(m, "remove_from_role", crash_after)
    rc, out = _run(capsys, "remove", "--role", "app", "--policy", arn, "--execute")
    assert rc == 1 and out["interrupted"]
    assert _attached(iam) == []
    assert "restore" in out["roles"][0]["reciprocal"]
    assert "[RECIPROCAL]" in _logs(tmp_path)


@mock_aws
def test_not_attached_is_skipped_and_no_reciprocal(capsys):
    iam, arn = _seed()
    iam.detach_role_policy(RoleName="app", PolicyArn=arn)
    rc, out = _run(capsys, "remove", "--role", "app", "--policy", arn, "--execute")
    assert rc == 0
    assert out["roles"][0]["skipped"] == 1
    assert out["roles"][0]["reciprocal"] is None


@mock_aws
def test_restore_does_not_overwrite_existing_inline(capsys):
    iam, _ = _seed()
    _, out = _run(capsys, "remove", "--role", "app", "--inline", "extra", "--execute")
    backup = out["roles"][0]["backup_files"][0]
    newer = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "*", "Resource": "*"}]}
    iam.put_role_policy(RoleName="app", PolicyName="extra", PolicyDocument=json.dumps(newer))
    rc, out = _run(capsys, "restore", "--role", "app", "--inline-backup", backup, "--execute")
    assert out["roles"][0]["skipped"] == 1
    assert iam.get_role_policy(RoleName="app", PolicyName="extra")["PolicyDocument"] == newer


@mock_aws
def test_restore_rejects_backup_for_other_role(capsys):
    iam, _ = _seed()
    iam.create_role(RoleName="other", AssumeRolePolicyDocument=TRUST)
    _, out = _run(capsys, "remove", "--role", "app", "--inline", "extra", "--execute")
    backup = out["roles"][0]["backup_files"][0]
    rc, out = _run(capsys, "restore", "--role", "other", "--inline-backup", backup, "--execute")
    assert rc == 1
    assert iam.list_role_policies(RoleName="other")["PolicyNames"] == []


@mock_aws
def test_missing_role_fails(capsys):
    _seed()
    rc, out = _run(capsys, "remove", "--role", "nope", "--policy", "AppAccess", "--execute")
    assert rc == 1
    assert out["roles"][0]["failures"] == 1


def test_restore_requires_arn():
    with pytest.raises(SystemExit):
        m.main(["restore", "--role", "app", "--policy", "AppAccess"], prog="x")


def test_execute_requires_log_file():
    with pytest.raises(SystemExit):
        m.main(["remove", "--role", "app", "--policy", "x", "--log-file", "", "--execute"], prog="x")


def test_caller_role_name():
    assert m.caller_role_name("arn:aws:sts::123456789012:assumed-role/Admin/me") == "Admin"
    assert m.caller_role_name("arn:aws:iam::123456789012:user/bob") is None


def test_reciprocal_quotes_profile_region():
    res = m.RoleResult("app", managed_arns=["arn:aws:iam::1:policy/P"], backup_files=["/dir with space/f.json"])
    cmd = m.reciprocal_command("./rpt.py", "remove", res, "my profile", "us-gov-west-1")
    assert cmd == ["./rpt.py", "restore", "--profile", "my profile", "--region", "us-gov-west-1", "--role", "app",
                   "--policy", "arn:aws:iam::1:policy/P", "--inline-backup", "/dir with space/f.json", "--execute"]


@mock_aws
def test_ticket_recorded_everywhere(capsys, tmp_path):
    iam, arn = _seed()
    rc, out = _run(capsys, "remove", "--role", "app", "--policy", arn, "--inline", "extra",
                   "--ticket", "CHG-1234", "--execute")
    assert rc == 0 and out["ticket"] == "CHG-1234"
    r = out["roles"][0]
    assert json.load(open(r["snapshot_file"]))["ticket"] == "CHG-1234"
    assert json.load(open(r["backup_files"][0]))["ticket"] == "CHG-1234"
    recip = shlex.split(r["reciprocal"])
    assert ["--ticket", "CHG-1234"] == recip[recip.index("--ticket"):recip.index("--ticket") + 2]
    logs = glob.glob(str(tmp_path / "logs" / "role_policy_toggle_*Z_remove_CHG-1234.log"))
    assert len(logs) == 1
    assert all("[ticket=CHG-1234]" in line for line in open(logs[0]).read().splitlines() if re.match(r"\d{4}-", line))


@mock_aws
def test_no_ticket_is_fine(capsys, tmp_path):
    _seed()
    rc, out = _run(capsys, "remove", "--role", "app", "--policy", "AppAccess")
    assert rc == 0 and out["ticket"] is None
    assert "--ticket" not in out["roles"][0]["reciprocal"]
    assert "[ticket=" not in _logs(tmp_path)


@pytest.mark.parametrize("bad", ["has space", "line\nbreak", "trailing\n", "-flag", "x" * 65, ""])
def test_ticket_rejects_unsafe(bad):
    with pytest.raises(SystemExit):
        m.main(["remove", "--role", "app", "--policy", "x", "--ticket", bad], prog="x")


# --------------------------------------------------------------------------- restore provenance


def _remove_app_access(capsys, iam, arn):
    rc, out = _run(capsys, "remove", "--role", "app", "--policy", arn, "--execute")
    assert rc == 0 and _attached(iam) == []
    return out["roles"][0]["snapshot_file"]


@mock_aws
def test_restore_managed_without_snapshot_is_refused(capsys, tmp_path):
    iam, arn = _seed()
    iam.detach_role_policy(RoleName="app", PolicyArn=arn)  # removed outside the tool: no record
    rc, out = _run(capsys, "restore", "--role", "app", "--policy", arn, "--execute")
    assert rc == 1
    assert _attached(iam) == []
    assert out["roles"][0]["failures"] == 1
    assert "REFUSED" in _logs(tmp_path)


@mock_aws
def test_restore_managed_force_attaches_unverified(capsys, tmp_path):
    iam, arn = _seed()
    iam.detach_role_policy(RoleName="app", PolicyArn=arn)
    rc, _ = _run(capsys, "restore", "--role", "app", "--policy", arn, "--force", "--execute")
    assert rc == 0
    assert _attached(iam) == [arn]
    assert "[UNVERIFIED]" in _logs(tmp_path)


@mock_aws
def test_restore_refuses_policy_not_in_removal_snapshot(capsys):
    iam, arn = _seed()
    other = iam.create_policy(PolicyName="Other", PolicyDocument=json.dumps(INLINE_DOC))["Policy"]["Arn"]
    snap = _remove_app_access(capsys, iam, arn)
    rc, out = _run(capsys, "restore", "--role", "app", "--policy", other, "--policy", arn,
                   "--from-snapshot", snap, "--execute")
    assert rc == 1
    assert _attached(iam) == [arn]  # the removed one came back; the never-attached one did not
    assert out["roles"][0]["managed_policies"] == [arn]


@mock_aws
def test_restore_rejects_non_remove_snapshot(capsys):
    iam, arn = _seed()
    snap = _remove_app_access(capsys, iam, arn)
    _, out = _run(capsys, "restore", "--role", "app", "--policy", arn, "--from-snapshot", snap, "--execute")
    restore_snap = out["roles"][0]["snapshot_file"]
    assert restore_snap.endswith("__restore.json")
    iam.detach_role_policy(RoleName="app", PolicyArn=arn)
    with pytest.raises(SystemExit):
        m.main(["restore", "--role", "app", "--policy", arn, "--from-snapshot", restore_snap], prog="x")


@mock_aws
def test_restore_rejects_snapshot_for_other_role(capsys):
    iam, arn = _seed()
    iam.create_role(RoleName="other", AssumeRolePolicyDocument=TRUST)
    snap = _remove_app_access(capsys, iam, arn)
    with pytest.raises(SystemExit):
        m.main(["restore", "--role", "other", "--policy", arn, "--from-snapshot", snap], prog="x")


@mock_aws
def test_dry_run_remove_reciprocal_has_snapshot_placeholder(capsys):
    _seed()
    _, out = _run(capsys, "remove", "--role", "app", "--policy", "AppAccess")
    assert m.DRY_RUN_SNAPSHOT_PLACEHOLDER in out["roles"][0]["reciprocal"]
    assert "--from-snapshot" in out["roles"][0]["reciprocal"]


# --------------------------------------------------------------------------- console colors


def _record(level, msg):
    return logging.LogRecord("role_policy_toggle", level, __file__, 1, msg, None, None)


def test_color_formatter_by_level():
    f = m.ColorFormatter("%(levelname)s %(message)s")
    assert f.format(_record(logging.ERROR, "FAILED x")) == "\033[1;31mERROR FAILED x\033[0m"
    assert f.format(_record(logging.WARNING, "SKIP y")).startswith("\033[33m")
    assert f.format(_record(logging.WARNING, "[RECIPROCAL] undo")).startswith(m.RECIPROCAL_COLOR)
    assert f.format(_record(logging.INFO, "ok")) == "INFO ok"  # INFO stays plain


def test_use_color_modes(monkeypatch):
    class Tty:
        def isatty(self):
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    assert m.use_color("never", Tty()) is False
    assert m.use_color("auto", Tty()) is True
    assert m.use_color("auto", object()) is False  # not a terminal (pipe/file)
    monkeypatch.setenv("NO_COLOR", "1")
    assert m.use_color("auto", Tty()) is False
    assert m.use_color("always", object()) is True


@mock_aws
def test_color_always_colors_console_not_log_file(capsys, tmp_path):
    _seed()
    m.main(["remove", "--role", "app", "--policy", "NotAttached", "--color", "always"], prog="x")
    err = capsys.readouterr().err
    assert "\033[33m" in err  # the SKIP warning is yellow on the console
    assert "\033[" not in _logs(tmp_path)


@mock_aws
def test_color_never_is_plain(capsys):
    _seed()
    m.main(["remove", "--role", "app", "--policy", "NotAttached", "--color", "never"], prog="x")
    assert "\033[" not in capsys.readouterr().err
