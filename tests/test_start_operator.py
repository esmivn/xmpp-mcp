"""docs/operator/start-operator.sh against a fake `claude`, in a real tmux/screen
session (skipped when neither is installed). Run with /bin/bash: macOS
launchd runs the script with bash 3.2."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "docs" / "operator" / "start-operator.sh"

pytestmark = pytest.mark.skipif(
    not (shutil.which("tmux") or shutil.which("screen")) or os.name == "nt",
    reason="needs tmux or screen",
)

# Behaves like Claude Code 2.1.336 where it matters: the channels option is
# variadic (untagged words after it are an error), the confirmation prompt
# ignores keys pressed before it listens (fake-enters: how many it needs), and
# fake-mode selects a broken start.
FAKE_CLAUDE = r"""#!/bin/bash
printf '%s\n' "$@" > claude-args.txt
env > claude-env.txt
case "$(cat fake-mode 2>/dev/null)" in
  exit) echo "error: --dangerously-load-development-channels entries must be tagged: $2" >&2; exit 1 ;;
  login) echo "Select login method:"; sleep 120; exit 0 ;;
esac
seen=0
for a in "$@"; do
  [ "$a" = -- ] && break
  if [ "$seen" = 1 ]; then
    case "$a" in
      server:*|plugin:*) ;;
      *) echo "--dangerously-load-development-channels entries must be tagged: $a" >&2; exit 1 ;;
    esac
  fi
  [ "$a" = --dangerously-load-development-channels ] && seen=1
done
echo "WARNING: Loading development channels"
need=$(cat fake-enters 2>/dev/null || echo 1)
n=0
while IFS= read -r _; do n=$((n + 1)); [ "$n" -ge "$need" ] && break; done
printf '\033[2J\033[H'
echo "ready after $n"
echo "$n" > enters.txt
sleep 120
"""


@pytest.fixture
def op(tmp_path: Path) -> Iterator[Path]:
    folder = tmp_path / "xmpp-operator"
    folder.mkdir()
    shutil.copy2(SCRIPT, folder / "start-operator.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)
    (folder / ".path").write_text(f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin\n")
    yield folder
    _run(folder, "--stop")


def _env() -> dict[str, str]:
    return {
        "HOME": os.environ.get("HOME", "/tmp"),
        "PATH": "/usr/bin:/bin",  # like launchd/cron; the script reads .path
        "TERM": "xterm-256color",
        "CLAUDECODE": "1",  # inherited markers must not reach claude
    }


_SESSION = f"xmpp-op-test-{uuid.uuid4().hex[:8]}"


def _run(folder: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    env = _env() | {"XMPP_OPERATOR_SESSION": _SESSION}
    return subprocess.run(
        ["/bin/bash", str(folder / "start-operator.sh"), *args],
        env=env, capture_output=True, text=True, timeout=timeout, check=False,
    )


def _log(folder: Path) -> str:
    path = folder / "supervisor.log"
    return path.read_text() if path.exists() else ""


def _wait_file(path: Path, timeout: float = 15) -> str:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.3)
    raise AssertionError(f"{path.name} never appeared")


def test_prompt_is_not_read_as_a_channel_entry(op: Path) -> None:
    r = _run(op, "--bg")
    assert r.returncode == 0, r.stderr + _log(op)
    assert _wait_file(op / "enters.txt") == "1"
    args = (op / "claude-args.txt").read_text().splitlines()
    assert args[:3] == ["--dangerously-load-development-channels", "server:xmpp", "--"]
    assert args[3].startswith("Start operator duty") and len(args) == 4
    env = (op / "claude-env.txt").read_text()
    assert "MCP_PROTOCOL_NEGOTIATION=legacy" in env and "CLAUDECODE=" not in env
    assert "STOPPED" not in _log(op)


def test_enter_is_pressed_again_while_the_prompt_stays_open(op: Path) -> None:
    (op / "fake-enters").write_text("2")
    r = _run(op, "--bg")
    assert r.returncode == 0, r.stderr + _log(op)
    assert _wait_file(op / "enters.txt") == "2"
    assert "development-channels prompt still open after Enter (1)" in _log(op)


def test_claude_exiting_at_once_is_reported(op: Path) -> None:
    (op / "fake-mode").write_text("exit")
    r = _run(op, "--bg")
    assert r.returncode == 1
    log = _log(op)
    assert "STOPPED: claude exited right after starting" in log
    assert "must be tagged" in log


def test_login_screen_stops_and_backs_off(op: Path) -> None:
    (op / "fake-mode").write_text("login")
    r = _run(op, "--bg")
    assert r.returncode == 1
    assert "STOPPED: Claude Code shows its first-run / login screen" in _log(op)
    assert (op / ".stopped").exists()
    # The supervisor doesn't hammer a start that needs the user.
    (op / "claude-args.txt").unlink()
    _run(op, "--ensure")
    assert not (op / "claude-args.txt").exists()


def test_launcher_and_config_dir_from_setup(op: Path, tmp_path: Path) -> None:
    wrapper = tmp_path / "bin" / "my switcher"
    wrapper.write_text('#!/bin/bash\n[ "$1" = run ] && [ "$2" = -- ] || exit 9\nshift 2\necho wrapped > wrapped.txt\nexec claude "$@"\n')
    wrapper.chmod(0o755)
    (op / ".claude-cmd").write_text(f"'{wrapper}' run --\n")
    (op / ".claude-config-dir").write_text(f"{tmp_path}/cfg\n")
    r = _run(op, "--bg")
    assert r.returncode == 0, r.stderr + _log(op)
    _wait_file(op / "enters.txt")
    assert (op / "wrapped.txt").exists()
    assert f"CLAUDE_CONFIG_DIR={tmp_path}/cfg" in (op / "claude-env.txt").read_text()
