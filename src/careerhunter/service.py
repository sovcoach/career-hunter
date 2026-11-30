"""Running career-hunter as user LaunchAgents on the always-on Mac (ADR-008, ADR-016).

A *user* LaunchAgent, not a system daemon: the bot reads its token from the login
Keychain, which needs the logged-in user's session.

- The bot's `RunAtLoad` starts it at login. `KeepAlive: {SuccessfulExit: false}`
  restarts it whenever it fails, including a fail-closed refusal because the data
  drive isn't mounted yet. `ThrottleInterval: 60` makes that a retry once a minute,
  not a loop.
- The watch agent runs `careerhunter watch` once per
  `schedule.watcher_interval_minutes` and exits. It has no `KeepAlive`.
- Discovery runs inside the watch agent (#40). The separate discovery agent of
  earlier versions (`org.careerhunter.discover`) is retired: `retire_discovery_agent`
  boots it out and removes its plist, and `careerhunter service install` calls it.
- launchd's own stdout and stderr go to /dev/null. Each command writes its own log,
  into the data folder's logs/, only after the storage guard has passed, so launchd
  never creates a log file under /Volumes while the drive is missing.
- A plist holds the program path and CAREERHUNTER_DATA_DIR, and nothing secret. The
  program is the careerhunter of the venv that runs the install (`program`).
"""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from careerhunter.config import DEFAULT_WATCH_INTERVAL_MINUTES, MIN_WATCH_INTERVAL_MINUTES

LABEL = "org.careerhunter.bot"
WATCH_LABEL = "org.careerhunter.watch"
DISCOVER_LABEL = "org.careerhunter.discover"  # retired; only ever removed now
Runner = Callable[[list[str]], tuple[int, str]]


def run_launchctl(args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"{type(exc).__name__}"
    return proc.returncode, proc.stdout + proc.stderr


def launch_agents_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / "Library" / "LaunchAgents"


def agent_plist_path(label: str, home: Path | None = None) -> Path:
    return launch_agents_dir(home) / f"{label}.plist"


def plist_path(home: Path | None = None) -> Path:
    return agent_plist_path(LABEL, home)


def watch_plist_path(home: Path | None = None) -> Path:
    return agent_plist_path(WATCH_LABEL, home)


def discover_plist_path(home: Path | None = None) -> Path:
    return agent_plist_path(DISCOVER_LABEL, home)


def program() -> Path:
    """The careerhunter entry point of this installation.

    The script beside the running interpreter comes first, so an install always names
    the venv it runs from, even with another careerhunter first on PATH. PATH is only
    the fallback when that script doesn't exist. The interpreter path is not resolved:
    a venv's python is a symlink out of the venv.
    """
    own = Path(sys.executable).with_name("careerhunter")
    if own.exists():
        return own
    found = shutil.which("careerhunter")
    return Path(found) if found else own


def _quiet_paths() -> dict[str, str]:
    # launchd must not create logs itself. A missing drive would otherwise get a file
    # under /Volumes from launchd, before the storage guard can refuse to start.
    return {"StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}


def plist(program_path: Path, data_dir: Path) -> bytes:
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [str(program_path), "bot", "run"],
            "EnvironmentVariables": {"CAREERHUNTER_DATA_DIR": str(data_dir)},
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 60,
            "ProcessType": "Background",
            **_quiet_paths(),
        }
    )


def _interval_plist(
    label: str,
    program_path: Path,
    data_dir: Path,
    command: str,
    minutes: int,
    *,
    minimum: int,
    field: str,
) -> bytes:
    """One run per interval. No KeepAlive, so a finished run waits for the next."""
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < minimum:
        raise ServiceError(f"{field} must be an integer >= {minimum}")
    return plistlib.dumps(
        {
            "Label": label,
            "ProgramArguments": [str(program_path), command],
            "EnvironmentVariables": {"CAREERHUNTER_DATA_DIR": str(data_dir)},
            "RunAtLoad": True,
            "StartInterval": minutes * 60,
            "ProcessType": "Background",
            **_quiet_paths(),
        }
    )


def watch_plist(program_path: Path, data_dir: Path, minutes: int) -> bytes:
    """One watch run per interval. No KeepAlive, so a finished run waits for the next."""
    return _interval_plist(
        WATCH_LABEL,
        program_path,
        data_dir,
        "watch",
        minutes,
        minimum=MIN_WATCH_INTERVAL_MINUTES,
        field="watcher_interval_minutes",
    )


def _domain() -> str:
    return f"gui/{os.getuid()}"


@dataclass(frozen=True)
class ServiceStatus:
    installed: bool
    loaded: bool = False
    running: bool = False
    pid: int | None = None
    last_exit: str | None = None
    # What the loaded agent runs, as launchd reports it: its program and its
    # CAREERHUNTER_DATA_DIR. Labels are per user, not per data folder, so these say
    # which checkout and data folder the agent serves.
    program: str | None = None
    data_dir: str | None = None


_ENVIRONMENT = re.compile(r"^\s*environment = \{\n(.*?)^\s*\}", re.MULTILINE | re.DOTALL)
_DATA_DIR_LINE = re.compile(r"^\s*CAREERHUNTER_DATA_DIR => (.+?)\s*$", re.MULTILINE)


def _print_data_dir(out: str) -> str | None:
    """CAREERHUNTER_DATA_DIR from the job's own `environment` block of `launchctl print`,
    not its `inherited environment` or `default environment`."""
    block = _ENVIRONMENT.search(out)
    found = _DATA_DIR_LINE.search(block.group(1)) if block else None
    return found.group(1) if found else None


def plist_target(label: str, home: Path | None = None) -> tuple[str | None, str | None]:
    """The program and CAREERHUNTER_DATA_DIR an installed plist names; None if unknown."""
    try:
        doc = plistlib.loads(agent_plist_path(label, home).read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None, None
    args = doc.get("ProgramArguments") if isinstance(doc, dict) else None
    env = doc.get("EnvironmentVariables") if isinstance(doc, dict) else None
    program = args[0] if isinstance(args, list) and args and isinstance(args[0], str) else None
    data_dir = env.get("CAREERHUNTER_DATA_DIR") if isinstance(env, dict) else None
    return program, data_dir if isinstance(data_dir, str) else None


def checkout_of(program: str) -> Path | None:
    """The checkout a `<checkout>/.venv/bin/careerhunter` program runs from, or None."""
    path = Path(program)
    if path.parent.name == "bin" and path.parent.parent.name == ".venv":
        return path.parent.parent.parent
    return None


def status(
    runner: Runner | None = None,
    home: Path | None = None,
    *,
    label: str = LABEL,
) -> ServiceStatus:
    runner = runner or run_launchctl
    if not agent_plist_path(label, home).is_file():
        return ServiceStatus(installed=False)
    code, out = runner(["print", f"{_domain()}/{label}"])
    if code != 0:
        return ServiceStatus(installed=True)
    pid = re.search(r"^\s*pid = (\d+)", out, re.MULTILINE)
    exit_code = re.search(r"^\s*last exit code = (.+)$", out, re.MULTILINE)
    program_line = re.search(r"^\s*program = (.+?)\s*$", out, re.MULTILINE)
    return ServiceStatus(
        installed=True,
        loaded=True,
        running=bool(re.search(r"^\s*state = running", out, re.MULTILINE)),
        pid=int(pid.group(1)) if pid else None,
        last_exit=exit_code.group(1).strip() if exit_code else None,
        program=program_line.group(1) if program_line else None,
        data_dir=_print_data_dir(out),
    )


class ServiceError(Exception):
    """A launchd step failed. The message is user-facing."""


class AlreadyInstalled(ServiceError):
    """Both agents' plists exist already, so there is nothing to install."""


_DISABLED_LINE = re.compile(r'^\s*"([^"]+)"\s*=>\s*(disabled|enabled|true|false)\s*$', re.MULTILINE)


def disabled_labels(runner: Runner | None = None) -> set[str] | None:
    """The labels launchd has disabled in this user's domain, or None when it can't say.

    Reads `launchctl print-disabled gui/<uid>`, in either of its forms:
    `"label" => disabled|enabled` or `"label" => true|false`, where true is disabled.
    A disabled label outlasts `uninstall`: only `launchctl enable` clears it.
    """
    runner = runner or run_launchctl
    code, out = runner(["print-disabled", _domain()])
    if code != 0:
        return None
    return {
        match.group(1)
        for match in _DISABLED_LINE.finditer(out)
        if match.group(2) in ("disabled", "true")
    }


def enable_command(label: str) -> str:
    """The exact command that clears launchd's disabled override for `label`."""
    return f"launchctl enable {_domain()}/{label}"


def _refuse_disabled(labels: list[str], runner: Runner) -> None:
    """Stop before anything is written when launchd has disabled a label to install."""
    disabled = disabled_labels(runner) or set()
    found = [label for label in labels if label in disabled]
    if not found:
        return
    names = " and ".join(found)
    verb = "is" if len(found) == 1 else "are"
    commands = "; ".join(enable_command(label) for label in found)
    raise ServiceError(
        f"{names} {verb} disabled in launchd. Run: {commands}, then careerhunter service install"
    )


def _install_one(path: Path, body: bytes, runner: Runner) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.chmod(path, 0o644)  # launchd requires the plist not be group- or world-writable
    code, _out = runner(["bootstrap", _domain(), str(path)])
    if code != 0:
        path.unlink()
        # launchctl's own text is not passed on: it can suggest running as root, which
        # never helps a user agent.
        message = f"launchctl bootstrap failed ({code})"
        if code == 5:
            message += f". Check launchctl print-disabled {_domain()} for {path.stem}"
        raise ServiceError(message)


def install(
    data_dir: Path,
    *,
    program_path: Path | None = None,
    runner: Runner | None = None,
    home: Path | None = None,
    watch_interval_minutes: int = DEFAULT_WATCH_INTERVAL_MINUTES,
) -> list[Path]:
    """Install whichever of the bot and watch agents is missing.

    A label launchd has disabled stops the install before any plist is written, with
    the exact `launchctl enable` command. It is never enabled here.
    """
    runner = runner or run_launchctl
    binary = program_path or program()
    # Build every body before writing so a bad interval leaves nothing new behind.
    planned = [
        (plist_path(home), plist(binary, data_dir)),
        (watch_plist_path(home), watch_plist(binary, data_dir, watch_interval_minutes)),
    ]
    missing = [(path, body) for path, body in planned if not path.exists()]
    if not missing:
        names = " and ".join(path.name for path, _body in planned)
        raise AlreadyInstalled(f"{names} already exist; run: careerhunter service uninstall")
    _refuse_disabled([path.stem for path, _body in missing], runner)
    made: list[Path] = []
    for path, body in missing:
        _install_one(path, body, runner)
        made.append(path)
    return made


def retire_discovery_agent(runner: Runner | None = None, home: Path | None = None) -> Path | None:
    """Boot out and remove the separate discovery agent of earlier versions, if any.

    Returns the plist removed, or None when there was none. A bootout that fails (the
    agent was not loaded) still removes the plist, so launchd never loads it again.
    """
    runner = runner or run_launchctl
    path = discover_plist_path(home)
    if not path.exists():
        return None
    runner(["bootout", f"{_domain()}/{DISCOVER_LABEL}"])
    path.unlink()
    return path


def uninstall(runner: Runner | None = None, home: Path | None = None) -> bool:
    """Stop the installed agents and remove their plists. False if none were."""
    runner = runner or run_launchctl
    removed = False
    for label in (LABEL, WATCH_LABEL, DISCOVER_LABEL):
        path = agent_plist_path(label, home)
        if not path.exists():
            continue
        runner(["bootout", f"{_domain()}/{label}"])  # fine if it wasn't loaded
        path.unlink()
        removed = True
    return removed
