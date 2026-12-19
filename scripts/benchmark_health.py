"""Measure authenticated health polling using only a disposable synthetic DB."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter

from fastapi.testclient import TestClient

from backend.api import create_app
from backend.auth import set_password
from backend.contracts import TaskSpec
from backend.database import migrate, utc
from backend.schema import runs


def seed(store):
    now = datetime.now(UTC)
    spec = TaskSpec(name="Benchmark", origin="TPE", destination="KIX", rolling_days=7)
    snapshot = spec.model_dump(mode="json")
    keys = [store.create_task(spec, now)["id"] for _ in range(100)]
    with store.write() as conn:
        for day in range(365):
            stamp = utc(now - timedelta(days=365 - day))
            conn.execute(
                runs.insert(),
                [
                    dict(
                        id=f"{key}-{day}",
                        task_id=key,
                        task_version=1,
                        snapshot=snapshot,
                        trigger="scheduled",
                        created_at=stamp,
                        started_at=stamp,
                        finished_at=stamp,
                        status="failed",
                        error="provider",
                        planned=14,
                    )
                    for key in keys
                ],
            )


def main():
    with TemporaryDirectory() as temp:
        data = Path(temp)
        migrate(data / "monitor.sqlite3")
        password = "offline benchmark fixture"
        set_password(data, password)
        app = create_app(data)
        url = "http://127.0.0.1:8000"
        with TestClient(app, base_url=url, headers={"Origin": url}) as client:
            seed(app.state.monitor)
            client.post("/api/v1/login", json={"password": password}).raise_for_status()

            def poll(_):
                start = perf_counter()
                response = client.get("/api/v1/health")
                response.raise_for_status()
                assert response.json()["daily_demand"] == 33600
                return (perf_counter() - start) * 1000

            poll(0)
            for tabs in (1, 4):
                with ThreadPoolExecutor(tabs) as pool:
                    latencies = list(pool.map(poll, range(40)))
                p95 = quantiles(latencies, n=20, method="inclusive")[-1]
                print(
                    f"{tabs} tabs, 40 requests, median {median(latencies):.1f} ms, p95 {p95:.1f} ms"
                )


if __name__ == "__main__":
    main()
