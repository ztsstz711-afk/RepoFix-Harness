"""Pooled Docker sandbox runtime with concurrency bounds, warm pre-warming, and orphan GC.

Design references:
- E2B / OpenHands sandbox lifecycle: warm standby containers for fast acquisition,
  strict single-use teardown after execution (zero cross-task state pollution),
  container labeling (`repofix.managed=true`) for crash-safe orphan reaping.

Production optimizations verified against real Docker Engine:
1. Fused single-RPC `docker exec -i`: streams a repository tar archive over stdin into
   `/workspace` tmpfs and invokes `pytest.main()` inside the same Python process, keeping
   `--read-only` rootfs intact (avoiding Docker's `docker cp` rejection on read-only rootfs)
   while eliminating a redundant `docker exec` + Python startup roundtrip.
2. Off-critical-path async teardown: immediately detaches and force-removes the single-use
   container on a background thread pool so `docker rm -f` latency never blocks the caller,
   while `shutdown()` / `drain_teardowns()` guarantees clean zero-leak reclamation.
"""

from __future__ import annotations

import concurrent.futures
import io
import logging
import subprocess
import tarfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .execution import (
    _docker_container_user,
    find_docker_executable,
    sanitized_subprocess_environment,
)
from .schemas import Observation

logger = logging.getLogger(__name__)

MANAGED_LABEL = "repofix.managed=true"
CREATED_AT_LABEL_KEY = "repofix.created_at"
POOL_ROLE_LABEL_KEY = "repofix.pool"

_ARCHIVE_SKIP_DIRS = frozenset({".git", ".venv", ".repofix", "__pycache__", ".pytest_cache"})

_FUSED_EXEC_BOOTSTRAP = (
    "import os, sys, tarfile, pytest; "
    "tarfile.open(fileobj=sys.stdin.buffer, mode='r|').extractall('/workspace'); "
    "os.chdir('/workspace'); "
    "sys.path[:0] = ['/workspace/src', '/workspace']; "
    "raise SystemExit(int(pytest.main(['-p', 'no:cacheprovider', *sys.argv[1:]])))"
)


def _archive_repo_bytes(repo: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for item in repo.rglob("*"):
            rel = item.relative_to(repo)
            if any(part in _ARCHIVE_SKIP_DIRS for part in rel.parts):
                continue
            if item.is_file():
                tf.add(item, arcname=rel.as_posix())
    return buf.getvalue()


@dataclass(frozen=True)
class ManagedContainerInfo:
    name: str
    created_at_epoch: float
    pool_role: str = "oneshot"


@dataclass
class SandboxPoolStats:
    warm_hits: int = 0
    cold_starts: int = 0
    active_executions: int = 0
    timeouts: int = 0
    reaped_containers: int = 0
    acquire_samples: int = 0
    total_acquire_ms: float = 0.0
    warm_pool_available: int = 0

    @property
    def avg_acquire_ms(self) -> float:
        if self.acquire_samples == 0:
            return 0.0
        return round(self.total_acquire_ms / self.acquire_samples, 2)

    def to_dict(self) -> dict[str, int | float]:
        return {
            "warm_hits": self.warm_hits,
            "cold_starts": self.cold_starts,
            "active_executions": self.active_executions,
            "timeouts": self.timeouts,
            "reaped_containers": self.reaped_containers,
            "avg_acquire_ms": self.avg_acquire_ms,
            "warm_pool_available": self.warm_pool_available,
        }


class ContainerRuntime(Protocol):
    """Abstracts Docker CLI interactions so sandbox pooling and GC are fully testable."""

    def start_standby(
        self,
        *,
        image: str,
        container_name: str,
        created_at_epoch: float,
        memory_limit: str,
        cpu_limit: str,
        pids_limit: int,
    ) -> None: ...

    def run_in_warm_container(
        self,
        *,
        container_name: str,
        repo: Path,
        arguments: list[str],
        timeout_seconds: int,
    ) -> Observation: ...

    def run_oneshot_pytest(
        self,
        *,
        image: str,
        container_name: str,
        created_at_epoch: float,
        repo: Path,
        arguments: list[str],
        timeout_seconds: int,
        memory_limit: str,
        cpu_limit: str,
        pids_limit: int,
    ) -> Observation: ...

    def force_remove(self, container_name: str) -> bool: ...

    def list_managed(self) -> list[ManagedContainerInfo]: ...


class DockerCLIRuntime:
    """Hardened Docker CLI implementation using least-privilege Linux namespaces & cgroups."""

    def __init__(self, docker_executable: str | None = None):
        self._docker = docker_executable

    @property
    def docker(self) -> str:
        if self._docker is None:
            self._docker = find_docker_executable()
        return self._docker

    def start_standby(
        self,
        *,
        image: str,
        container_name: str,
        created_at_epoch: float,
        memory_limit: str,
        cpu_limit: str,
        pids_limit: int,
    ) -> None:
        command = [
            self.docker,
            "run",
            "-d",
            "--name",
            container_name,
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
            "--tmpfs",
            "/workspace:rw,noexec,nosuid,size=256m,mode=1777",
            "--workdir",
            "/workspace",
            "--user",
            _docker_container_user(),
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            memory_limit,
            "--cpus",
            cpu_limit,
            "--pids-limit",
            str(pids_limit),
            "--label",
            MANAGED_LABEL,
            "--label",
            f"{POOL_ROLE_LABEL_KEY}=warm",
            "--label",
            f"{CREATED_AT_LABEL_KEY}={int(created_at_epoch)}",
            image,
            "python",
            "-c",
            "import time; time.sleep(3600)",
        ]
        result = subprocess.run(
            command,
            text=True,
            capture_output=True,
            timeout=20,
            env=sanitized_subprocess_environment(),
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:500]
            raise RuntimeError(f"failed to start warm standby sandbox: {detail}")

    def run_in_warm_container(
        self,
        *,
        container_name: str,
        repo: Path,
        arguments: list[str],
        timeout_seconds: int,
    ) -> Observation:
        """Single-RPC fused workspace tar-stream + pytest execution inside a read-only container."""
        archive_bytes = _archive_repo_bytes(repo)
        command = [
            self.docker,
            "exec",
            "-i",
            "--workdir",
            "/workspace",
            "--env",
            "PYTHONPATH=/workspace/src:/workspace",
            container_name,
            "python",
            "-c",
            _FUSED_EXEC_BOOTSTRAP,
            *arguments,
        ]
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                command,
                input=archive_bytes,
                capture_output=True,
                timeout=timeout_seconds,
                env=sanitized_subprocess_environment(),
            )
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = (exc.stderr or b"").decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return Observation(
                "run_command",
                stdout + stderr + f"\ncommand timed out after {timeout_seconds}s",
                False,
                int((time.perf_counter() - started) * 1000),
                {"timed_out": True},
            )
        stdout_text = proc.stdout.decode("utf-8", errors="replace")
        stderr_text = proc.stderr.decode("utf-8", errors="replace")
        return Observation(
            "run_command",
            stdout_text + stderr_text,
            proc.returncode == 0,
            int((time.perf_counter() - started) * 1000),
            {"return_code": proc.returncode, "timed_out": False},
        )

    def run_oneshot_pytest(
        self,
        *,
        image: str,
        container_name: str,
        created_at_epoch: float,
        repo: Path,
        arguments: list[str],
        timeout_seconds: int,
        memory_limit: str,
        cpu_limit: str,
        pids_limit: int,
    ) -> Observation:
        mount = f"type=bind,source={repo},target=/workspace,readonly"
        command = [
            self.docker,
            "run",
            "--rm",
            "--name",
            container_name,
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
            "--mount",
            mount,
            "--workdir",
            "/workspace",
            "--user",
            _docker_container_user(),
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            memory_limit,
            "--cpus",
            cpu_limit,
            "--pids-limit",
            str(pids_limit),
            "--label",
            MANAGED_LABEL,
            "--label",
            f"{POOL_ROLE_LABEL_KEY}=oneshot",
            "--label",
            f"{CREATED_AT_LABEL_KEY}={int(created_at_epoch)}",
            "--env",
            "PYTHONPATH=/workspace/src:/workspace",
            image,
            "python",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            *arguments,
        ]
        return self._run_command(command, timeout_seconds)

    def force_remove(self, container_name: str) -> bool:
        try:
            result = subprocess.run(
                [self.docker, "rm", "--force", container_name],
                text=True,
                capture_output=True,
                timeout=10,
                env=sanitized_subprocess_environment(),
            )
            detail = (result.stderr or result.stdout).strip()
            return result.returncode == 0 or "No such container" in detail
        except (OSError, subprocess.SubprocessError):
            return False

    def list_managed(self) -> list[ManagedContainerInfo]:
        fmt = f"{{{{.Names}}}}\t{{{{.Label \"{CREATED_AT_LABEL_KEY}\"}}}}\t{{{{.Label \"{POOL_ROLE_LABEL_KEY}\"}}}}"
        result = subprocess.run(
            [
                self.docker,
                "ps",
                "-a",
                "--filter",
                f"label={MANAGED_LABEL}",
                "--format",
                fmt,
            ],
            text=True,
            capture_output=True,
            timeout=10,
            env=sanitized_subprocess_environment(),
        )
        if result.returncode != 0:
            return []
        containers: list[ManagedContainerInfo] = []
        for line in result.stdout.splitlines():
            parts = line.strip().split("\t")
            if not parts or not parts[0]:
                continue
            name = parts[0]
            try:
                created = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
            except ValueError:
                created = 0.0
            role = parts[2] if len(parts) > 2 and parts[2] else "oneshot"
            containers.append(ManagedContainerInfo(name=name, created_at_epoch=created, pool_role=role))
        return containers

    @staticmethod
    def _run_command(command: list[str], timeout_seconds: int) -> Observation:
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                command,
                text=True,
                capture_output=True,
                timeout=timeout_seconds,
                env=sanitized_subprocess_environment(),
            )
        except subprocess.TimeoutExpired as exc:
            output = (exc.stdout or "") + (exc.stderr or "")
            return Observation(
                "run_command",
                output + f"\ncommand timed out after {timeout_seconds}s",
                False,
                int((time.perf_counter() - started) * 1000),
                {"timed_out": True},
            )
        return Observation(
            "run_command",
            proc.stdout + proc.stderr,
            proc.returncode == 0,
            int((time.perf_counter() - started) * 1000),
            {"return_code": proc.returncode, "timed_out": False},
        )


@dataclass
class _WarmSlot:
    container_name: str
    created_at_epoch: float = field(default_factory=time.time)


class PooledDockerPytestExecutor:
    """Concurrency-bounded, warm-pooled, self-reaping Docker sandbox executor.

    Implements the `PytestExecutor` protocol so it plugs straight into `ToolRuntime`
    and `AgentLoop` while solving three production Agent Infra problems:
    1. Host saturation: bounded semaphore caps simultaneous sandbox containers.
    2. Cold-start tail latency: warm standby containers pre-boot Linux namespaces,
       execute via a single fused `docker exec -i` RPC, and tear down asynchronously.
    3. Resource leaks after worker crash/timeout: managed labels + Reaper GC.
    """

    name = "docker-pool"

    def __init__(
        self,
        image: str = "repofix-pytest:latest",
        *,
        max_concurrency: int = 4,
        warm_pool_size: int = 2,
        acquire_timeout_seconds: float = 30.0,
        container_ttl_seconds: float = 600.0,
        memory_limit: str = "512m",
        cpu_limit: str = "1.0",
        pids_limit: int = 256,
        runtime: ContainerRuntime | None = None,
        auto_replenish: bool = True,
        async_teardown: bool = True,
        metrics=None,
    ):
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        if warm_pool_size < 0:
            raise ValueError("warm_pool_size must be >= 0")
        self.image = image
        self.max_concurrency = max_concurrency
        self.warm_pool_size = warm_pool_size
        self.acquire_timeout_seconds = acquire_timeout_seconds
        self.container_ttl_seconds = container_ttl_seconds
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.pids_limit = pids_limit
        self.runtime = runtime or DockerCLIRuntime()
        self.auto_replenish = auto_replenish
        self.async_teardown = async_teardown
        self.metrics = metrics

        self._semaphore = threading.BoundedSemaphore(max_concurrency)
        self._lock = threading.RLock()
        self._warm_queue: deque[_WarmSlot] = deque()
        self._closed = False
        self._stats = SandboxPoolStats()
        self._teardown_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(2, max_concurrency),
            thread_name_prefix="repofix-sandbox-rm",
        )
        self._pending_teardowns: set[concurrent.futures.Future[bool]] = set()

    def prewarm(self, count: int | None = None) -> int:
        """Synchronously pre-start standby containers up to `warm_pool_size`."""
        target = self.warm_pool_size if count is None else min(count, self.warm_pool_size)
        started = 0
        while True:
            with self._lock:
                if self._closed or len(self._warm_queue) >= target:
                    self._stats.warm_pool_available = len(self._warm_queue)
                    break
            slot = self._create_warm_slot()
            if slot is None:
                break
            with self._lock:
                if self._closed:
                    self.runtime.force_remove(slot.container_name)
                    break
                self._warm_queue.append(slot)
                self._stats.warm_pool_available = len(self._warm_queue)
                started += 1
        return started

    def run(self, repo: Path, arguments: list[str], timeout_seconds: int) -> Observation:
        acquire_start = time.perf_counter()
        acquired = self._semaphore.acquire(timeout=self.acquire_timeout_seconds)
        if not acquired:
            return Observation(
                "run_command",
                f"sandbox concurrency pool saturated (max_concurrency={self.max_concurrency})",
                False,
                int((time.perf_counter() - acquire_start) * 1000),
                {
                    "execution_backend": self.name,
                    "pool_saturated": True,
                    "timed_out": True,
                },
            )

        slot: _WarmSlot | None = None
        try:
            with self._lock:
                self._stats.active_executions += 1
                slot = self._pop_fresh_warm_slot()
                self._stats.warm_pool_available = len(self._warm_queue)

            acquire_ms = (time.perf_counter() - acquire_start) * 1000
            if slot is not None:
                mode = "warm"
                observation = self._execute_warm(slot, repo, arguments, timeout_seconds)
            else:
                mode = "cold"
                observation = self._execute_cold(repo, arguments, timeout_seconds)

            with self._lock:
                if mode == "warm":
                    self._stats.warm_hits += 1
                else:
                    self._stats.cold_starts += 1
                if observation.metadata.get("timed_out"):
                    self._stats.timeouts += 1
                self._stats.acquire_samples += 1
                self._stats.total_acquire_ms += acquire_ms

            if self.metrics is not None:
                self.metrics.record_sandbox_acquire(mode, acquire_ms / 1000.0)

            observation.metadata.update(
                {
                    "execution_backend": self.name,
                    "docker_image": self.image,
                    "sandbox_mode": mode,
                    "sandbox_acquire_ms": round(acquire_ms, 2),
                    "network": "none",
                    "environment_scrubbed": True,
                }
            )
            return observation
        finally:
            with self._lock:
                self._stats.active_executions = max(0, self._stats.active_executions - 1)
            self._semaphore.release()
            if slot is not None and self.auto_replenish and not self._closed:
                self._spawn_replenish_thread()

    def reap_expired(
        self,
        *,
        now_epoch: float | None = None,
        max_age_seconds: float | None = None,
    ) -> list[str]:
        """Sweep orphan/expired managed containers (including leaked warm or crashed oneshot containers)."""
        now = time.time() if now_epoch is None else now_epoch
        ttl = self.container_ttl_seconds if max_age_seconds is None else max_age_seconds
        reaped: list[str] = []

        with self._lock:
            remaining: deque[_WarmSlot] = deque()
            while self._warm_queue:
                slot = self._warm_queue.popleft()
                if now - slot.created_at_epoch >= ttl:
                    if self.runtime.force_remove(slot.container_name):
                        reaped.append(slot.container_name)
                else:
                    remaining.append(slot)
            self._warm_queue = remaining
            self._stats.warm_pool_available = len(self._warm_queue)

        for info in self.runtime.list_managed():
            if info.name in reaped:
                continue
            if info.created_at_epoch > 0 and (now - info.created_at_epoch) >= ttl:
                if self.runtime.force_remove(info.name):
                    reaped.append(info.name)

        if reaped:
            with self._lock:
                self._stats.reaped_containers += len(reaped)
            if self.metrics is not None:
                self.metrics.record_sandbox_reaped(len(reaped))
        return reaped

    def drain_teardowns(self, timeout_seconds: float = 15.0) -> None:
        """Wait for all off-critical-path container removals to finish."""
        with self._lock:
            pending = list(self._pending_teardowns)
        if pending:
            concurrent.futures.wait(pending, timeout=timeout_seconds)

    def shutdown(self) -> int:
        """Destroy all standby warm containers and drain pending background teardowns."""
        with self._lock:
            self._closed = True
            slots = list(self._warm_queue)
            self._warm_queue.clear()
            self._stats.warm_pool_available = 0
        self.drain_teardowns()
        removed = 0
        for slot in slots:
            if self.runtime.force_remove(slot.container_name):
                removed += 1
        self._teardown_executor.shutdown(wait=True)
        return removed

    def stats(self) -> SandboxPoolStats:
        with self._lock:
            self._stats.warm_pool_available = len(self._warm_queue)
            return SandboxPoolStats(
                warm_hits=self._stats.warm_hits,
                cold_starts=self._stats.cold_starts,
                active_executions=self._stats.active_executions,
                timeouts=self._stats.timeouts,
                reaped_containers=self._stats.reaped_containers,
                acquire_samples=self._stats.acquire_samples,
                total_acquire_ms=self._stats.total_acquire_ms,
                warm_pool_available=self._stats.warm_pool_available,
            )

    def _pop_fresh_warm_slot(self) -> _WarmSlot | None:
        now = time.time()
        while self._warm_queue:
            slot = self._warm_queue.popleft()
            if (now - slot.created_at_epoch) < self.container_ttl_seconds:
                return slot
            self._schedule_teardown(slot.container_name)
            self._stats.reaped_containers += 1
        return None

    def _schedule_teardown(self, container_name: str) -> None:
        if not self.async_teardown:
            self.runtime.force_remove(container_name)
            return
        try:
            future = self._teardown_executor.submit(self.runtime.force_remove, container_name)
        except RuntimeError:
            self.runtime.force_remove(container_name)
            return
        with self._lock:
            self._pending_teardowns.add(future)

        def _done(fut: concurrent.futures.Future[bool]) -> None:
            with self._lock:
                self._pending_teardowns.discard(fut)

        future.add_done_callback(_done)

    def _execute_warm(
        self,
        slot: _WarmSlot,
        repo: Path,
        arguments: list[str],
        timeout_seconds: int,
    ) -> Observation:
        try:
            observation = self.runtime.run_in_warm_container(
                container_name=slot.container_name,
                repo=repo,
                arguments=arguments,
                timeout_seconds=timeout_seconds,
            )
            observation.metadata["container_name"] = slot.container_name
            observation.metadata["workspace_mount"] = "ephemeral_tmpfs_tar_stream"
            return observation
        finally:
            # Single-use teardown off the critical path guarantees zero cross-task contamination
            self._schedule_teardown(slot.container_name)

    def _execute_cold(
        self,
        repo: Path,
        arguments: list[str],
        timeout_seconds: int,
    ) -> Observation:
        container_name = f"repofix-cold-{uuid4().hex[:12]}"
        observation = self.runtime.run_oneshot_pytest(
            image=self.image,
            container_name=container_name,
            created_at_epoch=time.time(),
            repo=repo,
            arguments=arguments,
            timeout_seconds=timeout_seconds,
            memory_limit=self.memory_limit,
            cpu_limit=self.cpu_limit,
            pids_limit=self.pids_limit,
        )
        if observation.metadata.get("timed_out"):
            observation.metadata["cleanup_success"] = self.runtime.force_remove(container_name)
        observation.metadata["container_name"] = container_name
        observation.metadata["workspace_mount"] = "readonly"
        return observation

    def _create_warm_slot(self) -> _WarmSlot | None:
        name = f"repofix-warm-{uuid4().hex[:12]}"
        now = time.time()
        try:
            self.runtime.start_standby(
                image=self.image,
                container_name=name,
                created_at_epoch=now,
                memory_limit=self.memory_limit,
                cpu_limit=self.cpu_limit,
                pids_limit=self.pids_limit,
            )
        except Exception as exc:
            logger.warning("warm sandbox prestart failed: %s", exc)
            return None
        return _WarmSlot(container_name=name, created_at_epoch=now)

    def _spawn_replenish_thread(self) -> None:
        thread = threading.Thread(
            target=self.prewarm,
            kwargs={"count": self.warm_pool_size},
            daemon=True,
            name="repofix-sandbox-replenish",
        )
        thread.start()
