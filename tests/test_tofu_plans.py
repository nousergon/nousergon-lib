"""Exercise the CLI with saved-plan JSON, without AWS or OpenTofu."""

import json
import subprocess
import sys

import pytest

from nousergon_lib import tofu_plans


def resource(kind, name, values, *, module="", mode="managed"):
    prefix = f"{module}." if module else ""
    if mode == "data":
        prefix += "data."
    return {"address": f"{prefix}{kind}.{name}", "mode": mode, "type": kind, "values": values}


def saved_plan(*resources, children=(), changes=()):
    return {
        "format_version": "1.2",
        "planned_values": {"root_module": {"resources": resources, "child_modules": children}},
        "resource_changes": changes,
    }


def write_plan(tmp_path, document, name="plan.json"):
    path = tmp_path / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return str(path)


def policy_of_length(length):
    # Whitespace outside strings does not count; inside a string it does.
    empty = '{"Statement":[{"Sid":""}]}'
    sid = 'a\\" b' + "x" * (length - len(empty) - len('a\\" b'))
    return f'{{\n  "Statement": [ {{ "Sid": "{sid}" }} ]\n}}'


@pytest.fixture(autouse=True)
def plain_output(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def test_a_secret_in_a_functions_settings_is_refused_by_name_only(tmp_path, capsys):
    names = ["API_KEY", "API_TOKEN", "APP_SECRET", "PASSWORD", "APP_DSN", "DATABASE_URL"]
    values = {"environment": [{"variables": dict.fromkeys([*names, "KEY_ID"], "do not print me")}]}
    root = resource("aws_lambda_function", "root", values)
    child = resource("aws_lambda_function", "nested", values, module="module.outer.module.inner[0]")
    plan = saved_plan(
        root,
        children=[
            {
                "address": "module.outer",
                "child_modules": [{"address": "module.outer.module.inner[0]", "resources": [child]}],
            }
        ],
    )

    assert tofu_plans.main([write_plan(tmp_path, plan)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{item['address']} holds {name}" for item in (root, child) for name in names
    ]


@pytest.mark.parametrize(
    ("length", "status", "output"),
    [
        (5200, 1, "example-role has 10400 of 10240 characters\n"),
        (4900, 0, "warning: example-role has 9800 of 10240 characters\n"),
        (3000, 0, ""),
    ],
)
def test_a_roles_policies_count_together(tmp_path, capsys, length, status, output):
    values = {"id": "same-id", "role": "example-role", "policy": policy_of_length(length)}
    root = resource("aws_iam_role_policy", "first", values)
    child = resource("aws_iam_role_policy", "second", values, module="module.child")
    plan = saved_plan(root, children=[{"address": "module.child", "resources": [child]}])

    assert tofu_plans.main([write_plan(tmp_path, plan)]) == status
    assert capsys.readouterr().out == output


@pytest.mark.parametrize(
    ("length", "status", "prefix"), [(5836, 0, None), (5837, 0, "warning: "), (6144, 0, "warning: "), (6145, 1, "")]
)
def test_a_standalone_iam_policy_uses_its_own_limit(tmp_path, capsys, length, status, prefix):
    item = resource("aws_iam_policy", "example", {"policy": policy_of_length(length)})
    assert tofu_plans.main([write_plan(tmp_path, saved_plan(item))]) == status
    expected = "" if prefix is None else f"{prefix}{item['address']} has {length} of 6144 characters\n"
    assert capsys.readouterr().out == expected


def test_the_same_thing_declared_twice_is_refused(tmp_path, capsys):
    values = {"id": "same", "bucket": "example", "region": "example-region"}
    first = resource("aws_s3_bucket", "first", values)
    second = resource("aws_s3_bucket", "second", values, module='module.child["key"]')
    other = resource("aws_s3_bucket", "other", {**values, "region": "another-region"})
    data = resource("aws_s3_bucket", "lookup", values, mode="data")
    no_id = [resource("aws_s3_bucket", name, {"bucket": "example"}) for name in ("one", "two")]
    attachments = [resource("aws_iam_role_policy_attachment", name, {"id": "attachment"}) for name in ("one", "two")]
    plan = saved_plan(
        first,
        other,
        data,
        *no_id,
        *attachments,
        children=[
            {"address": 'module.child["key"]', "resources": [second]},
        ],
    )

    assert tofu_plans.main([write_plan(tmp_path, plan)]) == 1
    assert capsys.readouterr().out == f"{first['address']} and {second['address']} declare the same resource\n"


def test_a_policy_that_is_not_known_yet_is_a_warning(tmp_path, capsys):
    module = 'module.child["key"]'
    item = resource("aws_iam_role_policy", "example", {"role": "example-role"}, module=module)
    changes = [{"address": item["address"], "change": {"after_unknown": {"policy": True}}}]
    plan = saved_plan(children=[{"address": module, "resources": [item]}], changes=changes)

    assert tofu_plans.main([write_plan(tmp_path, plan)]) == 0
    assert capsys.readouterr().out == f"warning: {item['address']} policy is not known yet\n"


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        "not JSON: do not print me",
        '{"format_version":"1.2"}',
        '{"planned_values":{}}',
        '{"format_version":"2.0","planned_values":{}}',
        '{"format_version":"1.2","planned_values":null}',
        '{"format_version":"1.2","planned_values":{"root_module":null}}',
        '{"format_version":"1.2","planned_values":{"root_module":{"resourcez":[]}}}',
    ],
)
def test_a_file_that_is_no_plan_is_never_a_pass(tmp_path, capsys, raw):
    path = tmp_path / "plan.json"
    path.write_text(raw, encoding="utf-8")

    assert tofu_plans.main([str(path)]) == 2
    out = capsys.readouterr().out
    assert out.startswith("plan 1 could not be checked: ValidationError at ")
    assert "do not print me" not in out


@pytest.mark.parametrize("values", [{}, {"policy": "broken JSON: do not print me"}, {"policy": "null"}])
def test_a_missing_or_malformed_policy_does_not_pass_as_zero_characters(tmp_path, capsys, values):
    item = resource("aws_iam_policy", "example", values)
    function = resource("aws_lambda_function", "example", {"environment": [{"variables": {"API_KEY": "hidden"}}]})
    assert tofu_plans.main([write_plan(tmp_path, saved_plan(item, function))]) == 2
    error, refusal = capsys.readouterr().out.splitlines()
    assert error.startswith("plan 1 could not be checked: ")
    assert "do not print me" not in error
    assert refusal == f"{function['address']} holds API_KEY"


def test_the_cli_reports_all_files_even_if_one_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    item = resource("aws_lambda_function", "example", {"environment": [{"variables": {"API_KEY": "hidden"}}]})
    warn = resource("aws_iam_policy", "example", {"policy": policy_of_length(6000)})
    first = write_plan(tmp_path, saved_plan(item, warn), "first.json")
    last = write_plan(tmp_path, saved_plan(item), "last.json")

    result = subprocess.run(
        [sys.executable, "-m", "nousergon_lib.tofu_plans", first, str(tmp_path / "missing.json"), last],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    lines = result.stdout.splitlines()
    assert len(lines) == 4
    assert lines[0] == lines[3] == f"::error::{item['address']} holds API_KEY"
    assert lines[1] == f"::warning::{warn['address']} has 6000 of 6144 characters"
    assert lines[2].startswith("::error::plan 2 could not be checked: FileNotFoundError at ")
    assert result.stderr == ""


def test_an_empty_plan_without_a_root_module_passes(tmp_path, capsys):
    plan = {"format_version": "1.2", "planned_values": {}}
    assert tofu_plans.main([write_plan(tmp_path, plan)]) == 0
    assert capsys.readouterr().out == ""


def test_resources_in_different_plans_are_not_duplicates(tmp_path, capsys):
    item = resource("aws_s3_bucket", "example", {"id": "example"})
    paths = [write_plan(tmp_path, saved_plan(item), name) for name in ("first.json", "second.json")]
    assert tofu_plans.main(paths) == 0
    assert capsys.readouterr().out == ""


ALLOWED = "s3://example/do not print:me=1"


def function_with(value, name="example", *, module="", setting="LIST_KEY"):
    return resource("aws_lambda_function", name, {"environment": [{"variables": {setting: value}}]}, module=module)


def allow(item, value=ALLOWED, name="LIST_KEY"):
    return ["--allow", f"{item['address']}:{name}={value}"]


def test_an_allowed_harmless_setting_is_still_refused(tmp_path, capsys):
    # The index holds what separates the parts of the option.
    module = 'module.child["a:B=\\"c"]'
    item = function_with(ALLOWED, module=module)
    paths = [
        write_plan(tmp_path, saved_plan(), "empty.json"),
        write_plan(tmp_path, saved_plan(children=[{"address": module, "resources": [item]}])),
    ]
    assert tofu_plans.main([*allow(item), *allow(item), *paths]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("planned", ["do not print me", ALLOWED + " ", "", None, 1])
def test_an_allowance_passes_a_setting_whose_value_has_changed(tmp_path, capsys, planned):
    item = function_with(planned)
    assert tofu_plans.main([*allow(item), write_plan(tmp_path, saved_plan(item))]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{item['address']} holds LIST_KEY",
        f"allowance {item['address']}:LIST_KEY is not used",
    ]


def test_an_allowance_passes_another_function_or_another_setting(tmp_path, capsys):
    allowed, other = function_with(ALLOWED), function_with(ALLOWED, "other")
    renamed = function_with(ALLOWED, "renamed", setting="OTHER_KEY")
    assert tofu_plans.main([*allow(allowed), write_plan(tmp_path, saved_plan(allowed, other, renamed))]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{other['address']} holds LIST_KEY",
        f"{renamed['address']} holds OTHER_KEY",
    ]


def test_an_old_allowance_stays_behind_unseen(tmp_path, capsys):
    item = function_with(ALLOWED)
    # OpenTofu leaves a value that it does not know yet out of the planned values.
    item["values"]["environment"][0]["variables"] = {}
    path = write_plan(tmp_path, saved_plan(item))
    assert tofu_plans.main([path, *allow(item)]) == 1
    assert capsys.readouterr().out == f"allowance {item['address']}:LIST_KEY is not used\n"
    assert tofu_plans.main([path, str(tmp_path / "missing.json"), *allow(item)]) == 2
    assert "is not used" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("unknown", "status", "message"),
    [
        (True, 1, "{} LIST_KEY is not known yet\n"),
        ({"environment": True}, 1, "{} LIST_KEY is not known yet\n"),
        ({"environment": [{"variables": True}]}, 1, "{} LIST_KEY is not known yet\n"),
        ({"environment": [{"variables": {"LIST_KEY": True}}]}, 1, "{} LIST_KEY is not known yet\n"),
        ({"environment": [{"variables": {"OTHER": True}}], "arn": True}, 0, ""),
        ({"environment": "do not print me"}, 2, "plan 2 could not be checked: ValidationError at "),
    ],
)
def test_an_allowance_used_in_one_plan_passes_an_unknown_value_in_another(tmp_path, capsys, unknown, status, message):
    item = function_with(ALLOWED)
    later = {**item, "values": {"environment": [{"variables": {}}]}}
    changes = [{"address": item["address"], "change": {"after_unknown": unknown}}]
    paths = [
        write_plan(tmp_path, saved_plan(item), "known.json"),
        write_plan(tmp_path, saved_plan(later, changes=changes)),
    ]
    assert tofu_plans.main([*allow(item), *paths]) == status
    out = capsys.readouterr().out
    assert out.startswith(message.format(item["address"])) and len(out.splitlines()) == bool(message)
    assert "do not print me" not in out


@pytest.mark.parametrize(
    "text",
    [
        "a.b.KEY=do not print me:part=1",
        'a["x.b:KEY=1',
        "a:KEY=1",
        "do not print me",
        "a.b:KEY",
        "a.b=do not print me",
        ":KEY=x",
        "a.b:=x",
        "a.b:K-Y=x",
    ],
)
def test_a_misspelled_allowance_is_ignored_or_printed(tmp_path, capsys, text):
    with pytest.raises(SystemExit) as stop:
        tofu_plans.main(["--allow", text, write_plan(tmp_path, saved_plan())])
    assert stop.value.code == 2
    assert capsys.readouterr().err.endswith("argument --allow: expected ADDRESS:NAME=VALUE\n")
