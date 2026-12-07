"""moto-backed tests. Run: pip install "moto>=5.0.20" pytest && pytest -q"""
from __future__ import annotations

import boto3
import pytest
from moto import mock_aws
from openpyxl import load_workbook

import ps_group_map as m

REGION = "us-east-1"


def _seed():
    sso = boto3.client("sso-admin", region_name=REGION)
    ids = boto3.client("identitystore", region_name=REGION)
    inst = sso.list_instances()["Instances"][0]
    iarn, store = inst["InstanceArn"], inst["IdentityStoreId"]

    g1 = ids.create_group(IdentityStoreId=store, DisplayName="Admins")["GroupId"]
    g2 = ids.create_group(IdentityStoreId=store, DisplayName="devs")["GroupId"]

    ps_admin = sso.create_permission_set(InstanceArn=iarn, Name="AdministratorAccess")["PermissionSet"]["PermissionSetArn"]
    sso.create_permission_set(InstanceArn=iarn, Name="Unused")

    for acct, gid in [("111111111111", g1), ("222222222222", g2), ("222222222222", g1)]:
        sso.create_account_assignment(
            InstanceArn=iarn, TargetId=acct, TargetType="AWS_ACCOUNT",
            PermissionSetArn=ps_admin, PrincipalType="GROUP", PrincipalId=gid,
        )
    return ps_admin


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def test_xlsx_formula_names_stay_text(tmp_path):
    row = m.PermissionSetRow("Evil", "ps-1", "arn:x/ps-1", groups=["=1+1"])
    x = tmp_path / "f.xlsx"
    m.write_xlsx(str(x), [row], ", ", True)
    cell = load_workbook(x).active["A2"]
    assert cell.value == "=1+1"
    assert cell.data_type == "s"


@mock_aws
def test_get_account_id_uses_caller_identity():
    assert m.get_account_id(boto3.Session(region_name=REGION)) == "123456789012"


@mock_aws
def test_rows_and_outputs(tmp_path, monkeypatch):
    ps_admin = _seed()
    # moto only reports provisioned accounts for its own account, so feed the seeded target accounts directly.
    monkeypatch.setattr(m, "list_provisioned_accounts", lambda sso, iarn, arn: iter(["111111111111", "222222222222"] if arn == ps_admin else []))
    _, rows = m.build_rows(boto3.Session(region_name=REGION), None)

    assert [r.permission_set_name for r in rows] == ["AdministratorAccess", "Unused"]
    admin = rows[0]
    assert admin.groups == ["Admins", "devs"]  # deduped across accounts, case-insensitive sort
    assert admin.permission_set_id == ps_admin.rsplit("/", 1)[-1]
    assert admin.permission_set_id.startswith("ps-")
    assert admin.row(", ") == ["Admins, devs", "AdministratorAccess", admin.permission_set_id]
    assert rows[1].groups == []

    x = tmp_path / "out.xlsx"
    h = tmp_path / "out.html"
    m.write_xlsx(str(x), rows, ", ", True)
    m.write_html(str(h), rows, ", ", True, "arn:test")

    ws = load_workbook(x).active
    assert [c.value for c in ws[1]] == ["Groups", "PermissionSetName", "PermissionSetId"]
    assert [c.value for c in ws[2]] == ["Admins, devs", "AdministratorAccess", admin.permission_set_id]
    assert ws.max_column == 3
    assert "AdministratorAccess" in h.read_text()
