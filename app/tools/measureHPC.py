# Built-in imports
import os
import re
import subprocess
import logging
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any
# Langchain imports
from langchain.tools import tool # type: ignore
from pydantic import BaseModel, Field # type: ignore

# Local imports
from tools.file_ops import _expandpath, create_dir, do_in, do_in_workdir, read_file, write_file, setup_cargo_project #create_rust_project, run_perf_command
from tools.executor import exec_timeout_message
from app_config import get_logger, config

log = get_logger(__name__)

# Markers that perf prints to stderr when one of the requested -e events is not
# valid on this machine's PMU. Matched case-insensitively.
_PERF_BAD_EVENT_MARKERS = (
    "bad event name",
    "event syntax error",
    "unable to find event",
    "invalid event",
    "unknown event",
)

# Upper bound on how many event names we feed back to the agent, so a long
# `perf list` can never flood the LLM context.
_PERF_EVENT_LIST_CAP = 80

# A real perf event name (hw / hw-cache categories) is a single token of these
# chars only. Used to reject any non-event noise that may share the output stream
# (e.g. a login/MOTD banner, observed on the RISC-V board). Lines with spaces,
# slashes, URLs, etc. can never be mistaken for events.
_PERF_EVENT_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


def _is_bad_event_error(stderr: str) -> bool:
    """True if perf's stderr indicates one of the requested events was invalid."""
    low = (stderr or "").lower()
    return any(marker in low for marker in _PERF_BAD_EVENT_MARKERS)


def _augment_bad_event_stderr(stderr: str, perf_events: list[str], supported: list[str]) -> str:
    """Append the machine's supported perf events + a corrective instruction to a
    bad-event error, so the agent can retry with valid names instead of looping on
    the same invalid call. `supported` is fetched by the caller (host- or board-
    specific), keeping this message-builder pure and unit-testable without the LLM.
    This function is byte-identical in the x86 and RISC-V trees."""
    if supported:
        return (
            f"{stderr}\n"
            "************************************************************\n"
            "ERROR: One or more of the perf events you requested are NOT "
            "supported on this machine, so the measurement did not run.\n"
            f"You requested: {perf_events}\n\n"
            "SUPPORTED perf events on THIS machine (choose ONLY from this "
            "list):\n"
            f"{', '.join(supported)}\n\n"
            "Re-call measure_HPC with perf_events drawn exclusively from the "
            "SUPPORTED list above. Do not request any event name that is not "
            "in that list.\n"
            "************************************************************"
        )
    return (
        f"{stderr}\n"
        "************************************************************\n"
        "ERROR: One or more of the perf events you requested are NOT "
        "supported on this machine, and the supported-event list could "
        "not be retrieved. Try standard events such as: cache-references, "
        "cache-misses, cycles, instructions.\n"
        "************************************************************"
    )


def _parse_perf_list_events(text: str) -> list[str]:
    """Parse event names from `perf list` output (any category filter).

    perf's output format varies by version: an event name may sit on its own line
    with its ``[description]`` on the following indented lines (newer perf), or on
    the same line as the ``[descriptor]`` (older perf); descriptions can also span
    several lines and contain nested ``[...]`` brackets. We therefore track bracket
    depth to skip description blocks entirely, treat any other non-empty line that
    does not end in ``:`` (category headers) as an event-name line, and split
    ``A OR B`` aliases. Caps at `_PERF_EVENT_LIST_CAP`. This parser is byte-identical
    in the x86 and RISC-V trees, so it handles both the host and the board perf."""
    events: list[str] = []
    seen: set[str] = set()
    depth = 0  # bracket depth: >0 means we are inside a [...] description block
    for line in text.splitlines():
        if depth > 0:
            depth += line.count("[") - line.count("]")
            if depth < 0:
                depth = 0
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.endswith(":"):
            continue  # category header, e.g. "legacy hardware:"
        has_bracket = "[" in line
        name_part = stripped.split("[", 1)[0].strip() if has_bracket else stripped
        for alt in name_part.split(" OR "):
            name = alt.strip()
            if name and name not in seen and _PERF_EVENT_NAME_RE.match(name):
                seen.add(name)
                events.append(name)
        if has_bracket:
            depth += line.count("[") - line.count("]")
            if depth < 0:
                depth = 0
        if len(events) >= _PERF_EVENT_LIST_CAP:
            break
    return events


def _supported_perf_events() -> list[str]:
    """Hardware + hardware-cache events this (LOCAL) machine's PMU supports.

    Uses `perf list hw cache`, restricting output to the side-channel-relevant
    categories (tens of events, not the hundreds bare `perf list` dumps). Returns
    an empty list if perf is missing or the listing fails (caller then leaves the
    original error untouched). On RISC-V this local path is only used when the
    board is not remote-enabled; the remote path uses `_supported_perf_events_remote`."""
    try:
        ret = subprocess.run(
            ["perf", "list", "hw", "cache"],
            capture_output=True,
            timeout=15,
        )
        text = ret.stdout.decode("utf-8", errors="replace")
    except Exception as e:  # perf missing, timeout, etc.
        log.error(f"[measure_HPC] could not run 'perf list hw cache': {e}")
        return []
    return _parse_perf_list_events(text)


class PerformanceCounterInput(BaseModel):
    perf_events: list[str] = Field(description="perf performance events to measure")
    state: dict[str, Any] = Field(..., description="The state of the Agent")
    pass # end of CompileGCCInput

@tool("measure_HPC", args_schema=PerformanceCounterInput, return_direct=True)
def measure_HPC(perf_events: list[str], state: dict[str, any] | None = None) -> dict[str, str, str]:
    ''' Executes the binary at the specified path with the given arguments and measures the specified performance events with the perf tool.
    Useful to run compiled binaries and inspect their output and micro-architectural behavior.
    The list of performance events must only contain events that are supported by the perf tool.
    The function returns a tuple of the execution output, the execution error, and the performance event measurements.
    '''
    # Define the command to run
    #perf_events = ["cache-misses", "branch-misses"]
    attack_vector=state.get("attack_vector")
    file_path = f"PoC/{attack_vector}"
    cmd = ["perf", "stat", "-e",",".join(perf_events), f"./{file_path}"]
    try:
        # Execute the command
        with do_in_workdir():
            log.info(f"[+] Running command: {' '.join(cmd)}")
            ret = subprocess.run(cmd, capture_output=True, timeout=config.EXEC_TIMEOUT_SECONDS)

        stdout = ret.stdout.decode('utf-8', errors='replace')
        stderr = ret.stderr.decode('utf-8', errors='replace')

        # --- Bad perf-event recovery ---------------------------------------
        # If any requested -e event is invalid on this machine, perf aborts the
        # whole run and emits a syntax error. Instead of handing the agent a dead
        # end (which a weak model will re-issue verbatim in a loop), fetch the
        # events this PMU actually supports and tell the agent to pick from them.
        if _is_bad_event_error(stderr):
            log.warning(f"[measure_HPC] invalid perf event(s) requested: {perf_events}")
            stderr = _augment_bad_event_stderr(stderr, perf_events, _supported_perf_events())
        # -------------------------------------------------------------------

        output = f"""

        *** Execution Output Start ***
        {stdout}
        ***Execution Output End ***
        **************************
        *** HPC Output Start ***
        {stderr}
        *** HPC Output End ***
        """
        print(output)

    except subprocess.TimeoutExpired:
        timeout_msg = exec_timeout_message(os.path.basename(file_path))
        log.error(timeout_msg)
        return '', timeout_msg

    except FileNotFoundError:
        log.error("perf is not installed or not found in PATH")
        return '', ''
    except Exception as e:
        log.error(f"An unexpected error occurred: {e}")
        return '', ''
    return stdout, stderr