"""Tests for the local Doppler token sync. A fake `aws` executable stands in for AWS."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from devctl.cli.main import cli
from devctl.core import doppler_token as dt

TOKEN = "dp.sa.fake-token-for-tests"
CONFIG = """\
sso_session: example
sso_start_url: https://example.awsapps.com/start
sso_region: us-east-1
sso_account_id: "123456789012"
sso_role_name: ExampleRole
ssm_region: us-east-1
ssm_parameter: /example/token
token_path: ~/.config/example/token
"""

# Behaviour is driven by files in $FAKE_AWS_DIR; every call is recorded.
FAKE_AWS = f"""#!{sys.executable}
import json, os, pathlib, sys
d = pathlib.Path({{dir!r}})
args = sys.argv[1:]
with open(d / "calls", "a") as f:
    f.write(json.dumps({{{{"args": args, "env": dict(os.environ)}}}}) + "\\n")
if args[:2] == ["sso", "login"]:
    print("Open https://example.awsapps.com/authorize", flush=True)
    (d / "error").unlink(missing_ok=True)
    sys.exit(0)
if (d / "error").exists():
    sys.exit((d / "error").read_text())
version = int((d / "version").read_text())
if "--with-decryption" in args:
    print(json.dumps({{{{"Version": version, "Value": (d / "value").read_text()}}}}))
else:
    print(version)
"""


class FakeAws:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.dir = home / "fake"
        self.token_file = home / ".config/example/token"

    def set(self, name: str, value: str) -> None:
        (self.dir / name).write_text(value)

    @property
    def calls(self) -> list[dict]:
        path = self.dir / "calls"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def count(self, word: str) -> int:
        return sum(word in c["args"] for c in self.calls)


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeAws:
    fake = FakeAws(tmp_path)
    fake.dir.mkdir()
    fake.set("version", "2")
    fake.set("value", TOKEN)
    binary = fake.dir / "aws"
    binary.write_text(FAKE_AWS.format(dir=str(fake.dir)))
    binary.chmod(0o755)

    kit = tmp_path / "kit"
    (kit / "devctl").mkdir(parents=True)
    (kit / dt.CONFIG_RELATIVE_PATH).write_text(CONFIG)
    (tmp_path / ".devctl").mkdir()
    state = {"repos": {"kit": {"url": "u", "path": str(kit)}}}
    (tmp_path / ".devctl/state.json").write_text(json.dumps(state))

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(fake.dir))
    monkeypatch.setenv("DEVCTL_SKIP_AUTO_UPDATE", "1")
    monkeypatch.setenv("AWS_PROFILE", "someone-elses-profile")
    fake.notifications = []
    monkeypatch.setattr(dt, "send_notification", lambda t, b: fake.notifications.append(b))
    return fake


def _run(*args: str):
    return CliRunner().invoke(cli, ["local", "doppler", *args])


def _enable_with_token() -> None:
    assert _run("sync").exit_code == 0


def test_sync_writes_private_token_and_enables(aws: FakeAws) -> None:
    result = _run("sync")
    assert result.exit_code == 0, result.output
    assert aws.token_file.read_text() == TOKEN + "\n"
    assert stat.S_IMODE(aws.token_file.stat().st_mode) == 0o600
    assert dt.is_enabled(dt.load_config())
    assert TOKEN not in result.output
    assert sorted(p.name for p in aws.token_file.parent.iterdir()) == ["token", "token.version"]


def test_sync_downloads_even_when_version_is_unchanged(aws: FakeAws) -> None:
    _enable_with_token()
    aws.token_file.write_text("corrupted")
    assert "downloaded again" in _run("sync").output
    assert aws.token_file.read_text() == TOKEN + "\n"


def test_sync_logs_in_when_session_expired(aws: FakeAws) -> None:
    aws.set("error", "Error when retrieving token from sso: Token has expired and refresh failed")
    assert _run("sync").exit_code == 0
    assert aws.count("login") == 1
    assert aws.token_file.exists()


def test_only_manual_sync_shows_the_login_url(aws: FakeAws, capfd: pytest.CaptureFixture) -> None:
    aws.set("error", "Error loading SSO Token: Token for example does not exist")
    dt.set_enabled(True)
    dt.background_sync()
    assert aws.count("login") == 1
    assert "authorize" not in capfd.readouterr().out

    aws.set("error", "Error loading SSO Token: Token for example does not exist")
    dt.force_sync(dt.load_config())
    out = capfd.readouterr().out
    assert "https://example.awsapps.com/authorize" in out
    assert TOKEN not in out


def test_sync_without_access_does_not_login(aws: FakeAws) -> None:
    aws.set("error", "An error occurred (ForbiddenException) when calling GetRoleCredentials: No access")
    result = _run("sync")
    assert result.exit_code == 1
    assert "do not have access" in result.output
    assert aws.count("login") == 0


def test_bad_value_keeps_current_file_and_is_not_shown(aws: FakeAws) -> None:
    _enable_with_token()
    aws.set("value", "wrong-secret")
    result = _run("sync")
    assert result.exit_code == 1
    assert "wrong-secret" not in result.output
    assert aws.token_file.read_text() == TOKEN + "\n"


def test_aws_runs_isolated_from_user_config(aws: FakeAws) -> None:
    _enable_with_token()
    env = aws.calls[0]["env"]
    assert "AWS_PROFILE" not in env
    assert env["AWS_CONFIG_FILE"].startswith(str(aws.home / ".devctl"))
    assert not (aws.home / ".aws").exists()


def test_background_is_off_by_default(aws: FakeAws) -> None:
    assert dt.background_sync() is None
    assert aws.calls == []


def test_background_auto_enable_needs_marker(aws: FakeAws) -> None:
    path = aws.home / "kit" / dt.CONFIG_RELATIVE_PATH
    path.write_text(CONFIG + "auto_enable: true\nauto_enable_marker: EXAMPLE_HOST\n")
    assert dt.background_sync() is None
    (aws.home / ".zshrc").write_text("export EXAMPLE_HOST=x\n")
    assert "version 2" in dt.background_sync()
    assert _run("disable").exit_code == 0
    assert dt.background_sync() is None
    assert aws.token_file.exists()


def test_background_downloads_only_on_new_version(aws: FakeAws) -> None:
    _enable_with_token()
    assert "current" in dt.background_sync()
    assert aws.count("--with-decryption") == 1
    aws.set("version", "3")
    aws.set("value", TOKEN + "-new")
    assert "version 3" in dt.background_sync()
    assert aws.token_file.read_text() == TOKEN + "-new\n"
    assert any("Restart" in n for n in aws.notifications)


def test_background_expired_login_keeps_token_and_reminds_once(aws: FakeAws) -> None:
    _enable_with_token()
    aws.set("error", "Error loading SSO Token: Token for example does not exist")
    assert "still using the saved token" in dt.background_sync()
    dt.background_sync()
    assert aws.count("login") == 0
    assert len(aws.notifications) == 1
    assert aws.token_file.read_text() == TOKEN + "\n"


def test_background_without_token_opens_login_once_a_day(
    aws: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    dt.set_enabled(True)
    logins = []

    def abandoned_login(config) -> None:
        logins.append(1)
        raise dt.DopplerSyncError("aws sso login timed out")

    monkeypatch.setattr(dt, "_login", abandoned_login)
    aws.set("error", "Error loading SSO Token: Token for example does not exist")
    assert "failed" in dt.background_sync()
    assert dt.SYNC_COMMAND in dt.background_sync()
    assert len(logins) == 1


def test_background_never_raises_or_leaks(aws: FakeAws, monkeypatch: pytest.MonkeyPatch) -> None:
    dt.set_enabled(True)

    def boom(*_args, **_kwargs):
        raise RuntimeError(TOKEN)

    monkeypatch.setattr(dt, "_sync", boom)
    assert dt.background_sync() == "failed: RuntimeError"


def test_hourly_job_logs_doppler_line(aws: FakeAws, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_with_token()
    monkeypatch.setattr("devctl.core.config_sync.perform_config_sync", lambda **_: [])
    result = CliRunner().invoke(cli, ["ai-kit", "sync", "--background"])
    assert result.exit_code == 0
    assert "devctl local doppler: token is current (version 2)" in result.output


@pytest.mark.parametrize(
    "old, new",
    [
        ("token_path: ~/.config/example/token", "token_path: /etc/passwd"),
        ("token_path: ~/.config/example/token", "token_path: ~/../x/token"),
        ("sso_role_name: ExampleRole", 'sso_role_name: "a\\ncredential_process = x"'),
    ],
)
def test_unsafe_config_is_rejected(aws: FakeAws, old: str, new: str) -> None:
    (aws.home / "kit" / dt.CONFIG_RELATIVE_PATH).write_text(CONFIG.replace(old, new))
    result = _run("sync")
    assert result.exit_code == 1
    assert "missing or invalid" in result.output
    assert aws.calls == []


def test_missing_config_and_missing_aws(aws: FakeAws, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dt, "_EXTRA_BIN_DIRS", ())
    monkeypatch.setenv("PATH", str(aws.home))
    assert "AWS CLI v2 not found" in _run("sync").output
    os.unlink(aws.home / "kit" / dt.CONFIG_RELATIVE_PATH)
    assert "no managed repo has" in _run("status").output
    assert dt.background_sync() is None
