"""GPU peaks (swarm/gpumon.py): parsing, the background monitor, gpu-watch, the bench file."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from swarm import bench, cli, gpumon
from swarm.config import Config, EngineSpec
from swarm.gpumon import FIELDS, Monitor, Peak
from swarm.runner import PASSED, RunSummary
from tests.conftest import AGENTS

FAKE = [sys.executable, str(AGENTS / "fake_nvidia_smi.py")]
HOT = "t, 83.2, N/A, 341.0, 99, 11800, 78, 1700, Active, Not Active, Active".split(",")


def test_peak_keeps_the_maxima_and_counts_slowdowns() -> None:
    p = Peak()
    p.add("t, 41, N/A, 120.5, 30, 9000, 35, 1500, Not Active, Not Active, Not Active".split(","))
    p.add(HOT)
    p.add("t, 79.9, [N/A], 300, 97, 11750, 80, 1690, Not Active, Active, Not Active".split(","))
    p.add(["too", "short"])  # ignored
    assert (p.samples, p.gpu_temp, p.power_w, p.vram_mb, p.fan) == (3, 83.2, 341.0, 11800, 80)
    assert p.memory_temp is None and p.thermal_slowdown == 2 and p.power_capped == 1
    text = p.text()
    assert "core 83 C" in text and "THERMAL SLOWDOWN in 2/3 samples" in text
    assert "memory not reported by the driver" in text and "power-capped in 1" in text
    assert Peak().text() == "GPU peak: no samples"
    hbm = Peak()
    hbm.add("t, 60, 71, 200, 50, 8000, 40, 1500, Not Active, Not Active, Not Active".split(","))
    assert "memory 71 C" in hbm.text() and "no thermal slowdown" in hbm.text()
    assert len(FIELDS) == 11


def test_monitor_samples_in_the_background_and_writes_the_csv(tmp_path: Path) -> None:
    csv = tmp_path / "gpu.csv"
    mon = Monitor(csv, cmd=[*FAKE, "--hold"]).start()
    assert mon.running
    for _ in range(100):  # the three rows arrive at once; wait for the reader
        if mon.peak.samples == 3:
            break
        __import__("time").sleep(0.05)
    peak = mon.stop()
    assert peak is not None and peak.samples == 3 and peak.gpu_temp == 83.2
    lines = csv.read_text(encoding="utf-8").splitlines()
    assert lines[0] == ",".join(FIELDS) and len(lines) == 4


def test_monitor_is_off_without_nvidia_smi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gpumon.shutil, "which", lambda _name: None)
    assert gpumon.command() is None
    mon = Monitor().start()
    assert not mon.running and mon.stop() is None
    broken = Monitor(cmd=["definitely-not-a-command-xyz"]).start()
    assert not broken.running


def test_gpu_watch_prints_the_peak(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gpumon, "command", lambda interval_ms=2000: FAKE)
    assert cli.main(["gpu-watch", "--seconds", "1"]) == 0
    out = capsys.readouterr().out
    assert "core 83 C" in out and "THERMAL SLOWDOWN" in out
    monkeypatch.setattr(gpumon, "command", lambda interval_ms=2000: None)
    assert cli.main(["gpu-watch", "--seconds", "1"]) == 2


def test_the_bench_file_keeps_the_gpu_peak(cfg: Config) -> None:
    peak = Peak()
    peak.add(HOT)
    runs = [RunSummary("r", "t1", "demo", "e", None, "agent/r", status=PASSED, iterations=1)]
    path = bench.write(cfg, EngineSpec(name="e", kind="command"), runs, peak.as_dict())
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["gpu_peak"]["gpu_temp"] == 83.2 and data["gpu_peak"]["thermal_slowdown"] == 1
    loaded = bench.load(path)
    assert loaded.gpu_peak is not None
    assert "peak core 83 C (thermal slowdown)" in bench.markdown([loaded])
    plain = bench.write(cfg, EngineSpec(name="f", kind="command"), runs)
    assert json.loads(plain.read_text(encoding="utf-8"))["gpu_peak"] is None
