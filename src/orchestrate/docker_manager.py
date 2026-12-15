import os
import subprocess

from logging import getLogger
from pathlib import Path

logger = getLogger(__name__)

class DockerManager:

    def __init__(
        self,
        compose_file: str,
        project_name: str,
        override_file: str | None = None,
        env: dict[str, str] | None = None,
    ):
        self.compose_file = Path(compose_file)
        self.project_name = project_name
        self.override_file = (
            Path(override_file) if override_file else None
        )
        self.env = env or {}

    def _run(self, *args, stream_logs=False, timeout=None):
        command = [
            "docker", "compose",
            "-p", self.project_name,
            "-f", str(self.compose_file),
        ]

        if self.override_file:
            command += ["-f", str(self.override_file)]

        command += list(args)

        run_env = {**os.environ, **self.env}

        if stream_logs:
            return subprocess.run(command, check=True, env=run_env)

        return subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            env=run_env,
            timeout=timeout,
        )

    def running_container_ids(self, services: list[str]) -> list[str]:
        return self._run(
            "ps", "--status", "running", "--quiet", *services, timeout=5
        ).stdout.split()

    def start(self, service_name: str, timeout: int = 180):
        try:
            self._run(
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                str(timeout),
                service_name,
                stream_logs=True,
            )
        except subprocess.CalledProcessError:
            # `up --wait` failed (unhealthy or crashed): show the container
            # logs before re-raising, so the real error is not hidden.
            logger.error(f"docker compose up --wait failed for '{service_name}', last logs:")
            try:
                self._run("logs", "--tail", "100", service_name, stream_logs=True)
            except subprocess.CalledProcessError:
                logger.error("could not fetch container logs")
            raise


    def stop(self):
        """Stop and remove the containers created by this Compose project."""
        self._run("down")

    def run_setup(self):
        """Run the Manticore cluster setup script."""
        self._run(
            "run",
            "--rm",
            "--no-deps",
            "setup",
            stream_logs=True,
        )
