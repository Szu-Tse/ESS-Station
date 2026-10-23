"""
Stage a sequence + limits on a RAS hwtest sequencer through ras-https-bridge, run it, collect results.

Stdlib only (no pip install needed). Each step is its own function so you can set breakpoints.

Examples:
    python run_ras_sequence.py --sequence sequence.json --limits limits.json --stage-only -v
    python run_ras_sequence.py --sequence sequence.json --limits limits.json --dut-id PZM-BENCH-001
    python run_ras_sequence.py --restore-sequence backup_seq_<stamp>.json --restore-limits backup_lim_<stamp>.json

Bridge conventions (confirmed on the tester):
    - URL:  {bridge}/{component route}/{method}
    - Body: JSON object whose keys are the method's argument names, passed through as params.
            SetSequence -> {"data": {...}}
            SetLimits   -> {"data": {...}, "allow_missing_limits": bool}
            StartSequence -> {"metadata": {...}, ...}
    - GetSequence / GetLimits return exactly the setter body shape, so backups restore as-is.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("ras")

__version__ = "0.4.0"  # bump together with ras_runner_ui.py REQUIRES_RR


class RasError(RuntimeError):
    pass


class RasBridge:
    def __init__(self, bridge: str, component: str, timeout_s: float = 120.0):
        self.base = f"{bridge.rstrip('/')}/{component.strip('/')}"
        self.timeout_s = timeout_s

    # -- transport -----------------------------------------------------------
    def raw(self, method: str, body: str | bytes | None = None) -> str:
        """Call a method and return the raw response text. GET when there is no body, POST otherwise."""
        url = f"{self.base}/{method}"
        data = body.encode("utf-8") if isinstance(body, str) else body
        req = urllib.request.Request(
            url,
            data=data,
            method="POST" if data is not None else "GET",
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        log.debug(">> %s %s body=%s", req.get_method(), url, _preview(data))
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                text = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")
            log.debug("<< HTTP %s in %.0f ms: %s", e.code, (time.perf_counter() - t0) * 1e3, _preview(text))
            raise RasError(f"{method}: HTTP {e.code}: {text}") from e
        log.debug("<< HTTP %s in %.0f ms: %s", status, (time.perf_counter() - t0) * 1e3, _preview(text))
        return text

    def call(self, method: str, params: Any = None, *, raw_body: str | None = None) -> Any:
        """Call a method and return parsed JSON. Raises RasError on a {code, error} reply."""
        body = raw_body if raw_body is not None else (None if params is None else json.dumps(params))
        text = self.raw(method, body)
        result = json.loads(text) if text.strip() else None
        if isinstance(result, dict) and "error" in result and "code" in result:
            raise RasError(f"{method} failed: [{result['code']}] {result['error']}")
        return result


def _preview(data: Any, n: int = 400) -> str:
    if data is None:
        return "None"
    s = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
    return s if len(s) <= n else f"{s[:n]}... ({len(s)} chars)"


def read_text(path: str | Path) -> str:
    # utf-8-sig strips a BOM if the file was saved by PowerShell / Notepad
    text = Path(path).read_text(encoding="utf-8-sig")
    json.loads(text)  # fail early on invalid JSON, with line/col in the error
    return text


# -- steps -------------------------------------------------------------------
def precheck(ras: RasBridge) -> None:
    if not ras.call("isConnected"):
        raise RasError("Sequencer not connected")
    if ras.call("isSequenceRunning"):
        raise RasError("A sequence is already running - abort it first (AbortSequence)")
    log.info("Sequencer connected and idle")


def backup(ras: RasBridge, stamp: str) -> tuple[Path, Path]:
    seq_bak = Path(f"backup_seq_{stamp}.json")
    lim_bak = Path(f"backup_lim_{stamp}.json")
    seq_bak.write_text(ras.raw("GetSequence"), encoding="utf-8")
    lim_bak.write_text(ras.raw("GetLimits"), encoding="utf-8")
    log.info("Backed up current staging -> %s, %s", seq_bak, lim_bak)
    return seq_bak, lim_bak


def build_sequence_body(sequence_file: str) -> str:
    # Built as text so the sequence JSON goes through byte-for-byte
    return '{"data":' + read_text(sequence_file) + "}"


def build_limits_body(limits_file: str, allow_missing: bool) -> str:
    return '{"data":' + read_text(limits_file) + ',"allow_missing_limits":' + json.dumps(allow_missing) + "}"


def stage_sequence(ras: RasBridge, sequence_file: str) -> None:
    ras.call("SetSequence", raw_body=build_sequence_body(sequence_file))
    log.info("SetSequence <- %s", sequence_file)


def stage_limits(ras: RasBridge, limits_file: str, allow_missing: bool) -> None:
    ras.call("SetLimits", raw_body=build_limits_body(limits_file, allow_missing))
    log.info("SetLimits   <- %s (allow_missing_limits=%s)", limits_file, allow_missing)


def verify(ras: RasBridge) -> None:
    staged = ras.call("GetSequence")
    if not isinstance(staged, dict) or staged.get("data") is None:
        raise RasError(f"GetSequence returned no staged data: {_preview(json.dumps(staged))}")
    err = ras.call("GetSequenceError")
    if err:
        log.warning("GetSequenceError (may be from a previous run): %s", err)
    log.info("Sequence and limits staged")


def set_voltage(ras: RasBridge, voltage: float | None) -> None:
    ras.call("SetDutInputVoltage", {"voltage": voltage})
    log.info("DUT input voltage staged: %s V", voltage)


BUS_TIMEOUT_CODES = ("-510002", "HTTP 504")


def start_raw(ras: RasBridge, body: str, confirm_s: float = 20.0) -> str | None:
    """Send StartSequence. If the bridge times out waiting for the reply (StartSequence can block
    longer than the bridge's 30 s), check whether the run actually started and recover its guid.
    Returns the guid, or None if the run is running but its guid could not be found."""
    try:
        guid = ras.call("StartSequence", raw_body=body)
        log.info("Started, guid = %s", guid)
        return guid
    except RasError as e:
        if not any(c in str(e) for c in BUS_TIMEOUT_CODES):
            raise
        log.warning("StartSequence reply timed out at the bridge - checking whether the run started")
    deadline = time.monotonic() + confirm_s
    while time.monotonic() < deadline:
        if ras.call("isSequenceRunning"):
            update = ras.call("GetSequenceUpdate") or {}
            guid = update.get("guid") if isinstance(update, dict) else None
            log.info("Sequence IS running (guid = %s)", guid or "unknown - using active run")
            return guid
        time.sleep(1.0)
    # Not running: it may already have finished, or never started
    err = ras.call("GetSequenceError")
    raise RasError(f"StartSequence timed out and no run is active. GetSequenceError: {err}. "
                   f"Check GetSequenceHistorySummary - a short sequence may have already finished.")


def start(ras: RasBridge, metadata: dict, **kwargs: Any) -> str | None:
    params = {"metadata": metadata, **{k: v for k, v in kwargs.items() if v is not None}}
    return start_raw(ras, json.dumps(params))


def guid_params(guid: str | None) -> dict | None:
    """None -> call without guid, which targets the active / most recent sequence."""
    return {"guid": guid} if guid else None


def poll(ras: RasBridge, guid: str | None, poll_s: float, timeout_min: float) -> None:
    deadline = time.monotonic() + timeout_min * 60
    seen_prompts: set[str] = set()
    while ras.call("isSequenceRunning", guid_params(guid)):
        for p in ras.call("GetActivePrompts") or []:
            pid = str(p.get("id", p.get("prompt_id", p)))
            if pid not in seen_prompts:
                seen_prompts.add(pid)
                log.warning("PROMPT waiting: %s", json.dumps(p))
                log.warning('Answer with AnswerPrompt {"prompt_id": <id>, "data": {...}}')
        if time.monotonic() > deadline:
            log.warning("Timeout - sending AbortSequence")
            ras.call("AbortSequence", guid_params(guid))
            break
        time.sleep(poll_s)


def collect(ras: RasBridge, guid: str | None, ecu: str, dut_id: str, stamp: str) -> Path:
    outcome = ras.call("GetSequenceOutcome", guid_params(guid))
    err = ras.call("GetSequenceError", guid_params(guid))
    result = ras.call("GetSequenceResult", guid_params(guid))
    out = Path(f"result_{ecu}_{dut_id}_{stamp}.json")
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    log.info("Outcome: %s", outcome)
    if err:
        log.warning("Error: %s", err)
    log.info("Result saved: %s", out)
    return out


def restore(ras: RasBridge, seq_file: str | None, lim_file: str | None) -> None:
    # Backups are already in setter shape - send unchanged. Sequence first, then limits.
    if seq_file:
        ras.call("SetSequence", raw_body=read_text(seq_file))
        log.info("Sequence restored from %s", seq_file)
    if lim_file:
        ras.call("SetLimits", raw_body=read_text(lim_file))
        log.info("Limits restored from %s", lim_file)


# -- main --------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sequence", help="sequence.json to stage")
    p.add_argument("--limits", help="limits.json to stage")
    p.add_argument("--bridge", default="http://localhost:8080/v1")
    p.add_argument("--component", default="vw_zonals/socket0/pzm_sequencer")
    p.add_argument("--ecu", default="pzm")
    p.add_argument("--dut-id", default="BENCH-TEST")
    p.add_argument("--voltage", type=float, default=13.5)
    p.add_argument("--allow-missing-limits", action="store_true")
    p.add_argument("--stage-only", action="store_true", help="stage + verify, don't start")
    p.add_argument("--results-path", help="override results JSON path (StartSequence results_path)")
    p.add_argument("--iterations", type=int, default=1)
    p.add_argument("--restore-sequence", help="GetSequence backup to POST back unchanged")
    p.add_argument("--restore-limits", help="GetLimits backup to POST back unchanged")
    p.add_argument("--poll", type=float, default=2.0, help="poll period, s")
    p.add_argument("--timeout-min", type=float, default=60.0)
    p.add_argument("-v", "--verbose", action="store_true", help="log every request/response")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    ras = RasBridge(args.bridge, args.component)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    try:
        if args.restore_sequence or args.restore_limits:
            restore(ras, args.restore_sequence, args.restore_limits)
            return 0
        if not (args.sequence and args.limits):
            log.error("Provide --sequence and --limits (or --restore-sequence/--restore-limits)")
            return 2

        precheck(ras)
        seq_bak, lim_bak = backup(ras, stamp)
        stage_sequence(ras, args.sequence)
        stage_limits(ras, args.limits, args.allow_missing_limits)
        verify(ras)
        set_voltage(ras, args.voltage)
        if args.stage_only:
            log.info("--stage-only set - not starting")
            return 0

        guid = start(
            ras,
            {"ecu": args.ecu, "dut_id": args.dut_id},
            iterations=args.iterations,
            results_path=args.results_path,
        )
        poll(ras, guid, args.poll, args.timeout_min)
        collect(ras, guid, args.ecu, args.dut_id, stamp)
        log.info("Restore previous staging with: python %s --restore-sequence %s --restore-limits %s",
                 Path(__file__).name, seq_bak, lim_bak)
        return 0
    except RasError as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        log.warning("Interrupted - if a run is active, send AbortSequence")
        return 130


if __name__ == "__main__":
    sys.exit(main())