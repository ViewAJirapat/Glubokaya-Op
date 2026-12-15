"""GPU peaks while the harness runs a model: core temperature, power, fan, VRAM, and whether
the card slowed itself down for heat.

`swarm run` and `swarm bench` sample `nvidia-smi` every two seconds for the whole command,
save the samples as runs/gpu-STAMP.csv and print one peak line under the table; a bench file
keeps the peak as `gpu_peak`. `swarm gpu-watch` does the same for anything else that uses the
GPU (Studio, aider-local, a model in another window) until Ctrl+C or `--seconds`.

GeForce cards with GDDR6X (an RTX 3080 Ti, for one) do not report the memory junction
temperature to `nvidia-smi`: its `temperature.memory` covers HBM only and reads N/A. The peak
says so instead of guessing; HWiNFO64 ("GPU Memory Junction Temperature") is the tool for it.
Without `nvidia-smi` (no NVIDIA GPU) the monitor is off and nothing is printed.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO, Any

INTERVAL_MS = 2000
FIELDS = (
    "timestamp",
    "temperature.gpu",
    "temperature.memory",
    "power.draw",
    "utilization.gpu",
    "memory.used",
    "fan.speed",
    "clocks.sm",
    "clocks_event_reasons.sw_thermal_slowdown",
    "clocks_event_reasons.hw_thermal_slowdown",
    "clocks_event_reasons.sw_power_cap",
)


def command(interval_ms: int = INTERVAL_MS) -> list[str] | None:
    exe = shutil.which("nvidia-smi")
    if exe is None:
        return None
    return [
        exe,
        f"--query-gpu={','.join(FIELDS)}",
        "--format=csv,noheader,nounits",
        f"-lms={interval_ms}",
    ]


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None  # "[N/A]", "[Not Supported]"


@dataclass
class Peak:
    samples: int = 0
    gpu_temp: float | None = None  # degrees C, the core
    memory_temp: float | None = None  # degrees C; None when the driver does not report it
    power_w: float | None = None
    utilization: float | None = None  # percent
    vram_mb: float | None = None
    fan: float | None = None  # percent
    thermal_slowdown: int = 0  # samples with a hardware or software thermal slowdown
    power_capped: int = 0  # samples held back by the power limit

    def add(self, row: Sequence[str]) -> None:
        if len(row) < len(FIELDS):
            return
        values = [v.strip() for v in row]
        self.samples += 1
        for name, idx in (
            ("gpu_temp", 1),
            ("memory_temp", 2),
            ("power_w", 3),
            ("utilization", 4),
            ("vram_mb", 5),
            ("fan", 6),
        ):
            n = _number(values[idx])
            old = getattr(self, name)
            if n is not None and (old is None or n > old):
                setattr(self, name, n)
        if values[8] == "Active" or values[9] == "Active":
            self.thermal_slowdown += 1
        if values[10] == "Active":
            self.power_capped += 1

    def text(self) -> str:
        if not self.samples:
            return "GPU peak: no samples"

        def show(value: float | None, unit: str) -> str:
            return "n/a" if value is None else f"{value:.0f}{unit}"

        memory = (
            show(self.memory_temp, " C")
            if self.memory_temp is not None
            else "not reported by the driver (HWiNFO64: GPU Memory Junction Temperature)"
        )
        heat = (
            f"THERMAL SLOWDOWN in {self.thermal_slowdown}/{self.samples} samples"
            if self.thermal_slowdown
            else "no thermal slowdown"
        )
        return (
            f"GPU peak over {self.samples} samples: core {show(self.gpu_temp, ' C')}, "
            f"memory {memory}, power {show(self.power_w, ' W')}, "
            f"use {show(self.utilization, '%')}, VRAM {show(self.vram_mb, ' MiB')}, "
            f"fan {show(self.fan, '%')}; {heat}"
            + (f"; power-capped in {self.power_capped} samples" if self.power_capped else "")
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Monitor:
    """Samples in the background between `start()` and `stop()`. Off (stop returns None)
    when there is no nvidia-smi or the command cannot start."""

    def __init__(self, csv_path: Path | None = None, cmd: list[str] | None = None) -> None:
        self.csv_path = csv_path
        self.cmd = cmd if cmd is not None else command()
        self.peak = Peak()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> Monitor:
        if self.cmd is None:
            return self
        try:
            self._proc = subprocess.Popen(
                self.cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            self._proc = None
            return self
        out = None
        if self.csv_path is not None:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            out = self.csv_path.open("w", encoding="utf-8", newline="\n")
            out.write(",".join(FIELDS) + "\n")
        self._thread = threading.Thread(target=self._read, args=(self._proc, out), daemon=True)
        self._thread.start()
        return self

    def _read(self, proc: subprocess.Popen[str], out: IO[str] | None) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                if not line.strip():
                    continue
                with self._lock:
                    self.peak.add(line.split(","))
                if out is not None:
                    out.write(line if line.endswith("\n") else line + "\n")
                    out.flush()
        finally:
            if out is not None:
                out.close()

    @property
    def running(self) -> bool:
        return self._proc is not None

    def stop(self) -> Peak | None:
        if self._proc is None:
            return None
        if self._proc.poll() is None:
            self._proc.terminate()
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        if self._thread is not None:
            self._thread.join(timeout=10)
        with self._lock:
            return self.peak
