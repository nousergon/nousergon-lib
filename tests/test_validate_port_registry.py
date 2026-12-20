"""Synthetic port registry validation cases."""

from pathlib import Path

import pytest

from nousergon_lib.registry_validation import validate_port_registry as v


@pytest.fixture
def tmp_registry(tmp_path):
    def _write(yaml_text: str) -> Path:
        path = tmp_path / "registry.yaml"
        path.write_text(yaml_text)
        return path
    return _write


def _entry(port=8501, service="test.service", status="active", verified="confirmed_unit_file",
           health="/health", proxy=None, owner="test-repo") -> str:
    proxy_line = f"    proxy_domain: {proxy}\n" if proxy else "    proxy_domain: null\n"
    health_line = f"    health_check_path: {health}\n" if health else "    health_check_path: null\n"
    return (
        f"  - port: {port}\n"
        f"    service: {service}\n"
        f"    owner_repo: {owner}\n"
        f"{health_line}"
        f"{proxy_line}"
        f"    status: {status}\n"
        f"    verified: {verified}\n"
    )


def _wrap(*entries: str) -> str:
    body = "".join(entries)
    return (
        "schema_version: 1\n"
        "box:\n"
        "  instance_id: i-test\n"
        "services:\n"
        f"{body}"
    )


def test_rejects_bad_status(tmp_registry):
    path = tmp_registry(_wrap(_entry(status="disabled")))
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_rejects_bad_verified(tmp_registry):
    path = tmp_registry(_wrap(_entry(verified="trust_me_bro")))
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_rejects_out_of_range_port(tmp_registry):
    path = tmp_registry(_wrap(_entry(port=70000)))
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_rejects_missing_required_keys(tmp_registry):
    path = tmp_registry(
        "schema_version: 1\n"
        "box:\n"
        "  instance_id: i-test\n"
        "services:\n"
        "  - port: 8501\n"
        "    service: test.service\n"
    )
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_rejects_port_collision_among_active(tmp_registry):
    path = tmp_registry(
        _wrap(
            _entry(port=8501, service="svc-a.service"),
            _entry(port=8501, service="svc-b.service"),
        )
    )
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_rejects_duplicate_active_service_name(tmp_registry):
    path = tmp_registry(
        _wrap(
            _entry(port=8501, service="dup.service"),
            _entry(port=8502, service="dup.service"),
        )
    )
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_rejects_routed_service_with_no_health_check(tmp_registry):
    path = tmp_registry(
        _wrap(_entry(health=None, proxy="service.example.test"))
    )
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_allows_internal_service_with_no_health_check(tmp_registry):
    path = tmp_registry(_wrap(_entry(health=None, proxy=None)))
    assert v.validate(path) == 0


def test_rejects_missing_registry_file(tmp_path):
    with pytest.raises(SystemExit) as exc:
        v.validate(tmp_path / "does_not_exist.yaml")
    assert exc.value.code == 1


def test_rejects_bad_schema_version(tmp_registry):
    path = tmp_registry(
        "schema_version: 2\n"
        "box:\n"
        "  instance_id: i-test\n"
        "services:\n" + _entry()
    )
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_rejects_empty_services(tmp_registry):
    path = tmp_registry(
        "schema_version: 1\n"
        "box:\n"
        "  instance_id: i-test\n"
        "services: []\n"
    )
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


def test_decommissioned_entry_requires_reason(tmp_registry):
    path = tmp_registry(
        _wrap(_entry())
        + "decommissioned:\n"
        "  - port: 8504\n"
        "    service: old.service\n"
    )
    with pytest.raises(SystemExit) as exc:
        v.validate(path)
    assert exc.value.code == 1


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        pytest.param("- port: 8501", "- port: true", "port must be an int", id="boolean-port"),
        pytest.param("- port: 8501", "- port: '8501'", "port must be an int", id="string-port"),
        pytest.param("    service: test.service", "    service: ''", "service must be", id="empty-service"),
        pytest.param("    owner_repo: test-repo", "    owner_repo: ''", "owner_repo must be", id="empty-owner"),
        pytest.param(
            "    health_check_path: /health",
            "    health_check_path: false",
            "health_check_path must be",
            id="bad-health",
        ),
        pytest.param("    proxy_domain: null", "    proxy_domain: []", "proxy_domain must be", id="bad-proxy"),
        pytest.param("  - port: 8501", "  - bad\n    port: 8501", "YAML parse error", id="invalid-yaml"),
        pytest.param("  instance_id: i-test", "  instance_id: ''", "'box' must be a mapping", id="missing-instance"),
    ],
)
def test_malformed_port_fields_exit_with_a_diagnostic(
    tmp_registry,
    old: str,
    new: str,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_registry(_wrap(_entry()).replace(old, new))
    with pytest.raises(SystemExit) as error:
        v.main(["--registry", str(path)])
    assert error.value.code == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param("[]", "top-level YAML", id="non-mapping"),
        pytest.param(
            "schema_version: 1\nbox: {instance_id: i-test}\nservices: {}",
            "must be a non-empty list",
            id="non-list-services",
        ),
        pytest.param("schema_version: 1\nbox: []", "'box' must be a mapping", id="non-mapping-box"),
        pytest.param(
            "schema_version: 1\nbox: {instance_id: i-test}\nservices: [bad]",
            "services[0] is not a mapping",
            id="non-mapping-service",
        ),
        pytest.param(_wrap(_entry()) + "decommissioned: bad", "must be a list", id="non-list-decommissioned"),
        pytest.param(
            _wrap(_entry()) + "decommissioned: [bad]", "is not a mapping", id="non-mapping-decommissioned-row"
        ),
    ],
)
def test_invalid_port_registry_structure_exits_nonzero(
    tmp_registry,
    text: str,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        v.validate(tmp_registry(text))
    assert error.value.code == 1
    assert message in capsys.readouterr().err


def test_decommissioned_port_does_not_collide_with_active_port(tmp_registry) -> None:
    path = tmp_registry(
        _wrap(_entry(), _entry(service="old.service", status="decommissioned"))
        + "decommissioned: [{service: old.service, reason: replaced}]\n"
    )
    assert v.main(["--registry", str(path)]) == 0
