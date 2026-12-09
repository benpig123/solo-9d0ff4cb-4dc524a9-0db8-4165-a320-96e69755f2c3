#!/usr/bin/env python3
"""
app.py - Linux diagnostic API for the chromatic calibration library swap.

Each diagnostic request reruns the service-delivered ELF sample (a fresh
process that processes all 4096 records in one process) and answers for the
caller-selected record with:

  * the record's calibration value,
  * the Build ID of the library mapping that actually executed it,
  * the loader instance number (dlopen generation),
  * the full-batch completion count,
  * the real load/unload/swap events observed via dlopen/dlclose and
    /proc/self/maps verification.

The service uses only the Python standard library.  It can be started
directly (`python3 service/app.py`) or via Docker Compose (`docker compose up
--build`).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from runner import (  # noqa: E402
    FaultSampleError, SampleError, run_fault_sample, run_sample, FAULT_MODES,
    SAMPLE_BIN, LIB_ROOT,
)

TOTAL_RECORDS = 4096
SERVICE_NAME = "calibration-library-diagnostic-api"
SERVICE_VERSION = "1.1.0"
SIGILL_NUMBER = 4
# Modes the HTTP fault API exposes (the sample also understands "none").
API_FAULT_MODES = ("record1", "record2", "early-exit")

HOST = os.environ.get("HOST", "0.0.0.0")


def _listen_ports() -> list[int]:
    raw = os.environ.get("LISTEN_PORTS") or os.environ.get("PORT") or "8080"
    ports = []
    for chunk in str(raw).split(","):
        chunk = chunk.strip()
        if chunk:
            ports.append(int(chunk))
    return ports or [8080]


INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>色度标定仪 · 算法库换版诊断 API</title>
<style>
body{font-family:-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
     margin:0;background:#0f1420;color:#e6e9f2;line-height:1.6}
main{max-width:960px;margin:0 auto;padding:32px 24px 64px}
h1{font-size:24px;margin:0 0 4px}
h2{font-size:18px;margin:28px 0 8px;color:#9ec1ff}
code,pre{font-family:"SFMono-Regular",Consolas,"Liberation Mono",monospace}
code{background:#1c2436;padding:2px 6px;border-radius:4px;color:#ffd479}
pre{background:#111827;border:1px solid #26304a;border-radius:8px;padding:14px;
    overflow-x:auto;font-size:13px}
table{border-collapse:collapse;width:100%;margin:8px 0;font-size:14px}
th,td{border:1px solid #2a3550;padding:8px 10px;text-align:left;vertical-align:top}
th{background:#182036}
a{color:#7db0ff}
.muted{color:#9aa3bd}
.badge{display:inline-block;background:#1d3a2a;color:#7ee2a8;border:1px solid #2f6b4c;
       border-radius:999px;padding:1px 10px;font-size:12px;margin-left:8px}
</style>
</head>
<body><main>
<h1>色度标定仪算法库换版诊断 API <span class="badge">ELF Build ID · dlopen 实例</span></h1>
<p class="muted">每次请求都会重新执行随服务交付的自有 ELF 样例
<code>cal_sample</code>：在同一进程内处理 <b>4096</b> 条记录，并真实完成
两版同名 <code>libcal.so</code> 的换库、卸载与重装。</p>

<h2>调用方式</h2>
<pre>curl "http://localhost:8080/api/diagnose?record=1"
curl "http://localhost:8080/api/diagnose/2"
curl -X POST http://localhost:8080/api/diagnose \
     -H 'Content-Type: application/json' -d '{"record":3}'
curl "http://localhost:8080/api/fault/record1"    # 旧库执行中真实 SIGILL（换库后）
curl "http://localhost:8080/api/fault/record2"    # 新库执行中真实 SIGILL
curl "http://localhost:8080/api/fault/early-exit" # 标定开始前提前退出
curl http://localhost:8080/healthcurl http://localhost:8080/api/run        # 完整 4096 条记录与全部事件</pre>

<h2>故障诊断 API（本次新增）</h2>
<p class="muted">调用方指定随附 ELF 样例在标定时从库内触发 <b>真实 SIGILL</b>，
或指定在开始标定前退出。样例退出后 API 报告 <b>实际终止原因</b>；
SIGILL 时给出故障指令所属库的 <b>Build ID</b> 与该指令在 ELF 中的
<b>虚拟地址</b>（运行时地址减去装载偏移，复跑不随装载位置变化）。
提前退出时位置标为未知（<code>location_known=false</code>）。</p>
<pre>GET  /api/fault?mode=record1|record2|early-exit   （也接受 /api/fault/&lt;mode&gt;）
POST /api/fault  {"mode": "record1"}</pre>
<table>
<tr><th>mode</th><th>情形</th><th>期望终止</th><th>故障库</th><th>虚拟地址</th></tr>
<tr><td><code>record1</code></td><td>1 号在旧库执行中出错：磁盘同名库已换新版，仍执行旧映射</td><td>SIGILL (128+4)</td><td>旧版 A，装载实例 1</td><td>稳定值</td></tr>
<tr><td><code>record2</code></td><td>2 号在新版库执行中出错</td><td>SIGILL (128+4)</td><td>新版 B，装载实例 2</td><td>稳定值</td></tr>
<tr><td><code>early-exit</code></td><td>开始标定前退出（未装载任何库）</td><td>exit 0</td><td>null</td><td>null（未知）</td></tr>
</table>

<h2>三个关键记录（每次重跑结果一致）</h2>
<table>
<tr><th>记录号</th><th>经过</th><th>标定值</th><th>实际执行 Build ID</th><th>装载实例号</th></tr>
<tr><td>1</td><td>旧库实例 1 开始，同名库原子换版后才完成（执行的仍是旧映射）</td><td><b>101</b></td><td>旧版 A</td><td>1</td></tr>
<tr><td>2</td><td>换库后在新库实例 2 上首先完成</td><td><b>102</b></td><td>新版 B</td><td>2</td></tr>
<tr><td>3</td><td>旧库被真正 dlclose（maps 核实消失）后，同一旧 inode 重新装入为实例 3</td><td><b>101</b></td><td>旧版 A（与 1 相同）</td><td>3（与 1 不同）</td></tr>
</table>
<p class="muted">全批完成数：4096 / 4096。响应中的 <code>events</code> 与
<code>load_unload_events</code> 列出全部实际 load / unload / swap / restore 事件，
每条装卸事件均带 <code>/proc/self/maps</code> 核验结果与 Build ID 一致性校验。</p>

<h2>字段速查</h2>
<table>
<tr><th>字段</th><th>含义</th></tr>
<tr><td><code>calibration_value</code> / <code>value</code></td><td>所选记录的标定值</td></tr>
<tr><td><code>build_id</code> / <code>buildId</code></td><td>实际执行该记录的库映射的 NT_GNU_BUILD_ID（由函数地址经 dl_iterate_phdr 从映射的 PT_NOTE 读取）</td></tr>
<tr><td><code>load_instance</code> / <code>instance</code></td><td>该记录所用的装载实例号（进程内每次真正新装入递增）</td></tr>
<tr><td><code>batch.completed</code> / <code>completed</code></td><td>全批完成记录数（4096）</td></tr>
<tr><td><code>termination</code>（故障 API）</td><td>实际终止原因：信号/退出码，由父进程 wait 状态实测</td></tr>
<tr><td><code>faulting_library</code> / <code>build_id</code>（故障 API）</td><td>故障指令所属库及其映射的 Build ID（SIGILL 时）</td></tr>
<tr><td><code>faulting_instruction.virtual_address</code>（故障 API）</td><td>故障指令在 ELF 中的虚拟地址（运行时 - 装载偏移，复跑稳定）</td></tr>
<tr><td><code>location_known</code>（故障 API）</td><td>提前退出时为 false（位置未知）</td></tr>
<tr><td><code>events</code></td><td>完整时间线事件（含实际装卸事件及核验标志）</td></tr>
<tr><td><code>anchors</code> / <code>scenario_checks</code></td><td>1/2/3 号记录的对照与一致性断言结果</td></tr>
</table>
</main></body></html>
"""


def _fault_mode_from_value(raw: Any) -> Optional[str]:
    """Accept only the documented fault modes (record1/record2/early-exit)."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().lower()
    mode = {
        "record1": "record1", "record-1": "record1", "record_1": "record1",
        "1": "record1",
        "record2": "record2", "record-2": "record2", "record_2": "record2",
        "2": "record2",
        "early-exit": "early-exit", "early_exit": "early-exit",
        "earlyexit": "early-exit", "exit": "early-exit",
    }.get(text)
    return mode


def _record_from_value(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        n = raw
    else:
        text = str(raw).strip()
        if not re.fullmatch(r"\d{1,5}", text):
            return None
        n = int(text)
    if 1 <= n <= TOTAL_RECORDS:
        return n
    return None


def build_fault_diagnosis(run: Dict[str, Any], mode: str) -> Dict[str, Any]:
    """Normalise the sample's fault report into the API response.

    The authoritative values come from the sample's SIGILL handler, which
    reads the faulting instruction pointer and maps it to the loaded object
    with ``dl_iterate_phdr``.  The Build ID is read from that object's
    *mapped* PT_NOTE and the virtual address is ``runtime_ip - load_bias``,
    so both are independent of where the loader put the library.
    """
    report = run if isinstance(run, dict) else {}
    termination_report = report.get("termination") or {}
    runtime_term = run.get("_runtime_termination") or {}

    # What actually happened, measured on THIS run by the parent process.
    actual = dict(runtime_term)
    actual["sample_returncode"] = run.get("_exit_status")
    actual["sample_signal"] = run.get("_signal_number")
    actual["reported_kind"] = termination_report.get("kind")
    actual["reported_signal"] = termination_report.get("signal")
    actual["reported_signal_name"] = termination_report.get("signal_name")
    actual["reported_exit_status"] = termination_report.get("exit_status")

    expected_kind = "clean_exit" if mode == "early-exit" else "signal"
    if mode == "early-exit":
        terminated_as_expected = (
            actual.get("kind") == "clean_exit"
            and actual.get("exit_status") == 0
        )
    else:
        terminated_as_expected = (
            actual.get("kind") == "signal"
            and actual.get("signal") == SIGILL_NUMBER
        )
    actual["expected_kind"] = expected_kind
    actual["terminated_as_expected"] = terminated_as_expected

    lib = report.get("faulting_library") or {}
    insn = report.get("faulting_instruction") or {}
    location_known = bool(report.get("location_known")) and bool(lib.get("build_id"))

    build_id = lib.get("build_id") if location_known else None
    virtual_address = insn.get("virtual_address") if location_known else None

    if mode == "record1":
        expected_variant = "old"
        expected_instance = 1
        description = (
            "SIGILL raised from inside the OLD library mapping while record 1 "
            "was still running after the same-name file on disk had already "
            "been replaced by the new version"
        )
    elif mode == "record2":
        expected_variant = "new"
        expected_instance = 2
        description = (
            "SIGILL raised from inside the NEW library mapping while record 2 "
            "ran on the freshly loaded instance"
        )
    elif mode == "early-exit":
        expected_variant = None
        expected_instance = None
        description = (
            "The sample exited cleanly before calibration started; no "
            "library had been loaded, so the faulting location is unknown"
        )
    else:
        expected_variant = None
        expected_instance = None
        description = "Baseline run without injected fault"

    checks = {
        "mode_valid": mode in API_FAULT_MODES,
        "terminated_as_expected": terminated_as_expected,
        "location_known_matches_mode": (
            location_known if mode != "early-exit" else not location_known
        ),
    }
    if mode in ("record1", "record2"):
        checks["faulting_variant_is_expected"] = lib.get("variant") == expected_variant
        checks["faulting_load_instance_is_expected"] = (
            report.get("load_instance") == expected_instance
        )
        checks["build_id_present"] = bool(build_id)
        checks["virtual_address_present"] = bool(virtual_address)
        delivered_bid = run.get("_delivered_build_ids")
        if isinstance(delivered_bid, dict):
            checks["build_id_is_delivered_" + expected_variant] = (
                build_id == delivered_bid.get(expected_variant)
            )
    else:
        checks["faulting_variant_is_expected"] = None
        checks["faulting_load_instance_is_expected"] = None
        checks["build_id_present"] = None
        checks["virtual_address_present"] = None

    # Drop None entries: they are "not applicable" for the early-exit mode.
    checks = {k: v for k, v in checks.items() if v is not None}

    return {
        "ok": True,
        "service": SERVICE_NAME,
        "service_version": SERVICE_VERSION,
        "schema": report.get("schema", "cal-diagnostic-fault/1"),
        "run_id": report.get("run_id"),
        "sample_pid": report.get("pid"),
        "elapsed_ms": run.get("_elapsed_ms"),
        "mode": mode,
        "scenario": report.get("scenario", mode),
        "fault_record": report.get("fault_record"),
        "interrupt_record": report.get("interrupt_record"),
        "description": description,
        "fault_injection": report.get("fault_injection") or {
            "mode": mode, "triggered": True},
        # ---- actual termination cause (observed by the API on this run) --
        "termination": actual,
        "termination_cause": (
            f"{actual.get('signal_name')} (signal {actual.get('signal')})"
            if actual.get("kind") == "signal"
            else "clean exit (status %s)" % actual.get("exit_status")
        ),
        "exit_status": actual.get("exit_status"),
        "signal": actual.get("signal"),
        "signal_name": actual.get("signal_name"),
        "interrupted": actual.get("kind") == "signal",
        # ---- faulting library / instruction ------------------------------
        "location_known": location_known,
        "faulting_library": lib or None,
        "faulting_library_build_id": build_id,
        "build_id": build_id,
        "buildId": build_id,
        "faulting_instruction": insn or None,
        "faulting_instruction_virtual_address": virtual_address,
        "virtual_address": virtual_address,
        "instruction_address": virtual_address,
        "address_domain": (
            "ELF virtual address within the library file "
            "(runtime address minus the object's load bias)"
        ),
        "stable_across_load_position": True if location_known else None,
        "load_instance": report.get("load_instance"),
        "variant": report.get("variant"),
        "early_exit": bool(report.get("early_exit")),
        "resolved_from_elf": {
            "build_id_method": "mapped PT_NOTE (NT_GNU_BUILD_ID) of the object "
                                "containing the faulting instruction; read via "
                                "dl_iterate_phdr from the function/instruction "
                                "address, never from the file name",
            "virtual_address_method": "faulting runtime address minus the "
                                      "object's load bias",
        },
        "expected": {
            "variant": expected_variant,
            "load_instance": expected_instance,
            "kind": expected_kind,
        },
        "checks": checks,
        "all_checks_passed": all(v is True for v in checks.values()),
        "events": report.get("events"),
        "stderr_tail": run.get("_stderr_tail"),
        "delivered_build_ids": run.get("_delivered_build_ids"),
        "note": (
            "Each request reruns the delivered ELF sample as a fresh process. "
            "The fault is a real illegal-instruction trap executed inside the "
            "loaded libcal.so; the Build ID comes from the mapped PT_NOTE of "
            "the object containing the faulting instruction, and the address "
            "is its ELF virtual address (stable regardless of load position). "
            "Early exit reports location_known=false. The normal batch "
            "diagnosis API (/api/diagnose) is unchanged."
        ),
    }


def build_diagnosis(run: Dict[str, Any], record_no: int) -> Dict[str, Any]:
    records = run.get("records") or []
    by_number = {int(r["n"]): r for r in records if "n" in r}
    rec = by_number.get(record_no)
    if rec is None:
        # Should be impossible for a valid sample, but keep the contract clear.
        raise SampleError(f"sample report has no record {record_no}")

    instances_raw = run.get("instances") or {}
    instances = {int(k): v for k, v in instances_raw.items() if str(k).isdigit()}
    instance_no = int(rec.get("instance", 0))
    instance_detail = instances.get(instance_no, {})

    events = run.get("events") or []
    load_unload_types = {"load", "unload", "library_swap", "library_restore"}
    load_unload_events = [
        e for e in events if e.get("type") in load_unload_types
    ]

    build_ids = run.get("build_ids") or {}
    old_bid = build_ids.get("old")
    new_bid = build_ids.get("new")

    def anchor(n: int) -> Dict[str, Any]:
        r = by_number[n]
        return {
            "record": n,
            "calibration_value": r["value"],
            "build_id": r["build_id"],
            "load_instance": r["instance"],
            "library": run.get("library_name", "libcal.so"),
            "variant": instances.get(int(r["instance"]), {}).get("variant"),
        }

    a1, a2, a3 = anchor(1), anchor(2), anchor(3)

    completed = int(run.get("completed", len(records)))
    total = int(run.get("total_records", TOTAL_RECORDS))

    scenario_checks = {
        "record_1_value_is_101": a1["calibration_value"] == 101,
        "record_2_value_is_102": a2["calibration_value"] == 102,
        "record_3_value_is_101": a3["calibration_value"] == 101,
        "record_1_uses_old_build_id": a1["build_id"] == old_bid,
        "record_2_uses_new_build_id": a2["build_id"] == new_bid,
        "record_3_uses_old_build_id": a3["build_id"] == old_bid,
        "record_1_and_3_same_build_id": a1["build_id"] == a3["build_id"],
        "record_1_and_3_different_load_instance":
            a1["load_instance"] != a3["load_instance"],
        "old_and_new_build_ids_distinct": old_bid != new_bid,
        "batch_all_completed": completed == total == TOTAL_RECORDS,
    }

    return {
        # ---- primary answer (flat, stable field names) ----
        "ok": True,
        "service": SERVICE_NAME,
        "service_version": SERVICE_VERSION,
        "run_id": run.get("run_id"),
        "started_at": run.get("started_at"),
        "sample_pid": run.get("pid"),
        "sample_executable": run.get("executable"),
        "elapsed_ms": run.get("_elapsed_ms"),
        "schema": run.get("schema"),
        "requested_record": record_no,
        "record": record_no,
        "record_number": record_no,
        "selected_record": record_no,
        "found": True,
        "calibration_value": rec["value"],
        "value": rec["value"],
        "calibration": {"record": record_no, "value": rec["value"]},
        "library": run.get("library_name", "libcal.so"),
        "library_name": run.get("library_name", "libcal.so"),
        "library_basename": run.get("library_name", "libcal.so"),
        "variant": instance_detail.get("variant"),
        "build_id": rec["build_id"],
        "buildId": rec["build_id"],
        "build_id_of_executed_library": rec["build_id"],
        "executed_build_id": rec["build_id"],
        "load_instance": instance_no,
        "load_instance_number": instance_no,
        "instance": instance_no,
        "instance_number": instance_no,
        "loader_instance": instance_no,
        "load_instance_detail": instance_detail,
        "instance_detail": instance_detail,
        # ---- batch completion ----
        "total_records": total,
        "total": total,
        "expected_total_records": TOTAL_RECORDS,
        "completed": completed,
        "completed_count": completed,
        "completion_count": completed,
        "records_completed": completed,
        "failed": int(run.get("failed", 0)),
        "all_completed": completed == total,
        "batch": {
            "total_records": total,
            "total": total,
            "expected_total": TOTAL_RECORDS,
            "completed": completed,
            "completed_count": completed,
            "completion_count": completed,
            "failed": int(run.get("failed", 0)),
            "all_completed": completed == total,
            "processed_in_single_process": True,
            "process_pid": run.get("pid"),
        },
        # ---- events ----
        "events": events,
        "load_unload_events": load_unload_events,
        "load_events": [e for e in events if e.get("type") == "load"],
        "unload_events": [e for e in events if e.get("type") == "unload"],
        "swap_events": [
            e for e in events
            if e.get("type") in ("library_swap", "library_restore")
        ],
        # ---- cross-checks / convenience ----
        "build_ids": build_ids,
        "instances": run.get("instances"),
        "anchors": {"1": a1, "2": a2, "3": a3},
        "scenario_checks": scenario_checks,
        "scenario_all_checks_passed": all(scenario_checks.values()),
        "note": (
            "Each request reruns the delivered ELF sample in a fresh process; "
            "build_id is read from the mapped PT_NOTE of the function that "
            "actually executed the selected record."
        ),
    }


class DiagnosticHandler(BaseHTTPRequestHandler):
    server_version = f"{SERVICE_NAME}/{SERVICE_VERSION}"

    # -- helpers --------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(
            "[http] %s - %s\n" % (self.address_string(), fmt % args)
        )

    def _send_json(self, status: int, payload: Dict[str, Any],
                   extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str, **extra: Any) -> None:
        payload = {"ok": False, "error": message}
        payload.update(extra)
        self._send_json(status, payload)

    def _run_and_diagnose(self, record_no: int) -> None:
        try:
            run = run_sample()
        except SampleError as exc:
            self._send_json(502, {
                "ok": False,
                "error": str(exc),
                "sample_returncode": exc.returncode,
                "sample_stderr_tail": exc.stderr[-2000:],
                "sample_stdout_tail": exc.stdout[-2000:],
            })
            return
        try:
            report = build_diagnosis(run, record_no)
        except SampleError as exc:
            self._error(500, str(exc))
            return
        self._send_json(200, report, {"X-Run-Id": str(report.get("run_id"))})

    def _run_fault(self, mode: str) -> None:
        try:
            run = run_fault_sample(mode)
        except FaultSampleError as exc:
            self._send_json(502, {
                "ok": False,
                "error": str(exc),
                "mode": mode,
                "sample_returncode": exc.returncode,
                "sample_stderr_tail": exc.stderr[-2000:],
                "sample_stdout_tail": exc.stdout[-2000:],
            })
            return
        report = build_fault_diagnosis(run, mode)
        self._send_json(200, report, {"X-Run-Id": str(report.get("run_id"))})

    def _run_full(self) -> None:
        try:
            run = run_sample()
        except SampleError as exc:
            self._send_json(502, {
                "ok": False, "error": str(exc),
                "sample_returncode": exc.returncode,
                "sample_stderr_tail": exc.stderr[-2000:],
            })
            return
        self._send_json(200, {"ok": True, **run},
                        {"X-Run-Id": str(run.get("run_id"))})

    # -- routing --------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._send_html(200, INDEX_HTML)
            return

        if path in ("/health", "/api/health", "/healthz", "/ready"):
            self._send_json(200, {
                "ok": True,
                "status": "ok",
                "service": SERVICE_NAME,
                "version": SERVICE_VERSION,
                "sample_bin": str(SAMPLE_BIN),
                "lib_root": str(LIB_ROOT),
                "total_records": TOTAL_RECORDS,
                "listen_ports": _listen_ports(),
            })
            return

        if path in ("/api/run", "/run", "/api/full", "/full"):
            self._run_full()
            return

        # /api/fault/<mode>, /fault/<mode>, /api/v1/fault/<mode> ...
        m = re.fullmatch(
            r"(?:/api)?(?:/v\d+)?/(?:fault|crash|sigill)/([a-z0-9_-]+)",
            path,
        )
        if m:
            mode = _fault_mode_from_value(m.group(1))
            if mode is None:
                self._error(
                    400,
                    "invalid fault mode; expected record1, record2 or "
                    "early-exit",
                    received=m.group(1),
                    valid_modes=list(API_FAULT_MODES),
                )
                return
            self._run_fault(mode)
            return

        if path in ("/fault", "/api/fault", "/api/v1/fault", "/crash",
                    "/api/crash", "/sigill", "/api/sigill"):
            raw = (query.get("mode") or query.get("scenario") or
                   query.get("fault") or query.get("case"))
            mode = _fault_mode_from_value(raw[0] if raw else None)
            if mode is None:
                self._error(
                    400,
                    "missing or invalid 'mode'; use /api/fault?mode=record1 "
                    "(record1 / record2 / early-exit)",
                    received=raw[0] if raw else None,
                    valid_modes=list(API_FAULT_MODES),
                )
                return
            self._run_fault(mode)
            return

        # /diagnose/<n>, /api/diagnose/<n>, /api/v1/diagnose/<n>, ...
        m = re.fullmatch(
            r"(?:/api)?(?:/v\d+)?/(?:diagnose|diagnosis|report|records?)/(\d+)",
            path,
        )
        if m:
            self._run_and_diagnose(int(m.group(1)))
            return

        if path in ("/diagnose", "/api/diagnose", "/api/v1/diagnose",
                    "/v1/diagnose", "/diagnosis", "/api/diagnosis",
                    "/report", "/api/report"):
            raw = (query.get("record") or query.get("record_no") or
                   query.get("record_number") or query.get("record_id") or
                   query.get("recordId") or query.get("n") or
                   query.get("id"))
            record_no = _record_from_value(raw[0] if raw else None)
            if record_no is None:
                self._error(
                    400,
                    "missing or invalid 'record' (integer 1..4096); "
                    "use /api/diagnose?record=1 or POST {\"record\": 1}",
                    valid_range=[1, TOTAL_RECORDS],
                )
                return
            self._run_and_diagnose(record_no)
            return

        self._error(404, f"unknown path: {path}",
                    endpoints=[
                        "GET /health",
                        "GET /api/diagnose?record=1",
                        "GET /api/diagnose/1",
                        "POST /api/diagnose {\"record\": 1}",
                        "GET /api/fault?mode=record1 (record1|record2|early-exit)",
                        "GET /api/fault/record2",
                        "POST /api/fault {\"mode\": \"early-exit\"}",
                        "GET /api/run",
                    ])

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path in ("/fault", "/api/fault", "/api/v1/fault", "/crash",
                    "/api/crash", "/sigill", "/api/sigill"):
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b""
            content_type = (self.headers.get("Content-Type") or "").lower()
            payload: Dict[str, Any] = {}
            if "application/json" in content_type or \
                    raw_body.strip().startswith(b"{"):
                try:
                    parsed_body = json.loads(raw_body.decode("utf-8") or "{}")
                    if isinstance(parsed_body, dict):
                        payload = parsed_body
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._error(400, f"invalid JSON body: {exc}")
                    return
            else:
                form = urllib.parse.parse_qs(raw_body.decode("utf-8", "replace"))
                payload = {k: v[0] for k, v in form.items()}
            raw_mode = (payload.get("mode") or payload.get("scenario") or
                        payload.get("fault") or payload.get("case"))
            mode = _fault_mode_from_value(raw_mode)
            if mode is None:
                self._error(
                    400,
                    "missing or invalid 'mode'; expected record1, record2 or "
                    "early-exit",
                    received=raw_mode,
                    valid_modes=list(API_FAULT_MODES),
                )
                return
            self._run_fault(mode)
            return

        if path not in ("/diagnose", "/api/diagnose", "/api/v1/diagnose",
                        "/v1/diagnose", "/diagnosis", "/api/diagnosis",
                        "/report", "/api/report"):
            self._error(404, f"unknown POST path: {path}")
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length) if length > 0 else b""
        content_type = (self.headers.get("Content-Type") or "").lower()

        payload: Dict[str, Any] = {}
        if "application/json" in content_type or raw_body.strip().startswith(b"{"):
            try:
                parsed_body = json.loads(raw_body.decode("utf-8") or "{}")
                if isinstance(parsed_body, dict):
                    payload = parsed_body
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                self._error(400, f"invalid JSON body: {exc}")
                return
        else:
            form = urllib.parse.parse_qs(raw_body.decode("utf-8", "replace"))
            payload = {k: v[0] for k, v in form.items()}

        raw_record = (payload.get("record", payload.get("record_no",
                      payload.get("record_number", payload.get("record_id",
                      payload.get("recordId", payload.get("n",
                      payload.get("id"))))))))
        record_no = _record_from_value(raw_record)
        if record_no is None:
            self._error(
                400,
                "missing or invalid 'record' (integer 1..4096)",
                received=raw_record,
                valid_range=[1, TOTAL_RECORDS],
            )
            return
        self._run_and_diagnose(record_no)

    def do_HEAD(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.rstrip("/") in ("/health", "/api/health"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


def _serve_on_port(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((HOST, port), DiagnosticHandler)
    thread = threading.Thread(
        target=server.serve_forever, name=f"http-{port}", daemon=True
    )
    thread.start()
    return server


def main() -> int:
    ports = _listen_ports()
    servers = [_serve_on_port(p) for p in ports]
    print(
        f"[cal-diagnostic-api] {SERVICE_NAME} v{SERVICE_VERSION} "
        f"listening on {HOST}:{ports} | sample={SAMPLE_BIN} "
        f"libs={LIB_ROOT} | records={TOTAL_RECORDS}",
        flush=True,
    )
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
