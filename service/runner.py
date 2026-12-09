"""
runner.py - invoke the service-delivered, self-built ELF sample.

Every diagnostic request triggers a fresh run of the ELF sample
(``native/dist/bin/cal_sample`` in a source checkout, or
``/opt/cal-diagnostic/bin/cal_sample`` inside the Docker image).  The sample
process itself processes all 4096 records in one process and emits one JSON
document on stdout.  This module only locates the sample, runs it and parses
its report; it never caches a run, so each API call is a genuine rerun.

Two families of runs are supported:

* ``run_sample()`` - the normal batch diagnosis (the sample must exit 0);
* ``run_fault_sample()`` - fault injection.  The sample is asked to raise a
  real SIGILL from inside the loaded ``libcal.so`` (record 1 = old mapping
  still executing after the on-disk file was swapped; record 2 = new
  mapping) or to exit cleanly before calibration starts.  A fatal signal is
  an expected outcome here, so the JSON report is parsed regardless of the
  process exit status, and the actual wait status is reported too.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SERVICE_DIR = Path(__file__).resolve().parent
REPO_ROOT = SERVICE_DIR.parents[0]  # /workspace when laid out as service/app.py

SAMPLE_REL_BIN = Path("bin") / "cal_sample"
SAMPLE_REL_LIBS = Path("libs")

# Fault modes accepted by the delivered sample (mirrors native/sample.c).
FAULT_MODES = ("record1", "record2", "early-exit", "none")

SIGILL_NUMBER = int(signal.SIGILL)


class SampleError(RuntimeError):
    """The ELF sample could not be run or produced an invalid report."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FaultSampleError(SampleError):
    """The fault run produced no usable report (unexpected internal error)."""


def resolve_sample_root() -> Path:
    """Locate the delivered sample root (containing bin/ and libs/)."""
    candidates = []
    env_root = os.environ.get("CAL_SAMPLE_ROOT")
    if env_root:
        candidates.append(Path(env_root))
    # Docker image layout (see Dockerfile).
    candidates.append(Path("/opt/cal-diagnostic"))
    # Native checkout build output: <repo>/native/dist.
    candidates.append(REPO_ROOT / "native" / "dist")

    for root in candidates:
        bin_path = root / SAMPLE_REL_BIN
        old_lib = root / SAMPLE_REL_LIBS / "old" / "libcal.so"
        new_lib = root / SAMPLE_REL_LIBS / "new" / "libcal.so"
        if bin_path.is_file() and os.access(bin_path, os.X_OK) and \
                old_lib.is_file() and new_lib.is_file():
            return root.resolve()

    searched = ", ".join(str(c) for c in candidates)
    raise SampleError(
        "ELF sample not found; expected bin/cal_sample and "
        "libs/{old,new}/libcal.so under one of: " + searched
    )


SAMPLE_ROOT: Path = resolve_sample_root()
SAMPLE_BIN: Path = SAMPLE_ROOT / SAMPLE_REL_BIN
LIB_ROOT: Path = SAMPLE_ROOT / SAMPLE_REL_LIBS

DEFAULT_TIMEOUT_SECONDS = 60


def _read_build_id(path: Path) -> Optional[str]:
    """Best-effort read of NT_GNU_BUILD_ID from an ELF file, stdlib only.

    Used only to cross-check the Build ID the sample reported from its mapped
    PT_NOTE against the delivered files; it never substitutes for the
    runtime value.
    """
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if len(data) < 64 or data[:4] != b"\x7fELF":
        return None
    if data[4] != 2 or data[5] != 1:  # ELFCLASS64, little-endian
        return None
    try:
        import struct

        (e_phoff,) = struct.unpack_from("<Q", data, 0x20)
        (e_phentsize,) = struct.unpack_from("<H", data, 0x36)
        (e_phnum,) = struct.unpack_from("<H", data, 0x38)
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            (p_type, _flags, p_offset, p_vaddr, _paddr, p_filesz, _memsz,
             _align) = struct.unpack_from("<IIQQQQQQ", data, off)
            if p_type != 4:  # PT_NOTE
                continue
            notes = data[p_offset:p_offset + p_filesz]
            pos = 0
            while pos + 12 <= len(notes):
                namesz, descsz, ntype = struct.unpack_from("<III", notes, pos)
                name_off = pos + 12
                desc_off = (name_off + namesz + 3) & ~3
                next_off = desc_off + ((descsz + 3) & ~3)
                if desc_off + descsz > len(notes):
                    break
                if ntype == 3 and namesz == 4 and notes[name_off:name_off + 4] == b"GNU\x00":
                    return notes[desc_off:desc_off + descsz].hex()
                if next_off <= pos:
                    break
                pos = next_off
    except (struct.error, ValueError):
        return None
    return None


def delivered_build_ids() -> Dict[str, Optional[str]]:
    """Build IDs of the two delivered same-named library versions."""
    return {
        "old": _read_build_id(LIB_ROOT / "old" / "libcal.so"),
        "new": _read_build_id(LIB_ROOT / "new" / "libcal.so"),
    }


def _decode(data: bytes | None) -> str:
    return data.decode("utf-8", "replace") if data else ""


def _termination_from_status(
    returncode: Optional[int], signal_number: Optional[int]
) -> Dict[str, Any]:
    windows = os.name == "nt"
    if signal_number is not None:
        return {
            "kind": "signal",
            "signal": signal_number,
            "signal_name": (
                signal.Signals(signal_number).name
                if signal_number in signal.Signals._value2member_map_
                else f"SIG{signal_number}"
            ),
            "exit_status": None,
            "shell_expected": f"{128 + signal_number} (128+{signal_number})",
        }
    if returncode is None:
        return {"kind": "unknown", "signal": None, "signal_name": None,
                "exit_status": None, "shell_expected": None}
    return {
        "kind": "clean_exit",
        "signal": None,
        "signal_name": None,
        "exit_status": returncode,
        "shell_expected": str(returncode),
    }


def run_sample(timeout: int = DEFAULT_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """Run the ELF sample once (normal batch mode) and parse its report."""
    env = os.environ.copy()
    # The sample normally derives ../libs from /proc/self/exe; set the root
    # explicitly so the layout is unambiguous.
    env["CAL_LIB_ROOT"] = str(LIB_ROOT)

    started = time.monotonic()
    try:
        proc = subprocess.run(
            [str(SAMPLE_BIN)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        raise SampleError(
            f"ELF sample timed out after {timeout}s",
            stderr=(stderr or "")[-4000:],
        ) from exc
    except OSError as exc:
        raise SampleError(f"failed to exec ELF sample {SAMPLE_BIN}: {exc}") from exc

    elapsed_ms = (time.monotonic() - started) * 1000.0
    stdout = proc.stdout.decode("utf-8", "replace") if proc.stdout else ""
    stderr = proc.stderr.decode("utf-8", "replace") if proc.stderr else ""

    if proc.returncode != 0:
        error = None
        try:
            payload = json.loads(stdout)
            if isinstance(payload, dict):
                error = payload.get("error")
        except (json.JSONDecodeError, ValueError):
            error = None
        raise SampleError(
            error or f"ELF sample exited with status {proc.returncode}",
            returncode=proc.returncode,
            stdout=stdout[-4000:],
            stderr=stderr[-4000:],
        )

    try:
        report = json.loads(stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        raise SampleError(
            f"ELF sample emitted invalid JSON: {exc}",
            stdout=stdout[-4000:],
            stderr=stderr[-4000:],
        ) from exc

    if not isinstance(report, dict) or report.get("ok") is not True:
        raise SampleError(
            (report or {}).get("error") if isinstance(report, dict) else
            "ELF sample reported failure",
            stdout=stdout[-4000:],
            stderr=stderr[-4000:],
        )

    report["_elapsed_ms"] = round(elapsed_ms, 2)
    report["_sample_bin"] = str(SAMPLE_BIN)
    report["_exit_status"] = proc.returncode
    return report


def run_fault_sample(
    mode: str, timeout: int = DEFAULT_TIMEOUT_SECONDS
) -> Dict[str, Any]:
    """Run the ELF sample in a fault-injection mode and parse its report.

    ``mode`` is one of ``FAULT_MODES``.  For ``record1`` / ``record2`` the
    process is expected to die of SIGILL after printing its JSON report; the
    report is parsed regardless of the exit status, and the observed
    (actual) wait status is attached under ``_runtime_termination``.
    """
    if mode not in FAULT_MODES:
        raise FaultSampleError(
            f"unknown fault mode {mode!r}; expected one of {list(FAULT_MODES)}"
        )

    env = os.environ.copy()
    env["CAL_LIB_ROOT"] = str(LIB_ROOT)

    started = time.monotonic()
    try:
        proc = subprocess.run(
            [str(SAMPLE_BIN), "--fault", mode],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = _decode(exc.stderr if isinstance(exc.stderr, bytes) else exc.stderr)
        raise FaultSampleError(
            f"fault sample timed out after {timeout}s",
            stderr=(stderr or "")[-4000:],
        ) from exc
    except OSError as exc:
        raise FaultSampleError(
            f"failed to exec ELF sample {SAMPLE_BIN}: {exc}"
        ) from exc

    elapsed_ms = (time.monotonic() - started) * 1000.0
    stdout = _decode(proc.stdout)
    stderr = _decode(proc.stderr)

    # subprocess.run in POSIX returns the negative signal number as
    # returncode when the child was killed by a signal.
    returncode = proc.returncode
    signal_number = -returncode if returncode is not None and returncode < 0 else None

    report: Optional[Dict[str, Any]] = None
    parse_error: Optional[str] = None
    text = stdout.strip()
    if text:
        # The report is a single JSON line/document; be tolerant of any
        # trailing blank lines the handler might add.
        for candidate in (text, text.splitlines()[0]):
            try:
                parsed = json.loads(candidate)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(parsed, dict):
                report = parsed
                break
        if report is None:
            parse_error = "fault sample stdout was not valid JSON"

    if report is None:
        raise FaultSampleError(
            parse_error or f"fault sample produced no report (exit {returncode})",
            returncode=returncode,
            stdout=stdout[-4000:],
            stderr=stderr[-4000:],
        )

    report["_elapsed_ms"] = round(elapsed_ms, 2)
    report["_sample_bin"] = str(SAMPLE_BIN)
    report["_fault_mode"] = mode
    report["_exit_status"] = returncode
    report["_signal_number"] = signal_number
    report["_runtime_termination"] = _termination_from_status(
        returncode, signal_number
    )
    report["_stderr_tail"] = stderr[-4000:]
    report["_delivered_build_ids"] = delivered_build_ids()
    return report
