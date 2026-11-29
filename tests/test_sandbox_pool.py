"""Unit and concurrency tests for PooledDockerPytestExecutor (warm pool, semaphore, orphan GC)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from repofix.sandbox_pool import ManagedContainerInfo, PooledDockerPytestExecutor
from repofix.schemas import Observation
from repofix.server.metrics import ServerMetrics


class FakeContainerRuntime:
    def __init__(self, *, exec_delay: float = 0.0, timeout_on_cold: bool = False):
        self.exec_delay = exec_delay
        self.timeout_on_cold = timeout_on_cold
        self._lock = threading.RLock()
        self.containers: dict[str, ManagedContainerInfo] = {}
        self.removed: list[str] = []
        self.copied: list[tuple[str, Path]] = []
        self.active_now = 0
        self.peak_active = 0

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
        with self._lock:
            self.containers[container_name] = ManagedContainerInfo(
                name=container_name,
                created_at_epoch=created_at_epoch,
                pool_role="warm",
            )

    def run_in_warm_container(
        self,
        *,
        container_name: str,
        repo: Path,
        arguments: list[str],
        timeout_seconds: int,
    ) -> Observation:
        with self._lock:
            assert container_name in self.containers
            self.copied.append((container_name, repo))
            self.active_now += 1
            self.peak_active = max(self.peak_active, self.active_now)
        try:
            if self.exec_delay > 0:
                time.sleep(self.exec_delay)
            return Observation("run_command", "1 passed", True, 5, {"return_code": 0, "timed_out": False})
        finally:
            with self._lock:
                self.active_now -= 1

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
        with self._lock:
            self.active_now += 1
            self.peak_active = max(self.peak_active, self.active_now)
            self.containers[container_name] = ManagedContainerInfo(
                name=container_name,
                created_at_epoch=created_at_epoch,
                pool_role="oneshot",
            )
        try:
            if self.exec_delay > 0:
                time.sleep(self.exec_delay)
            if self.timeout_on_cold:
                return Observation("run_command", "timed out", False, 100, {"timed_out": True})
            with self._lock:
                self.containers.pop(container_name, None)
            return Observation("run_command", "1 passed", True, 20, {"return_code": 0, "timed_out": False})
        finally:
            with self._lock:
                self.active_now -= 1

    def force_remove(self, container_name: str) -> bool:
        with self._lock:
            self.containers.pop(container_name, None)
            self.removed.append(container_name)
        return True

    def list_managed(self) -> list[ManagedContainerInfo]:
        with self._lock:
            return list(self.containers.values())


def test_warm_hit_uses_standby_and_destroys_after_single_use(tmp_path: Path):
    runtime = FakeContainerRuntime()
    metrics = ServerMetrics()
    pool = PooledDockerPytestExecutor(
        max_concurrency=2,
        warm_pool_size=2,
        runtime=runtime,
        auto_replenish=False,
        metrics=metrics,
    )
    assert pool.prewarm() == 2
    assert len(runtime.containers) == 2

    obs1 = pool.run(tmp_path, ["-q"], timeout_seconds=10)
    pool.drain_teardowns()
    assert obs1.success is True
    assert obs1.metadata["sandbox_mode"] == "warm"
    used_name = obs1.metadata["container_name"]
    # Single-use guarantee: used container is removed immediately
    assert used_name in runtime.removed
    assert used_name not in runtime.containers

    obs2 = pool.run(tmp_path, ["-q"], timeout_seconds=10)
    assert obs2.metadata["sandbox_mode"] == "warm"
    assert obs2.metadata["container_name"] != used_name

    # Warm pool now empty -> third execution falls back seamlessly to cold oneshot
    obs3 = pool.run(tmp_path, ["-q"], timeout_seconds=10)
    assert obs3.metadata["sandbox_mode"] == "cold"

    stats = pool.stats()
    assert stats.warm_hits == 2
    assert stats.cold_starts == 1
    assert stats.warm_pool_available == 0


def test_concurrency_semaphore_enforces_upper_bound(tmp_path: Path):
    runtime = FakeContainerRuntime(exec_delay=0.05)
    pool = PooledDockerPytestExecutor(
        max_concurrency=2,
        warm_pool_size=0,
        runtime=runtime,
        auto_replenish=False,
    )

    results = []

    def _worker():
        results.append(pool.run(tmp_path, ["-q"], timeout_seconds=10))

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 6
    assert all(r.success for r in results)
    assert runtime.peak_active <= 2
    assert pool.stats().active_executions == 0


def test_reap_expired_cleans_orphan_and_stale_warm_containers(tmp_path: Path):
    runtime = FakeContainerRuntime()
    metrics = ServerMetrics()
    pool = PooledDockerPytestExecutor(
        max_concurrency=2,
        warm_pool_size=1,
        container_ttl_seconds=60.0,
        runtime=runtime,
        auto_replenish=False,
        metrics=metrics,
    )
    pool.prewarm()
    # Inject a simulated crashed orphan container from 5 minutes ago
    runtime.containers["repofix-orphan-dead"] = ManagedContainerInfo(
        name="repofix-orphan-dead",
        created_at_epoch=time.time() - 300,
        pool_role="oneshot",
    )

    reaped = pool.reap_expired(now_epoch=time.time() + 120, max_age_seconds=60.0)
    assert "repofix-orphan-dead" in reaped
    assert len(reaped) == 2  # orphan + expired warm slot
    assert len(runtime.containers) == 0
    assert pool.stats().reaped_containers == 2


def test_cold_timeout_force_removes_container(tmp_path: Path):
    runtime = FakeContainerRuntime(timeout_on_cold=True)
    pool = PooledDockerPytestExecutor(
        max_concurrency=1,
        warm_pool_size=0,
        runtime=runtime,
        auto_replenish=False,
    )
    obs = pool.run(tmp_path, ["-q"], timeout_seconds=1)
    assert obs.success is False
    assert obs.metadata["timed_out"] is True
    assert obs.metadata["cleanup_success"] is True
    assert obs.metadata["container_name"] in runtime.removed
    assert pool.stats().timeouts == 1
