from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import respx
from httpx import Response
from typer.testing import CliRunner

from zetkin_cli import cli
from zetkin_cli.cli import app
from zetkin_cli.errors import (
    ZetkinAuthError,
    ZetkinConfigError,
    ZetkinHTTPError,
    ZetkinTransportError,
)

runner = CliRunner()


@respx.mock
def test_org_list_outputs_json_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZETKIN_ACCESS_TOKEN", "token")
    respx.get("https://api.zetk.in/v1/orgs").mock(
        return_value=Response(200, json={"data": [{"id": 1, "title": "Org"}]})
    )

    result = runner.invoke(app, ["--output", "json", "org", "list"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["items"][0]["title"] == "Org"


@respx.mock
def test_raw_request_sends_json_and_query(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZETKIN_ACCESS_TOKEN", "token")
    route = respx.post("https://api.zetk.in/v1/orgs/1/search/person?q=x").mock(
        return_value=Response(200, json={"data": [{"id": 2}]})
    )

    result = runner.invoke(
        app,
        [
            "--output",
            "json",
            "request",
            "POST",
            "/orgs/1/search/person",
            "--param",
            "q=x",
            "--data",
            '{"q":"Clara"}',
        ],
    )

    assert result.exit_code == 0, result.output
    assert route.called
    assert route.calls.last.request.headers["Authorization"] == "Bearer token"
    assert json.loads(route.calls.last.request.content) == {"q": "Clara"}


@respx.mock
def test_people_update_accepts_documented_data_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("ZETKIN_ACCESS_TOKEN", "token")
    monkeypatch.delenv("ZETKIN_SESSION_COOKIE", raising=False)
    route = respx.patch("https://api.zetk.in/v1/orgs/1/people/2").mock(
        return_value=Response(
            200, json={"data": {"id": 2, "email": "clara@example.org"}}
        )
    )
    patch_file = tmp_path / "contact-patch.json"
    patch_file.write_text('{"email":"clara@example.org","phone":null}')

    result = runner.invoke(
        app, ["people", "update", "1", "2", "--data", f"@{patch_file}"]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content) == {
        "email": "clara@example.org",
        "phone": None,
    }
    assert json.loads(result.output)["email"] == "clara@example.org"


def test_delete_requires_confirmation_in_noninteractive_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZETKIN_ACCESS_TOKEN", "token")
    result = runner.invoke(app, ["people", "delete", "1", "2"])
    assert result.exit_code != 0


def test_profile_show_contains_no_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ZETKIN_CLIENT_SECRET", "never-print")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    result = runner.invoke(app, ["--output", "json", "profile", "show"])
    assert result.exit_code == 0
    assert "never-print" not in result.output


@respx.mock
def test_session_from_env_verifies_without_using_keyring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("ZETKIN_BASE_URL", raising=False)
    monkeypatch.setenv("ZETKIN_SESSION_COOKIE", "private-session")
    monkeypatch.setenv("ZETKIN_ACCESS_TOKEN", "ignored-token")

    def unexpected_keyring(profile: str) -> None:
        pytest.fail("Browser session authentication should not access the OS keyring")

    monkeypatch.setattr(cli.KeyringTokenStore, "load", unexpected_keyring)
    route = respx.get("https://app.zetkin.org/api/users/me").mock(
        return_value=Response(
            200, json={"data": {"id": 42, "first_name": "Clara", "last_name": "Zetkin"}}
        )
    )

    result = runner.invoke(app, ["auth", "status", "--verify"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["auth_method"] == "browser_session"
    assert payload["read_only"] is True
    assert payload["user"]["id"] == 42
    assert "private-session" not in result.output
    assert route.calls.last.request.headers["cookie"] == "zsid=private-session"
    assert "authorization" not in route.calls.last.request.headers


def test_login_without_configuration_exits_cleanly(tmp_path: Path) -> None:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("ZETKIN_")
    }
    env["XDG_CONFIG_HOME"] = str(tmp_path)

    result = subprocess.run(
        [sys.executable, "-m", "zetkin_cli.cli", "auth", "login"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 3
    assert result.stdout == ""
    assert "Missing OAuth configuration" in result.stderr
    for name in ("ZETKIN_CLIENT_ID", "ZETKIN_CLIENT_SECRET", "ZETKIN_REDIRECT_URI"):
        assert name in result.stderr
    assert "Zetkin Foundation" in result.stderr
    assert "registered callback URL" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (ZetkinHTTPError(401, "Unauthorized"), 4),
        (ZetkinAuthError("Authentication failed"), 3),
        (ZetkinConfigError("Invalid profile"), 3),
        (ZetkinTransportError("Connection failed"), 5),
        (OSError("Cannot read file"), 2),
        (ValueError("Invalid value"), 2),
    ],
)
def test_entrypoint_exits_cleanly_on_expected_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    exit_code: int,
) -> None:
    def fail() -> None:
        raise error

    monkeypatch.setattr(cli, "app", fail)

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == exit_code
    output = capsys.readouterr()
    assert output.out == ""
    assert str(error) in output.err
