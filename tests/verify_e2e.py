#!/usr/bin/env python3
"""
verify_e2e.py - end-to-end self-check for the calibration diagnostic service.

It (1) builds the ELF sample if needed, (2) runs the sample directly and
checks the incident anchors, then (3) starts the Python API on an ephemeral
port and exercises every documented endpoint / alias / error case over HTTP.

Usage:  python3 tests/verify_e2e.py [port]
Exit code 0 only if every check passes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "native" / "dist"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18080
BASE = f"http://127.0.0.1:{PORT}"

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        FAILURES.append(label)


def http_get(path: str, timeout: int = 60):
    req = urllib.request.Request(BASE + path, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body), dict(exc.headers)
        except json.JSONDecodeError:
            return exc.code, {"_raw": body}, dict(exc.headers)
    except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
        return 0, {"_transport_error": str(exc)}, {}


def http_post(path: str, payload: dict, timeout: int = 60):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"_raw": body}


def wait_health(timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            status, body, _ = http_get("/health", timeout=5)
            if status == 200 and body.get("ok"):
                return
            last = (status, body)
        except Exception as exc:  # server still starting
            last = exc
        time.sleep(0.5)
    raise RuntimeError(f"API did not become healthy: {last!r}")


def main() -> int:
    # 1) build ----------------------------------------------------------------
    if not (DIST / "bin" / "cal_sample").is_file():
        print("[verify] building native sample ...")
        subprocess.run(["bash", str(ROOT / "native" / "build.sh")],
                       check=True, cwd=str(ROOT))

    # 2) direct sample run ----------------------------------------------------
    print("[verify] running ELF sample directly ...")
    proc = subprocess.run([str(DIST / "bin" / "cal_sample")],
                          capture_output=True, text=True, timeout=60,
                          env={**os.environ, "CAL_LIB_ROOT": str(DIST / "libs")})
    check(proc.returncode == 0, "sample exits 0", proc.stderr[-1000:])
    sample = json.loads(proc.stdout)
    check(sample["completed"] == 4096 and len(sample["records"]) == 4096,
          "sample processes 4096 records in one process")
    old_bid = sample["build_ids"]["old"]
    new_bid = sample["build_ids"]["new"]
    by = {r["n"]: r for r in sample["records"]}
    check((by[1]["value"], by[1]["build_id"], by[1]["instance"]) ==
          (101, old_bid, 1), "sample anchor record 1 = 101/old/instance1")
    check((by[2]["value"], by[2]["build_id"], by[2]["instance"]) ==
          (102, new_bid, 2), "sample anchor record 2 = 102/new/instance2")
    check((by[3]["value"], by[3]["build_id"], by[3]["instance"]) ==
          (101, old_bid, 3), "sample anchor record 3 = 101/old/instance3")
    load_types = [e["type"] for e in sample["events"]]
    check(load_types.count("load") == 3 and load_types.count("unload") == 3,
          "sample emits 3 real loads and 3 real unloads")

    # 2b) fault modes run directly against the sample ------------------------
    print("[verify] exercising fault modes directly ...")
    fault_runs = {}
    for mode in ("record1", "record2", "early-exit"):
        fp = subprocess.run([str(DIST / "bin" / "cal_sample"), "--fault", mode],
                            capture_output=True, text=True, timeout=60,
                            env={**os.environ,
                                 "CAL_LIB_ROOT": str(DIST / "libs")})
        try:
            frep = json.loads(fp.stdout.strip().splitlines()[0])
        except (json.JSONDecodeError, IndexError):
            frep = {}
        fault_runs[mode] = (fp, frep)
        if mode in ("record1", "record2"):
            check(fp.returncode == -4,
                  f"sample --fault {mode} really dies of SIGILL",
                  f"rc={fp.returncode} stderr={fp.stderr[-500:]}")
            check(frep.get("termination", {}).get("signal_name") == "SIGILL",
                  f"sample --fault {mode} reports SIGILL as actual cause")
            check(frep.get("location_known") is True,
                  f"sample --fault {mode} reports a known fault location")
            expected_bid = old_bid if mode == "record1" else new_bid
            check(frep.get("faulting_library", {}).get("build_id") == expected_bid,
                  f"sample --fault {mode} Build ID is the delivered "
                  f"{'old' if mode == 'record1' else 'new'} library")
            check(frep.get("faulting_instruction", {}).get("virtual_address") ==
                  "0x1120",
                  f"sample --fault {mode} instruction virtual address")
        else:
            check(fp.returncode == 0 and
                  frep.get("termination", {}).get("kind") == "clean_exit",
                  "sample --fault early-exit exits cleanly before calibration")
            check(frep.get("location_known") is False,
                  "sample --fault early-exit marks location unknown")

    # rerun the same faults and confirm the Build ID / virtual address do not
    # depend on where the loader happened to map the library.
    repeats = {}
    for mode in ("record1", "record2"):
        p = subprocess.run([str(DIST / "bin" / "cal_sample"), "--fault", mode],
                           capture_output=True, text=True, timeout=60,
                           env={**os.environ, "CAL_LIB_ROOT": str(DIST / "libs")})
        repeats[mode] = json.loads(p.stdout.strip().splitlines()[0])
    for mode in ("record1", "record2"):
        first = fault_runs[mode][1]
        again = repeats[mode]
        same = (
            first.get("faulting_library", {}).get("build_id") ==
            again.get("faulting_library", {}).get("build_id") and
            first.get("faulting_instruction", {}).get("virtual_address") ==
            again.get("faulting_instruction", {}).get("virtual_address")
        )
        check(same, f"sample --fault {mode} Build ID/VA stable across reruns")
        # The runtime address and load bias should differ (ASLR), proving the
        # reported values are not just the runtime address.
        check(first.get("faulting_instruction", {}).get("runtime_address") !=
              again.get("faulting_instruction", {}).get("runtime_address"),
              f"sample --fault {mode} runtime address differs (ASLR active)")


    # 3) start API ------------------------------------------------------------
    print(f"[verify] starting API on port {PORT} ...")
    env = {**os.environ, "CAL_SAMPLE_ROOT": str(DIST),
           "HOST": "127.0.0.1", "LISTEN_PORTS": str(PORT)}
    server = subprocess.Popen(
        [sys.executable, str(ROOT / "service" / "app.py")],
        cwd=str(ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        wait_health()
        status, health, _ = http_get("/health")
        check(status == 200 and health["status"] == "ok", "GET /health")
        check(health["total_records"] == 4096, "health reports 4096 batch")

        # 4) diagnose the three anchors via query string ------------------
        expected = {
            1: (101, old_bid, 1),
            2: (102, new_bid, 2),
            3: (101, old_bid, 3),
        }
        run_ids = []
        for n, (val, bid, inst) in expected.items():
            status, rep, headers = http_get(f"/api/diagnose?record={n}")
            run_ids.append(rep.get("run_id"))
            check(status == 200 and rep.get("ok") is True,
                  f"GET /api/diagnose?record={n} -> 200", str(rep)[:300])
            check(rep.get("calibration_value") == val,
                  f"record {n} calibration_value == {val}",
                  f"got {rep.get('calibration_value')}")
            check(rep.get("build_id") == bid,
                  f"record {n} build_id matches executed mapping",
                  f"got {rep.get('build_id')}")
            check(rep.get("load_instance") == inst,
                  f"record {n} load_instance == {inst}",
                  f"got {rep.get('load_instance')}")
            check(rep.get("completed") == 4096 and
                  rep["batch"]["completed"] == 4096,
                  f"record {n} reports batch completed=4096")
            ev_types = [e["type"] for e in rep["events"]]
            check("load" in ev_types and "unload" in ev_types and
                  "library_swap" in ev_types and "library_restore" in ev_types,
                  f"record {n} report lists load/unload/swap/restore events")
            lu = rep["load_unload_events"]
            check(any(e["type"] == "unload" and e.get("verified_unmapped") is True
                      for e in lu),
                  f"record {n} events contain verified unloads")
            check(rep.get("scenario_all_checks_passed") is True,
                  f"record {n} scenario checks all pass",
                  json.dumps(rep.get("scenario_checks"), ensure_ascii=False))
            check(headers.get("X-Run-Id") == rep.get("run_id"),
                  f"record {n} X-Run-Id header")

        # 5) each request reruns the sample (fresh run id / pid) ----------
        status, r1, _ = http_get("/api/diagnose?record=1")
        status, r2, _ = http_get("/api/diagnose?record=1")
        check(r1["run_id"] != r2["run_id"], "consecutive calls rerun sample "
              "(distinct run_id)")
        check(r1["sample_pid"] != r2["sample_pid"], "rerun uses a fresh "
              "sample process pid")

        # 6) route / alias coverage ----------------------------------------
        for path in ("/diagnose/1", "/api/diagnose/2", "/api/v1/diagnose/3",
                     "/v1/diagnose/1", "/api/records/2", "/records/3",
                     "/diagnose?record=2", "/api/report?record=3",
                     "/api/diagnose?record_id=1"):
            status, rep, _ = http_get(path)
            check(status == 200 and rep.get("ok") is True and
                  rep.get("record") in (1, 2, 3),
                  f"alias GET {path} works")

        status, rep = http_post("/api/diagnose", {"record": 1})
        check(status == 200 and rep.get("calibration_value") == 101 and
              rep.get("load_instance") == 1,
              "POST /api/diagnose JSON {record:1}")
        status, rep = http_post("/diagnose", {"record_number": 3})
        check(status == 200 and rep.get("build_id") == old_bid and
              rep.get("load_instance") == 3,
              "POST /diagnose accepts record_number alias")
        status, rep = http_post("/api/v1/diagnose", {"record_id": 2})
        check(status == 200 and rep.get("calibration_value") == 102 and
              rep.get("load_instance") == 2,
              "POST /api/v1/diagnose accepts record_id alias")

        # 7) arbitrary record + boundaries --------------------------------
        status, rep, _ = http_get("/api/diagnose?record=4096")
        check(status == 200 and rep["calibration_value"] == 101 and
              rep["load_instance"] == 3 and rep["build_id"] == old_bid,
              "record 4096 (last) uses reloaded old instance 3")
        status, rep, _ = http_get("/api/diagnose?record=4")
        check(status == 200 and rep["load_instance"] == 3,
              "record 4 uses instance 3")

        status, rep, _ = http_get("/api/diagnose?record=0")
        check(status == 400 and rep.get("ok") is False, "record=0 -> 400")
        status, rep, _ = http_get("/api/diagnose?record=4097")
        check(status == 400, "record=4097 -> 400")
        status, rep, _ = http_get("/api/diagnose")
        check(status == 400, "missing record -> 400")
        status, rep, _ = http_get("/api/diagnose?record=abc")
        check(status == 400, "non-numeric record -> 400")
        status, rep, _ = http_get("/nope")
        check(status == 404, "unknown path -> 404")

        # 8) full run endpoint --------------------------------------------
        status, full, _ = http_get("/api/run")
        check(status == 200 and len(full.get("records", [])) == 4096 and
              full.get("completed") == 4096, "GET /api/run returns all records")

        # 8b) fault endpoint over HTTP ------------------------------------
        status, frep, fheaders = http_get("/api/fault/record1")
        check(status == 200 and frep.get("ok") is True,
              "GET /api/fault/record1 -> 200", str(frep)[:300])
        check(frep.get("termination", {}).get("kind") == "signal" and
              frep.get("termination", {}).get("signal_name") == "SIGILL" and
              frep.get("termination", {}).get("terminated_as_expected") is True,
              "fault record1 reports actual termination SIGILL")
        check(frep.get("build_id") == old_bid and
              frep.get("variant") == "old" and frep.get("load_instance") == 1,
              "fault record1: Build ID is old mapping, instance 1",
              f"got {frep.get('build_id')}/{frep.get('variant')}/"
              f"{frep.get('load_instance')}")
        check(isinstance(frep.get("virtual_address"), str) and
              frep["virtual_address"].startswith("0x") and
              frep.get("location_known") is True,
              "fault record1 reports a known virtual address")
        check(frep.get("all_checks_passed") is True,
              "fault record1 all checks pass", json.dumps(frep.get("checks")))
        check(fheaders.get("X-Run-Id") == frep.get("run_id"),
              "fault record1 X-Run-Id header")

        status, frep2, _ = http_get("/api/fault?mode=record2")
        check(status == 200 and frep2.get("build_id") == new_bid and
              frep2.get("variant") == "new" and
              frep2.get("load_instance") == 2,
              "fault record2: Build ID is new mapping, instance 2",
              f"got {frep2.get('build_id')}/{frep2.get('variant')}/"
              f"{frep2.get('load_instance')}")
        check(frep2.get("termination", {}).get("signal_name") == "SIGILL",
              "fault record2 reports actual termination SIGILL")

        # same fault twice: Build ID + virtual address stable, runtime
        # address/load bias differ because of ASLR / load position.
        status, frep_again, _ = http_get("/api/fault/record1")
        check(frep_again.get("build_id") == frep.get("build_id") and
              frep_again.get("virtual_address") == frep.get("virtual_address"),
              "fault record1 Build ID and VA stable across two API runs")
        check(frep_again.get("run_id") != frep.get("run_id") and
              frep_again.get("sample_pid") != frep.get("sample_pid"),
              "fault rerun uses a fresh sample process")

        status, fex, _ = http_get("/api/fault/early-exit")
        check(status == 200 and fex.get("ok") is True and
              fex.get("termination", {}).get("kind") == "clean_exit" and
              fex.get("termination", {}).get("exit_status") == 0,
              "fault early-exit reports clean exit 0")
        check(fex.get("location_known") is False and
              fex.get("build_id") is None and fex.get("virtual_address") is None,
              "fault early-exit marks location unknown")

        status, fr = http_post("/api/fault", {"mode": "record2"})
        check(status == 200 and fr.get("build_id") == new_bid and
              fr.get("termination", {}).get("signal_name") == "SIGILL",
              "POST /api/fault {\"mode\":\"record2\"}")

        for bad in ("/api/fault/bogus", "/api/fault", "/api/fault?mode=nope"):
            status, br, _ = http_get(bad)
            check(status == 400 and br.get("ok") is False,
                  f"invalid fault request {bad} -> 400", str(br)[:200])

        # the pre-existing batch diagnosis still works after a fault run.
        status, rep, _ = http_get("/api/diagnose?record=2")
        check(status == 200 and rep.get("calibration_value") == 102 and
              rep.get("build_id") == new_bid,
              "batch diagnose still works after fault requests")

        # 9) index page ----------------------------------------------------
        try:
            with urllib.request.urlopen(BASE + "/", timeout=5) as resp:
                page = resp.read().decode("utf-8")
            check(resp.status == 200 and "4096" in page and "Build ID" in page,
                  "GET / serves documentation page")
        except Exception as exc:  # pragma: no cover
            check(False, "GET / serves documentation page", str(exc))

    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()

    print(f"\n[verify] {CHECKS - len(FAILURES)}/{CHECKS} checks passed")
    if FAILURES:
        print("[verify] FAILURES:")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("[verify] ALL E2E CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
