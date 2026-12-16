import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import requests


COMPOSE_DOWN = "down -v --remove-orphans --timeout 1"


def wait_for_http_ok(url: str, timeout_seconds: int = 20, poll_interval: float = 0.5) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = requests.get(url, timeout=2)
            resp.raise_for_status()
            return
        except requests.RequestException as exc:  # pragma: no cover - readiness polling
            last_exc = exc
            time.sleep(poll_interval)
    raise RuntimeError(f"Timed out waiting for {url}: {last_exc}")


def _command_succeeds(command: list[str]) -> bool:
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


def _docker_is_podman(docker_bin: str) -> bool:
    result = subprocess.run([docker_bin, "--version"], capture_output=True, text=True, check=False)
    return "podman" in f"{result.stdout}\n{result.stderr}".lower()


def require_docker_compose_command() -> str:
    docker_bin = shutil.which("docker")
    if (
        docker_bin
        and not _docker_is_podman(docker_bin)
        and _command_succeeds([docker_bin, "compose", "version"])
        and _command_succeeds([docker_bin, "info"])
    ):
        return "docker compose"

    podman_bin = shutil.which("podman")
    if podman_bin and _command_succeeds([podman_bin, "info"]):
        if shutil.which("podman-compose"):
            return "podman-compose"
        if _command_succeeds([podman_bin, "compose", "version"]):
            return "podman compose"

    pytest.skip("docker compose or podman-compose is not available - skipping docker-backed tests")


def docker_setup_commands(docker_compose_command: str, *services: str) -> list[str]:
    up_cmd = ["up", "-d"]
    if "podman" not in docker_compose_command:
        up_cmd.extend(["--wait", "--quiet-pull"])
    up_cmd.extend(services)
    return [" ".join(up_cmd)]


def compose_logs(
    docker_compose_command: str,
    compose_file: str,
    *services: str,
    project_name: str | None = None,
    tail: int | None = None,
) -> str:
    cmd = [*shlex.split(docker_compose_command)]
    if project_name:
        cmd.extend(["-p", project_name])
    cmd.extend(["-f", compose_file, "logs"])
    if "podman" not in docker_compose_command:
        cmd.append("--no-color")
    if tail is not None:
        cmd.extend(["--tail", str(tail)])
    cmd.extend(services)

    result = subprocess.run(
        cmd,
        cwd=Path(compose_file).parent,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout.strip()
    if result.stderr.strip():
        output = f"{output}\n\nstderr:\n{result.stderr.strip()}".strip()
    if tail is not None:
        output = "\n".join(output.splitlines()[-tail:])
    return output or "(no compose logs available)"


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef, request):
    """Report a shared stack failure once, before pytest repeats it for every dependent test."""
    try:
        return (yield)
    except Exception as exc:
        if fixturedef.argname not in {
            "docker_setup",
            "docker_services",
            "run_core_local",
            "core_process",
            "redis_backend",
            "worker_process",
            "cron_process",
        }:
            raise

        command = request.getfixturevalue("docker_compose_command")
        project = request.getfixturevalue("docker_compose_project_name")
        compose_file = request.getfixturevalue("docker_compose_file")
        reason = "\n".join(str(exc).splitlines()[-10:])
        logs = compose_logs(command, compose_file, project_name=project, tail=100)
        if fixturedef.argname == "docker_services":
            # pytest-docker only registers teardown after Compose up succeeds.
            cleanup = subprocess.run([*shlex.split(command), "-p", project, "-f", compose_file, *shlex.split(COMPOSE_DOWN)], check=False)
            if cleanup.returncode:
                reason += f"\nCompose cleanup failed for {project}."
        pytest.exit(f"E2E startup failed ({fixturedef.argname}): {reason}\n{logs}", returncode=pytest.ExitCode.TESTS_FAILED)
