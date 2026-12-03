"""Stands in for `nvidia-smi --query-gpu=... -lms=N`: prints three samples (the second one
hot and thermally slowed), then waits to be stopped like the real command."""

import sys
import time

ROWS = [
    "13:00:00, 41.0, N/A, 120.5, 30, 9000, 35, 1500, Not Active, Not Active, Not Active",
    "13:00:02, 83.2, N/A, 341.0, 99, 11800, 78, 1700, Active, Not Active, Active",
    "13:00:04, 79.9, [N/A], 300.0, 97, 11750, 80, 1690, Not Active, Not Active, Not Active",
]
for row in ROWS:
    print(row, flush=True)
time.sleep(60 if "--hold" in sys.argv else 0)
