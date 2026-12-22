"""Keep a shared, read-only Doppler token for local development in sync with AWS SSM.

Settings come from ``devctl/doppler-local.yaml`` in a managed (private) config repo,
so nothing organisation-specific lives in this repo. The token itself is never
printed, logged or passed on a command line.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from configparser import ConfigParser
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devctl.core.versioning import list_repos
from devctl.utils.notify import send_notification
from devctl.utils.shell import expand_path, get_devctl_home
from devctl.utils.yaml_loader import load_yaml

CONFIG_RELATIVE_PATH = Path("devctl") / "doppler-local.yaml"
SYNC_COMMAND = "devctl local doppler sync"

_PROFILE = "devctl-doppler"
_TOKEN_PREFIX = "dp.sa."
_REMINDER_INTERVAL = 24 * 3600
_AWS_TIMEOUT = 60
_LOGIN_TIMEOUT = 300
# launchd and cron start with a minimal PATH that has no Homebrew directories.
_EXTRA_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin", "/usr/bin")

_FIELD_PATTERNS = {
    "sso_session": r"[\w.-]+",
    "sso_start_url": r"https://[\w./#-]+",
    "sso_region": r"[a-z0-9-]+",
    "sso_account_id": r"\d{12}",
    "sso_role_name": r"[\w+=,.@-]+",
    "ssm_region": r"[a-z0-9-]+",
    "ssm_parameter": r"/[\w./-]+",
    "token_path": r"~/[\w./-]+",
}


class DopplerSyncError(Exception):
    """Sync failed. The message is safe to show and log."""


class LoginRequired(DopplerSyncError):
    """There is no valid SSO session."""


class AccessDenied(DopplerSyncError):
    """Signed in, but not allowed to read the token."""


@dataclass(frozen=True)
class DopplerConfig:
    sso_session: str
    sso_start_url: str
    sso_region: str
    sso_account_id: str
    sso_role_name: str
    ssm_region: str
    ssm_parameter: str
    token_path: str
    auto_enable: bool = False
    auto_enable_marker: str = ""

    @property
    def token_file(self) -> Path:
        return expand_path(self.token_path)

    @property
    def version_file(self) -> Path:
        return self.token_file.with_name(self.token_file.name + ".version")


def load_config() -> DopplerConfig | None:
    """Load settings from the first managed repo that has them, or None."""
    for info in list_repos().values():
        path = Path(info.get("path") or "") / CONFIG_RELATIVE_PATH
        if info.get("path") and path.is_file():
            return _parse_config(load_yaml(path), path)
    return None


def _parse_config(data: Any, path: Path) -> DopplerConfig:
    if not isinstance(data, dict):
        raise DopplerSyncError(f"{path} is not a YAML mapping")
    values = {}
    for name, pattern in _FIELD_PATTERNS.items():
        value = data.get(name)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise DopplerSyncError(f"{path}: missing or invalid '{name}'")
        values[name] = value
    if ".." in Path(values["token_path"]).parts:
        raise DopplerSyncError(f"{path}: missing or invalid 'token_path'")
    return DopplerConfig(
        **values,
        auto_enable=data.get("auto_enable") is True,
        auto_enable_marker=str(data.get("auto_enable_marker") or ""),
    )


# --- local state -----------------------------------------------------------


def _state_path() -> Path:
    return get_devctl_home() / "doppler.json"


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _update_state(**changes: Any) -> None:
    state = {**_load_state(), **changes}
    _state_path().parent.mkdir(parents=True, exist_ok=True)
    _state_path().write_text(json.dumps(state, indent=2))


def set_enabled(enabled: bool) -> None:
    _update_state(enabled=enabled)


def is_enabled(config: DopplerConfig) -> bool:
    """An explicit choice wins; otherwise follow the managed config."""
    choice = _load_state().get("enabled")
    if isinstance(choice, bool):
        return choice
    if not config.auto_enable or not config.auto_enable_marker:
        return False
    try:
        return config.auto_enable_marker in expand_path("~/.zshrc").read_text(errors="replace")
    except OSError:
        return False


def _due(key: str) -> bool:
    """True at most once per reminder interval for each key. Records the attempt."""
    last = _load_state().get(key)
    now = time.time()
    if isinstance(last, (int, float)) and 0 <= now - last < _REMINDER_INTERVAL:
        return False
    _update_state(**{key: now})
    return True


# --- AWS CLI ---------------------------------------------------------------


def _aws_binary() -> str:
    dirs = [str(expand_path(d)) for d in _EXTRA_BIN_DIRS]
    path = os.pathsep.join([os.environ.get("PATH", ""), *dirs])
    aws = shutil.which("aws", path=path)
    if not aws:
        raise DopplerSyncError("AWS CLI v2 not found. Install it (macOS: brew install awscli)")
    return aws


def _write_aws_config(config: DopplerConfig) -> Path:
    """Write a devctl-owned AWS config, so ~/.aws/config is never changed."""
    parser = ConfigParser(interpolation=None)
    parser[f"sso-session {config.sso_session}"] = {
        "sso_start_url": config.sso_start_url,
        "sso_region": config.sso_region,
        "sso_registration_scopes": "sso:account:access",
    }
    parser[f"profile {_PROFILE}"] = {
        "sso_session": config.sso_session,
        "sso_account_id": config.sso_account_id,
        "sso_role_name": config.sso_role_name,
        "region": config.ssm_region,
    }
    path = get_devctl_home() / "aws" / "doppler-config"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        parser.write(f)
    return path


def _aws_env(config_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_") or k == "AWS_CA_BUNDLE"}
    # PyInstaller points the library path at its own bundle; restore the original.
    for name in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        original = env.pop(f"{name}_ORIG", None)
        if original is not None:
            env[name] = original
        elif getattr(sys, "frozen", False):
            env.pop(name, None)
    env.update(
        AWS_CONFIG_FILE=str(config_path),
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        AWS_PAGER="",
    )
    return env


def _run_aws(config: DopplerConfig, args: list[str], timeout: int, show_output: bool = False) -> str:
    command = [_aws_binary(), *args, "--profile", _PROFILE]
    try:
        result = subprocess.run(
            command,
            env=_aws_env(_write_aws_config(config)),
            stdin=subprocess.DEVNULL,
            # show_output leaves stdout on the terminal; never use it for a command
            # whose output holds the token.
            stdout=None if show_output else subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        # "from None": the original exception can carry captured output.
        raise DopplerSyncError(f"aws {args[0]} {args[1]} timed out after {timeout}s") from None
    if result.returncode == 0:
        return result.stdout
    raise _classify_error(result.stderr)


def _classify_error(stderr: str) -> DopplerSyncError:
    text = stderr.lower()
    if "forbiddenexception" in text or "accessdenied" in text or "no access" in text:
        return AccessDenied(
            "signed in, but you do not have access to the Doppler token. Ask the platform team for it"
        )
    if "sso" in text and ("expired" in text or "error loading" in text or "sso login" in text):
        return LoginRequired("AWS SSO login needed")
    if "unauthorizedexception" in text:
        return LoginRequired("AWS SSO login needed")
    last_line = stderr.strip().splitlines()[-1] if stderr.strip() else "unknown error"
    return DopplerSyncError(f"AWS CLI failed: {last_line[:300]}")


def _login(config: DopplerConfig, show_url: bool = False) -> None:
    """Open the browser approval page and wait for the developer.

    show_url prints the AWS CLI output, which has the URL to open by hand when
    no browser opens. The hourly job leaves it off to keep its log clean.
    """
    _run_aws(config, ["sso", "login"], _LOGIN_TIMEOUT, show_output=show_url)


def _remote_version(config: DopplerConfig) -> int:
    """Read only the version: no decryption, so the token does not leave AWS."""
    out = _run_aws(
        config,
        ["ssm", "get-parameter", "--name", config.ssm_parameter]
        + ["--query", "Parameter.Version", "--output", "json"],
        _AWS_TIMEOUT,
    )
    try:
        return int(out)
    except ValueError:
        raise DopplerSyncError("AWS returned an unexpected parameter version") from None


def _fetch_token(config: DopplerConfig) -> tuple[int, str]:
    out = _run_aws(
        config,
        ["ssm", "get-parameter", "--name", config.ssm_parameter, "--with-decryption"]
        + ["--query", "Parameter.{Version:Version,Value:Value}", "--output", "json"],
        _AWS_TIMEOUT,
    )
    try:
        data = json.loads(out)
        version, token = int(data["Version"]), data["Value"].strip()
    except (ValueError, KeyError, TypeError, AttributeError):
        # "from None": a JSON error carries the raw document, which holds the token.
        raise DopplerSyncError("AWS returned an unexpected response") from None
    if not re.fullmatch(re.escape(_TOKEN_PREFIX) + r"\S+", token):
        raise DopplerSyncError(
            "the stored value is not a Doppler service account token; kept the current file"
        )
    return version, token


# --- token file ------------------------------------------------------------


def _write_private(path: Path, content: str) -> None:
    """Write atomically with mode 600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # created as 600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content + "\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _has_token(config: DopplerConfig) -> bool:
    try:
        return config.token_file.stat().st_size > 0
    except OSError:
        return False


def local_version(config: DopplerConfig) -> int | None:
    try:
        return int(config.version_file.read_text())
    except (OSError, ValueError):
        return None


def _sync(config: DopplerConfig, force: bool) -> str:
    current = local_version(config) if _has_token(config) else None
    if not force and current is not None and _remote_version(config) == current:
        return f"token is current (version {current})"
    version, token = _fetch_token(config)
    _write_private(config.token_file, token)
    _write_private(config.version_file, str(version))
    if current == version:
        return f"token downloaded again (version {version})"
    return f"token updated to version {version}"


# --- entry points ----------------------------------------------------------


def force_sync(config: DopplerConfig) -> str:
    """Download the token now, logging in through the browser when needed."""
    try:
        return _sync(config, force=True)
    except LoginRequired:
        _login(config, show_url=True)
        return _sync(config, force=True)


def background_sync() -> str | None:
    """Run from the hourly job. Returns one log line, or None when not in use.

    Never raises, and never opens the browser or notifies more than once a day.
    """
    try:
        config = load_config()
        if config is None or not is_enabled(config):
            return None
        return _background_sync(config)
    except DopplerSyncError as e:
        return f"failed: {e}"
    except Exception as e:
        # The type only: an unexpected message could contain anything.
        return f"failed: {type(e).__name__}"


def _background_sync(config: DopplerConfig) -> str:
    before = local_version(config)
    try:
        message = _sync(config, force=False)
    except LoginRequired as e:
        if _has_token(config):
            # The saved token still works, so do not interrupt with a browser page.
            if _due("last_reminder"):
                send_notification(
                    "devctl", f"AWS login expired. Run '{SYNC_COMMAND}' to keep Doppler in sync."
                )
            return f"skipped: {e}; still using the saved token"
        if not _due("last_login_prompt"):
            return f"skipped: {e}; run: {SYNC_COMMAND}"
        send_notification("devctl", "Approve the AWS login in your browser to set up Doppler.")
        _login(config)
        message = _sync(config, force=False)
    except AccessDenied as e:
        if _due("last_reminder"):
            send_notification("devctl", "No access to the Doppler token. Ask the platform team.")
        return f"skipped: {e}"
    if before is not None and local_version(config) != before:
        send_notification("devctl", "Doppler token updated. Restart your local services.")
    return message
