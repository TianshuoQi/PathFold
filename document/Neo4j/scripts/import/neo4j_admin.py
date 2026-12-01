#!/usr/bin/env python3
import os
import subprocess
from pathlib import Path

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


DEFAULT_DOCKER_MOUNTS = [Path(DATA_ROOT).resolve()]


def add_neo4j_admin_args(parser) -> None:
    parser.add_argument("--neo4j-home", type=Path, default=None, help="Local Neo4j home. Required unless --docker-image is used.")
    parser.add_argument("--java-home", type=Path, default=None, help="Local Java home. Required unless --docker-image is used.")
    parser.add_argument("--docker-image", default=None, help="Run neo4j-admin through this Docker image, e.g. neo4j:5.26.28-community.")
    parser.add_argument(
        "--docker-mount",
        type=Path,
        action="append",
        default=[],
        help="Absolute path to bind-mount at the same path inside Docker. Defaults to $PATHFOLD_DATA_ROOT.",
    )
    parser.add_argument("--docker-user", default="0:0", help="Docker user for neo4j-admin runs. Defaults to root.")


def run_neo4j_admin(
    admin_args: list[str],
    *,
    conf_dir: Path,
    neo4j_home: Path | None,
    java_home: Path | None,
    heap_size: str,
    docker_image: str | None,
    docker_mounts: list[Path] | None = None,
    docker_user: str = "0:0",
) -> None:
    # Optional per-process limits for concurrent imports and consistency checks.
    # Leave ordinary invocations unchanged when these variables are absent.
    if admin_args[:3] == ["database", "import", "full"] or admin_args[:2] == ["database", "check"]:
        admin_args = list(admin_args)
        for variable, option in (
            ("BENCHMARK_NEO4J_ADMIN_THREADS", "--threads"),
            ("BENCHMARK_NEO4J_ADMIN_MAX_OFF_HEAP_MEMORY", "--max-off-heap-memory"),
        ):
            value = os.environ.get(variable)
            if value and not any(arg == option or arg.startswith(option + "=") for arg in admin_args):
                admin_args.append(f"{option}={value}")
    if docker_image:
        mounts = docker_mounts or DEFAULT_DOCKER_MOUNTS
        mount_args: list[str] = []
        for mount in mounts:
            mount_args.extend(["-v", f"{mount}:{mount}"])
        cmd = [
            "docker",
            "run",
            "--rm",
            "--user",
            docker_user,
            *mount_args,
            "-e",
            f"NEO4J_CONF={conf_dir}",
            "-e",
            f"HEAP_SIZE={heap_size}",
            docker_image,
            "neo4j-admin",
            *admin_args,
        ]
        subprocess.run(cmd, check=True)
        return

    if neo4j_home is None or java_home is None:
        raise SystemExit("--neo4j-home and --java-home are required unless --docker-image is used")
    env = os.environ.copy()
    env["JAVA_HOME"] = str(java_home)
    env["NEO4J_CONF"] = str(conf_dir)
    env["HEAP_SIZE"] = heap_size
    subprocess.run([str(neo4j_home / "bin" / "neo4j-admin"), *admin_args], env=env, check=True)
