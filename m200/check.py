"""Compare observable scan behavior across the local compiler toolchain."""

import hashlib
import json
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
import re
from shutil import copyfile
import signal
from tempfile import TemporaryDirectory
from typing import Optional

from .frontend import compile_source
from .il import Machine
from .jsonio import loads
from .modbus_replay import DISCARD_REASONS, ReplaySession, read_script
from .model import CompileError, OUTPUT_BANK_SIZE, ScanFailure, fail, output_address
from .native import NUMERIC_STATUS_READS, NativeScanFailure, observe_native_trace
from .numeric import Number
from .project import load_project, read_template, write_project
from .replay_inputs import snapshot_source
from .reverse import to_cpp
from .scalar_numeric import Indeterminate
from .timer_lifecycle import first_retained_power_return_scan


@dataclass(frozen=True)
class _ExpectedScan:
    outputs: list
    words: dict
    label: str
    status: dict
    modbus_events: Optional[list]
    modbus_starts: Optional[list]
    modbus_discards: Optional[list]
    fault: Optional[str]
    indeterminate_outputs: Optional[int]
    indeterminate_words: dict

    @property
    def inspects_quality(self):
        return self.fault is not None or self.indeterminate_outputs is not None or bool(self.indeterminate_words)


_NATIVE_TRAP_SIGNALS = {
    -getattr(signal, name) for name in ("SIGILL", "SIGTRAP") if hasattr(signal, name)
}


def _read_expected_modbus_events(events, reply_counts, scan):
    where = f"expected trace scan {scan}"
    if reply_counts is None:
        fail(f"{where} modbus_events requires --modbus-script")
    if not isinstance(events, list):
        fail(f"{where} modbus_events must be an array")
    expected = []
    for index, event in enumerate(events, 1):
        if not isinstance(event, dict) or set(event) - {"reply"} != {"transaction", "action"}:
            fail(f"{where} Modbus event {index} requires transaction and action")
        transaction, action = event["transaction"], event["action"]
        if type(transaction) is not int or not 1 <= transaction <= len(reply_counts):
            fail(f"{where} Modbus event {index} transaction must identify a scripted exchange")
        if action not in ("cancel", "reply delivered", "broadcast completed", "transport error delivered"):
            fail(f"{where} Modbus event {index} action must be cancel, reply delivered, broadcast completed "
                 "or transport error delivered")
        origin = None
        if "reply" in event:
            ordinal = event["reply"]
            if (action == "cancel" or type(ordinal) is not int
                    or not 1 <= ordinal <= reply_counts[transaction - 1]):
                fail(f"{where} Modbus event {index} reply must identify a scripted reply for a delivery")
            origin = transaction, ordinal
        expected.append((transaction, action, origin))
    return expected


def _read_expected_modbus_starts(starts, has_script, scan):
    where = f"expected trace scan {scan}"
    if not has_script:
        fail(f"{where} modbus_starts requires --modbus-script")
    if not isinstance(starts, list):
        fail(f"{where} modbus_starts must be an array")
    expected = []
    for index, start in enumerate(starts, 1):
        if not isinstance(start, dict) or set(start) != {"link", "id"}:
            fail(f"{where} Modbus start {index} requires link and id")
        link, identifier = start["link"], start["id"]
        if link not in ("SL1", "ETH1"):
            fail(f"{where} Modbus start {index} link must be SL1 or ETH1")
        low, high = (0, 247) if link == "SL1" else (1, 16)
        if type(identifier) is not int or not low <= identifier <= high:
            fail(f"{where} Modbus start {index} id must be in {low}..{high} for {link}")
        expected.append((link, identifier))
    return expected


def _read_expected_modbus_discards(discards, reply_counts, scan):
    where = f"expected trace scan {scan}"
    if reply_counts is None:
        fail(f"{where} modbus_discards requires --modbus-script")
    if not isinstance(discards, list):
        fail(f"{where} modbus_discards must be an array")
    expected = []
    origins = set()
    for index, discard in enumerate(discards, 1):
        item = f"{where} Modbus discard {index}"
        if not isinstance(discard, dict) or set(discard) != {"transaction", "reply", "reason"}:
            fail(f"{item} requires transaction, reply and reason")
        transaction, reply, reason = discard["transaction"], discard["reply"], discard["reason"]
        if type(transaction) is not int or not 1 <= transaction <= len(reply_counts):
            fail(f"{item} transaction must identify a scripted exchange")
        if type(reply) is not int or not 1 <= reply <= reply_counts[transaction - 1]:
            fail(f"{item} reply must identify a scripted outcome for that exchange")
        if reason not in DISCARD_REASONS.values():
            fail(f"{item} reason must be retired, duplicate or canceled-ready")
        origin = transaction, reply
        if origin in origins:
            fail(f"{item} repeats a scripted outcome")
        origins.add(origin)
        expected.append((transaction, reply, reason))
    return expected


def _read_expected(path, frame_count, output_count, *, modbus_reply_counts=None):
    rows = loads(Path(path).read_text())
    if not isinstance(rows, list) or len(rows) != frame_count:
        fail("expected trace requires one row per trace frame")
    expectations = []
    fields = {"mask", "words", "label", "status", "modbus_events", "modbus_starts", "modbus_discards",
              "fault", "indeterminate_outputs", "indeterminate_words"}
    for scan, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) - fields:
            fail(f"expected trace scan {scan} requires mask and accepts only documented fields")
        mask = row.get("mask")
        if type(mask) is not int or not 0 <= mask < (1 << output_count):
            fail(f"expected trace scan {scan} output mask must fit {output_count} bits")
        label = row.get("label", "")
        if not isinstance(label, str) or (label and not label.isprintable()):
            fail(f"expected trace scan {scan} label must be printable text")
        words = row.get("words", {})
        if not isinstance(words, dict):
            fail(f"expected trace scan {scan} words must map addresses to signed values")
        normalized = {}
        for address, value in words.items():
            if not re.fullmatch(r"0|[1-9][0-9]{0,3}", address) or int(address) >= 8000:
                fail(f"expected trace scan {scan} word address must be canonical and in 0..7999")
            if type(value) is not int or not -32768 <= value <= 32767:
                fail(f"expected trace scan {scan} %MW{address} value must be a signed 16-bit integer")
            normalized[int(address)] = value
        fault = row.get("fault")
        if "fault" in row and (not isinstance(fault, str) or not fault or not fault.isprintable()):
            fail(f"expected trace scan {scan} fault must be an exact printable diagnostic")
        indeterminate_outputs = row.get("indeterminate_outputs")
        if "indeterminate_outputs" in row and (type(indeterminate_outputs) is not int
                or not 0 <= indeterminate_outputs < (1 << output_count)):
            fail(f"expected trace scan {scan} indeterminate output mask must fit {output_count} bits")
        indeterminate_words = row.get("indeterminate_words", {})
        if not isinstance(indeterminate_words, dict):
            fail(f"expected trace scan {scan} indeterminate_words must map word addresses to masks")
        word_masks = {}
        for address, value in indeterminate_words.items():
            if not re.fullmatch(r"0|[1-9][0-9]{0,3}", address) or int(address) >= 8000:
                fail(f"expected trace scan {scan} indeterminate word address must be canonical and in 0..7999")
            if type(value) is not int or not 1 <= value <= 65535 or int(address) in normalized:
                fail(f"expected trace scan {scan} %MW{address} needs a nonzero 16-bit mask and no signed assertion")
            word_masks[int(address)] = value
        status = row.get("status", {})
        if not isinstance(status, dict):
            fail(f"expected trace scan {scan} status must be an object")
        for address, value in status.items():
            if address not in NUMERIC_STATUS_READS:
                fail(f"expected trace scan {scan} unsupported status address {address!r}")
            if address == "%SW17":
                if type(value) is not int or not 0 <= value <= 65535:
                    fail(f"expected trace scan {scan} %SW17 must be an unsigned 16-bit mask")
            elif type(value) is not bool:
                fail(f"expected trace scan {scan} {address} must be Boolean")
        outputs = [bool(mask & (1 << index)) for index in range(output_count)]
        modbus_events = (
            _read_expected_modbus_events(row["modbus_events"], modbus_reply_counts, scan)
            if "modbus_events" in row else None
        )
        modbus_starts = (
            _read_expected_modbus_starts(row["modbus_starts"], modbus_reply_counts is not None, scan)
            if "modbus_starts" in row else None
        )
        modbus_discards = (
            _read_expected_modbus_discards(row["modbus_discards"], modbus_reply_counts, scan)
            if "modbus_discards" in row else None
        )
        expectations.append(_ExpectedScan(outputs, normalized, label, status, modbus_events, modbus_starts,
                                          modbus_discards, fault, indeterminate_outputs, word_masks))
    return expectations


def _select_values(observation, positions):
    return observation[0], [observation[1][pos] for pos in positions]


def _arithmetic_status(machine):
    return {
        "%S17": machine.arithmetic.carry,
        "%S18": machine.arithmetic.overflow,
        "%S20": machine.index_error,
        "%SW17": machine.arithmetic.float_status,
    }


def _observe_machine(machine, frame, words, route, scan, replay=None, *, statuses=()):
    try:
        if replay is not None:
            replay.before_scan(machine.now)
        outputs = machine.step(
            frame.get("inputs", {}), frame.get("dt_ms", 10), frame.get("timer_event")
        )
        memory = [machine.read_number(word) for word in words]
    except CompileError as error:
        raise ScanFailure(scan, f"scan {scan} in {route}: {str(error).removeprefix('M200-E: ')}") from error
    output_values = [
        None if output_address(index) in machine.indeterminate_bits else value
        for index, value in enumerate(outputs)
    ]
    observed = [None if isinstance(value, Indeterminate) else value for value in memory]
    if statuses:
        current_status = _arithmetic_status(machine)
        observed.extend(current_status[address] for address in statuses)
    return output_values, observed


def _machine_snapshot(machine, words, error, *, statuses=()):
    origins = {}
    outputs = {}
    for index, raw in enumerate(machine.outputs):
        address = output_address(index)
        value = machine.indeterminate_bits.get(address)
        outputs[address] = {
            "raw": raw,
            "quality": "indeterminate" if value is not None else "known",
        }
        if value is not None:
            origins[address] = value.reason
    memory = {}
    for word in words:
        address = f"%MW{word}"
        raw = machine.words[word] & 65535
        unknown, reason = machine.indeterminate.words.get(word, (0, None))
        signed = raw - 65536 if raw >= 32768 else raw
        memory[address] = {
            "raw": raw,
            "signed": None if unknown else signed,
            "unknown_mask": unknown,
        }
        if unknown:
            origins[address] = reason
    observation = {"status": "failed" if error else "completed", "outputs": outputs, "words": memory}
    if origins:
        observation["indeterminate_origins"] = origins
    if error:
        observation["diagnostic"] = str(error.__cause__ or error).removeprefix("M200-E: ")
        observation["arithmetic_status"] = _arithmetic_status(machine)
    elif statuses:
        current_status = _arithmetic_status(machine)
        observation["arithmetic_status"] = {address: current_status[address] for address in statuses}
    return observation


def _native_snapshot(scan, observation, words, error, *, statuses=(), indeterminate_words=None):
    if observation is None:
        return {
            "status": "aborted" if scan == error.scan else "unavailable",
            "failed_at": error.scan,
            "diagnostic": str(error),
            "outputs": None,
            "words": None,
        }
    outputs, memory = observation
    indeterminate_words = indeterminate_words or {}
    word_images = {}
    for word, value in zip(words, memory):
        if value is None:
            raw, mask = indeterminate_words.get(word, (None, None))
        else:
            raw, mask = value & 65535, 0
        word_images[f"%MW{word}"] = {"raw": raw, "signed": value, "unknown_mask": mask}
    snapshot = {
        "status": "completed",
        "outputs": {output_address(index): {"raw": raw, "quality": "unreported"}
                    for index, raw in enumerate(outputs)},
        "words": word_images,
    }
    if statuses:
        snapshot["arithmetic_status"] = dict(zip(statuses, memory[len(words):]))
    return snapshot


def _local_fault_signature(observation):
    if observation["status"] == "completed":
        return None
    # A later read can expose the origin even when the raw bits and their
    # quality agree, so an identical current diagnostic is insufficient.
    return (observation["diagnostic"], observation["outputs"], observation["words"],
            observation.get("indeterminate_origins", {}), observation["arithmetic_status"])


def _completed_vm_image_failure(scan, snapshots, label):
    reference = next(iter(snapshots))
    expected = snapshots[reference]
    where = f"{scan} ({label})" if label else scan
    for route, actual in snapshots.items():
        if route == reference:
            continue
        for image in ("outputs", "words", "indeterminate_origins", "arithmetic_status"):
            expected_image, actual_image = expected.get(image, {}), actual.get(image, {})
            for address in dict.fromkeys((*expected_image, *actual_image)):
                want, got = expected_image.get(address), actual_image.get(address)
                if want != got:
                    return ScanFailure(
                        scan, f"local image mismatch at scan {where} {address}: "
                        f"{reference}={want!r}, {route}={got!r}",
                    )
    return None


def _assert_expected_vm_images(scan, literal, snapshots):
    where = f"{scan} ({literal.label})" if literal.label else scan
    for route, snapshot in snapshots.items():
        diagnostic = snapshot.get("diagnostic")
        if diagnostic != literal.fault:
            raise ScanFailure(
                scan, f"fault contract mismatch at scan {where}: "
                f"expected trace={literal.fault!r}, {route}={diagnostic!r}",
            )
        outputs = list(snapshot["outputs"].values())
        output_addresses = list(snapshot["outputs"])
        unknown_outputs = literal.indeterminate_outputs or 0
        expected_quality = [bool(unknown_outputs & (1 << bit)) for bit in range(len(outputs))]
        _compare(scan, output_addresses, "expected trace", (literal.outputs, []), route,
                 ([image["raw"] for image in outputs], []), label=literal.label)
        _compare(scan, [address + " quality" for address in output_addresses], "expected trace",
                 (expected_quality, []), route, ([image["quality"] == "indeterminate" for image in outputs], []),
                 label=literal.label)
        expected_words, observed_words = [], []
        for index, signed in literal.words.items():
            expected_words.append((f"%MW{index}", signed))
            observed_words.append(snapshot["words"][f"%MW{index}"]["signed"])
        for index, mask in literal.indeterminate_words.items():
            expected_words.append((f"%MW{index} unknown mask", mask))
            observed_words.append(snapshot["words"][f"%MW{index}"]["unknown_mask"])
        for address, value in literal.status.items():
            expected_words.append((address, value))
            observed_words.append(snapshot["arithmetic_status"][address])
        _compare(scan, [address for address, _ in expected_words], "expected trace",
                 ([], [value for _, value in expected_words]), route, ([], observed_words), label=literal.label)
    mismatch = _completed_vm_image_failure(scan, snapshots, literal.label)
    if mismatch is not None:
        raise mismatch


def _assert_native_fault(scan, literal, routes, failures, matched):
    where = f"{scan} ({literal.label})" if literal.label else scan
    for route in routes:
        if route in matched:
            continue
        failure = failures.get(route)
        if failure is None or failure.scan != scan or failure.returncode not in _NATIVE_TRAP_SIGNALS:
            result = str(failure) if failure is not None and failure.scan == scan else "completed"
            raise ScanFailure(scan, f"expected a native trap at scan {where} in {route}, observed {result}")
    matched.update(routes)


def _assert_native_word_quality(scan, literal, reference, local, route, native_words):
    # A watched word can be partially known even when the literal asserts
    # quality only for other observations on this scan.
    for address, local_word in local["words"].items():
        expected_mask = local_word["unknown_mask"]
        if not expected_mask:
            continue
        word = int(address[3:])
        mask_source = "expected trace" if word in literal.indeterminate_words else reference
        raw, mask = native_words.get(word, (0, 0))
        _compare(scan, [address + " unknown mask"], mask_source, ([], [expected_mask]),
                 route, ([], [mask]), label=literal.label)
        known_bits = local_word["raw"] & ~expected_mask
        _compare(scan, [address + " known bits"], reference, ([], [known_bits]),
                 route, ([], [raw & ~mask]), label=literal.label)


def _compare(scan, addresses, expected_route, expected, route, actual, *, label, skip_shared_indeterminate=False):
    expected_values = expected[0] + expected[1]
    actual_values = actual[0] + actual[1]
    if expected_values == actual_values and (skip_shared_indeterminate or None not in expected_values):
        return

    where = f"{scan} ({label})" if label else scan
    for address, want, got in zip(addresses, expected_values, actual_values):
        if want is None and got is None and not skip_shared_indeterminate:
            raise ScanFailure(
                scan, f"indeterminate observation at scan {where} {address} in {expected_route} and {route}"
            )
        if want != got:
            expected_text = "indeterminate" if want is None else repr(want)
            actual_text = "indeterminate" if got is None else repr(got)
            raise ScanFailure(
                scan, f"differential execution mismatch at scan {where} {address}: "
                f"{expected_route}={expected_text}, {route}={actual_text}"
            )


def _modbus_request_failure(scan, histories, compared, expected_route, label, *, require_matching_count=False):
    expected = histories[expected_route]
    where = f"{scan} ({label})" if label else scan
    for route, starts in histories.items():
        if route == expected_route:
            continue
        end = min(len(expected), len(starts))
        # Pair requests by transaction order, including routes that start
        # the corresponding exchange on different scans.
        for index in range(compared[route], end):
            want_scan, want_link, want_id = expected[index]
            got_scan, got_link, got_id = starts[index]
            if (want_link, want_id) != (got_link, got_id):
                return ScanFailure(
                    scan, f"Modbus destination mismatch at scan {where} for transaction {index + 1}: "
                    f"{expected_route}={want_link}/Id={want_id}, {route}={got_link}/Id={got_id}"
                )
            if want_scan != got_scan:
                return ScanFailure(
                    scan, f"Modbus request timing mismatch at scan {where} for transaction {index + 1}: "
                    f"{expected_route} started at scan {want_scan}, {route} started at scan {got_scan}"
                )
        if require_matching_count and len(expected) != len(starts):
            expected_has_extra = len(expected) > len(starts)
            extra_scan, link, identifier = (expected if expected_has_extra else starts)[end]
            extra = f"{link}/Id={identifier} started at scan {extra_scan}"
            want, got = (extra, "no request") if expected_has_extra else ("no request", extra)
            return ScanFailure(
                scan, f"Modbus request count mismatch at scan {where} for transaction {end + 1}: "
                f"{expected_route}={want}, {route}={got}"
            )
        compared[route] = end
    return None


def _include_modbus_requests(snapshots, histories):
    for route, starts in histories.items():
        snapshots[route]["modbus_targets"] = [{"link": link, "id": identifier} for _, link, identifier in starts]
        snapshots[route]["modbus_start_scans"] = [start[0] for start in starts]


def _modbus_target_text(target):
    return f"{target[0]}/Id={target[1]}" if target is not None else "no request"


def _literal_modbus_start_failure(scan, literal, observed, label):
    where = f"{scan} ({label})" if label else scan
    for route, starts in observed.items():
        for index, (want, got) in enumerate(zip_longest(literal, starts), 1):
            if want != got:
                return ScanFailure(
                    scan, f"Modbus start contract mismatch at scan {where}, request {index}: "
                    f"expected trace={_modbus_target_text(want)}, {route}={_modbus_target_text(got)}"
                )
    return None


def _transport_events_by_transaction(events):
    result = {}
    for transaction, action, origin in events:
        result.setdefault(transaction, []).append((action, origin))
    return result


def _reply_origin_text(origin):
    return f"transaction {origin[0]} reply {origin[1]}" if origin is not None else "unknown origin"


def _modbus_transport_failure(scan, events, expected_route, label):
    expected = _transport_events_by_transaction(events[expected_route])
    where = f"{scan} ({label})" if label else scan
    for route, scan_events in events.items():
        if route == expected_route:
            continue
        actual = _transport_events_by_transaction(scan_events)
        # STOP can cancel independent links in either order. Order and
        # multiplicity are significant within one transaction.
        for transaction in sorted(expected.keys() | actual.keys()):
            want, got = expected.get(transaction, []), actual.get(transaction, [])
            want_actions, got_actions = [action for action, _ in want], [action for action, _ in got]
            if want_actions != got_actions:
                want_text = ", ".join(want_actions) or "no event"
                got_text = ", ".join(got_actions) or "no event"
                return ScanFailure(
                    scan, f"Modbus transport mismatch at scan {where} for transaction {transaction}: "
                    f"{expected_route}={want_text}, {route}={got_text}"
                )
            for (_, want_origin), (_, got_origin) in zip(want, got):
                if want_origin is not None and want_origin != got_origin:
                    return ScanFailure(
                        scan, f"Modbus reply provenance mismatch at scan {where} for transaction {transaction}: "
                        f"{expected_route}={_reply_origin_text(want_origin)}, {route}={_reply_origin_text(got_origin)}"
                    )
    return None


def _discards_by_origin(discards):
    result = {}
    for transaction, reply, reason in discards:
        result.setdefault((transaction, reply), []).append(reason)
    return result


def _modbus_discard_failure(scan, discards, expected_route, label):
    expected = _discards_by_origin(discards[expected_route])
    where = f"{scan} ({label})" if label else scan
    for route, observed in discards.items():
        if route == expected_route:
            continue
        actual = _discards_by_origin(observed)
        for transaction, reply in sorted(expected.keys() | actual.keys()):
            origin = transaction, reply
            want, got = expected.get(origin), actual.get(origin)
            if want != got:
                want_text = ", ".join(want) if want else "no discard"
                got_text = ", ".join(got) if got else "no discard"
                return ScanFailure(
                    scan, f"Modbus discard mismatch at scan {where} for transaction {transaction} reply {reply}: "
                    f"{expected_route}={want_text}, {route}={got_text}"
                )
    return None


def _terminal_vm_modbus_failure(scan, routes, request_starts, transport_events, discards, label):
    histories = {route: request_starts[route] for route in routes}
    first = next(iter(histories))
    # The VM histories are observable up to termination. An unmatched
    # request cannot be paired on a later frame of this check.
    return (
        _modbus_request_failure(
            scan, histories, dict.fromkeys(histories, 0), first, label, require_matching_count=True,
        )
        or _modbus_transport_failure(
            scan, {route: transport_events[route] for route in histories}, first, label,
        )
        or _modbus_discard_failure(
            scan, {route: discards[route] for route in histories}, first, label,
        )
    )


def check_source(source, frames, *, template=None, reference=None, expect=None, watch_words=(),
                 compare_unoptimized=False, compare_unshared=False, modbus_script=None, smbp_optimization=None):
    watch_words = tuple(watch_words)
    if any(type(word) is not int or not 0 <= word < 8000 for word in watch_words):
        fail("watched word address must be in 0..7999")
    watch_words = sorted(set(watch_words))
    script = read_script(modbus_script) if modbus_script is not None else None
    retained_power_model = bool(first_retained_power_return_scan(frames))
    replays = {}

    def make_machine(route, program):
        machine = Machine(program, warm_start_model=retained_power_model)
        replays[route] = None if script is None else ReplaySession(script, machine.communication)
        return machine

    baseline = make_machine("reference SMBP", load_project(reference)) if reference else None
    template_path = template or reference
    if smbp_optimization is not None and template_path is None:
        fail("--optimize-smbp requires an SMBP template")
    template = read_template(template_path) if template_path else None
    expansion = bool(template and template.tm3dq16t)
    if baseline and baseline.program.tm3dq16t != expansion:
        fail("reference and template hardware profiles differ for TM3DQ16T")
    output_count = OUTPUT_BANK_SIZE * (2 if expansion else 1)
    reply_counts = None if script is None else [len(plan.replies) for plan in script.initial + script.replacement]
    expected_scans = _read_expected(
        expect, len(frames), output_count, modbus_reply_counts=reply_counts,
    ) if expect is not None else None
    explicit_words = set(watch_words)
    observed_words = sorted(explicit_words | {
        address for row in expected_scans or () for address in row.words.keys() | row.indeterminate_words.keys()
    })
    observed_statuses = sorted({address for row in expected_scans or () for address in row.status})
    positions = {address: index for index, address in enumerate(observed_words + observed_statuses)}
    program = compile_source(source, tm3dq16t=expansion)
    unshared = None
    machines = {"reference SMBP": baseline} if baseline is not None else {}
    machines["generated IL"] = make_machine("generated IL", program)
    native_options = {"tm3dq16t": expansion, "watch_words": observed_words,
                      "watch_status": observed_statuses, "modbus_replay": script}

    with TemporaryDirectory(prefix="m200-audit-") as d:
        folder = Path(d)
        reverse_sources = {"reconstructed IL C++": program}
        if template:
            generated = write_project(program, template, folder / "generated.smbp", optimization=smbp_optimization)
            machines["generated SMBP"] = make_machine("generated SMBP", generated)
            reverse_sources["reconstructed SMBP C++"] = generated
        if compare_unoptimized:
            conservative = compile_source(source, tm3dq16t=expansion, optimize=False)
            machines["IL without frontend optimizations"] = make_machine("IL without frontend optimizations", conservative)
            if template:
                exported = write_project(conservative, template, folder / "conservative.smbp")
                machines["SMBP without frontend optimizations"] = make_machine("SMBP without frontend optimizations", exported)
        if compare_unshared:
            try:
                unshared = compile_source(source, tm3dq16t=expansion, share_temporaries=False)
            except CompileError as error:
                fail("distinct temporary comparison could not be built: " + str(error).removeprefix("M200-E: "))
            route = "generated IL with distinct temporaries"
            machines[route] = make_machine(route, unshared)
            if template:
                exported = write_project(unshared, template, folder / "unshared.smbp")
                route = "generated SMBP with distinct temporaries"
                machines[route] = make_machine(route, exported)
        native_sources = {"original C++": source}
        for index, (route, candidate) in enumerate(reverse_sources.items()):
            reverse = folder / f"reverse-{index}.cpp"
            reverse.write_text(to_cpp(candidate))
            native_sources[route] = reverse
        native, native_failures = {}, {}
        for route, native_source in native_sources.items():
            try:
                startup = program.metadata["source_run_initialization"] if route == "original C++" else None
                native[route] = observe_native_trace(native_source, frames, **native_options,
                                                     source_run_initialization=startup)
            except NativeScanFailure as error:
                native[route] = error.trace
                native_failures[route] = error

    words = [Number("i16", f"%MW{word}") for word in observed_words]
    output_addresses = [output_address(index) for index in range(output_count)]
    expected_route = "reference SMBP" if baseline is not None else "original C++"
    request_starts = {route: [] for route in (*native, *machines)} if script is not None else {}
    compared_requests = dict.fromkeys(request_starts, 0)
    matched_native_traps = set()
    expected_fault_scans = []

    for scan, frame in enumerate(frames, 1):
        observed = {route: trace.scans[scan - 1] for route, trace in native.items() if scan <= len(trace.scans)}
        transport_events = {}
        discards = {}
        scan_starts = {}
        if request_starts:
            for route in observed:
                starts = native[route].requests_by_scan[scan - 1]
                scan_starts[route] = starts
                request_starts[route].extend((scan, link, identifier) for link, identifier in starts)
                transport_events[route] = native[route].transport_by_scan[scan - 1]
                discards[route] = native[route].discards_by_scan[scan - 1]
        local_failures = {}
        for route, machine in machines.items():
            replay = replays[route]
            try:
                observed[route] = _observe_machine(machine, frame, words, route, scan, replay,
                                                   statuses=observed_statuses)
            except ScanFailure as error:
                local_failures[route] = error
            if replay is not None:
                history = request_starts[route]
                starts = replay.request_targets[len(history):]
                scan_starts[route] = starts
                history.extend((scan, link, identifier) for link, identifier in starts)
                transport_events[route] = replay.transport_events
                discards[route] = replay.discards
        native_failure = next(((route, error) for route, error in native_failures.items()
                               if error.scan == scan), None)
        native_abort = None
        if native_failure is not None:
            route, failure = native_failure
            native_abort = ScanFailure(scan, f"{str(failure).removeprefix('M200-E: ')} in {route}")
        terminal_failure = native_abort or next(iter(local_failures.values()), None)
        literal = expected_scans[scan - 1] if expected_scans is not None else None
        label = literal.label if literal is not None else ""
        active_words = (sorted(explicit_words | literal.words.keys() | literal.indeterminate_words.keys())
                        if literal is not None else observed_words)
        active_statuses = sorted(literal.status) if literal is not None else []
        active = [positions[key] for key in active_words + active_statuses] if literal is not None else None
        scan_reference = next((route for route in (expected_route, "original C++", "generated IL")
                               if route in observed), next(iter(observed), None))
        explicit_fault = literal is not None and literal.fault is not None
        local_snapshots = None
        try:
            # Compare completed rows even when the preferred reference or
            # another route has faulted on the same scan.
            if literal is not None and literal.inspects_quality:
                local_snapshots = {
                    route: _machine_snapshot(machine, active_words, local_failures.get(route), statuses=active_statuses)
                    for route, machine in machines.items()
                }
                _assert_expected_vm_images(scan, literal, local_snapshots)
                if explicit_fault:
                    _assert_native_fault(scan, literal, native, native_failures, matched_native_traps)
                else:
                    reference, local = next(iter(local_snapshots.items()))
                    expected = (literal.outputs, [local["words"][f"%MW{word}"]["signed"] for word in active_words]
                                + [literal.status[address] for address in active_statuses])
                    addresses = output_addresses + [f"%MW{word}" for word in active_words] + active_statuses
                    for route, trace in native.items():
                        if route in observed:
                            _assert_native_word_quality(scan, literal, reference, local, route,
                                                        trace.indeterminate_words_by_scan.get(scan, {}))
                            _compare(scan, addresses, "expected trace", expected, route,
                                     _select_values(observed[route], active), label=label, skip_shared_indeterminate=True)
            elif scan_reference is not None:
                expected = observed[scan_reference]
                addresses = output_addresses + [word.code for word in words]
                if literal is not None:
                    asserted = sorted(literal.words)
                    asserted_values = [literal.words[word] for word in asserted] + [
                        literal.status[address] for address in active_statuses
                    ]
                    asserted_positions = [positions[key] for key in asserted + active_statuses]
                    _compare(
                        scan, output_addresses + [f"%MW{word}" for word in asserted] + active_statuses,
                        "expected trace", (literal.outputs, asserted_values),
                        scan_reference, _select_values(expected, asserted_positions), label=label,
                    )
                    addresses = output_addresses + [f"%MW{word}" for word in active_words] + active_statuses
                    expected = _select_values(expected, active)
                for route, actual in observed.items():
                    if route != scan_reference:
                        if active is not None:
                            actual = _select_values(actual, active)
                        _compare(scan, addresses, scan_reference, expected, route, actual, label=label,
                                 skip_shared_indeterminate=terminal_failure is not None)
            if literal is not None and scan_starts:
                # A local fault preserves the transport effects that happened
                # before it. An aborted native scan provides no transport row.
                measured_routes = dict.fromkeys(
                    route for route in (scan_reference, *observed, *local_failures) if route is not None
                )
                if literal.modbus_starts is not None:
                    starts = {route: scan_starts[route] for route in measured_routes}
                    literal_failure = _literal_modbus_start_failure(scan, literal.modbus_starts, starts, label)
                    if literal_failure is not None:
                        raise literal_failure
                if literal.modbus_events is not None:
                    events = {
                        "expected trace": literal.modbus_events,
                        **{route: transport_events[route] for route in measured_routes},
                    }
                    literal_failure = _modbus_transport_failure(scan, events, "expected trace", label)
                    if literal_failure is not None:
                        raise literal_failure
                if literal.modbus_discards is not None:
                    observed_discards = {
                        "expected trace": literal.modbus_discards,
                        **{route: discards[route] for route in measured_routes},
                    }
                    literal_failure = _modbus_discard_failure(scan, observed_discards, "expected trace", label)
                    if literal_failure is not None:
                        raise literal_failure
            if terminal_failure is not None and not explicit_fault:
                vm_failure = _terminal_vm_modbus_failure(
                    scan, machines, request_starts, transport_events, discards, label,
                ) if native_abort is not None and not local_failures and request_starts else None
                raise vm_failure or terminal_failure
            if request_starts:
                if explicit_fault:
                    modbus_failure = _terminal_vm_modbus_failure(
                        scan, machines, request_starts, transport_events, discards, label,
                    )
                else:
                    histories = {route: starts for route, starts in request_starts.items()
                                 if route not in matched_native_traps}
                    transport_reference = expected_route if expected_route in histories else next(iter(histories))
                    modbus_failure = (
                        _modbus_request_failure(scan, histories, compared_requests, transport_reference, label)
                        or _modbus_transport_failure(scan, transport_events, transport_reference, label)
                        or _modbus_discard_failure(scan, discards, transport_reference, label)
                    )
                if modbus_failure is not None:
                    raise modbus_failure
            if explicit_fault:
                expected_fault_scans.append(scan)
        except ScanFailure as error:
            if local_snapshots is None:
                local_snapshots = {
                    route: _machine_snapshot(machine, active_words, local_failures.get(route), statuses=active_statuses)
                    for route, machine in machines.items()
                }
            native_snapshots = {}
            for route in native_sources:
                row = observed.get(route)
                if row is not None and active is not None:
                    row = _select_values(row, active)
                words_quality = native[route].indeterminate_words_by_scan.get(scan)
                native_snapshots[route] = _native_snapshot(
                    scan, row, active_words, native_failures.get(route),
                    statuses=active_statuses, indeterminate_words=words_quality,
                )
            snapshots = {
                "scan": scan,
                "routes": {**local_snapshots, **native_snapshots},
            }
            if expected_fault_scans:
                snapshots["expected_fault_scans"] = list(expected_fault_scans)
            _include_modbus_requests(snapshots["routes"], request_starts)
            for route, events in transport_events.items():
                snapshots["routes"][route]["modbus_transport_events"] = [
                    {"transaction": transaction, "action": action} for transaction, action, _ in events
                ]
                replies = [
                    {"transaction": transaction, "source_transaction": origin[0], "reply": origin[1]}
                    for transaction, _, origin in events if origin is not None
                ]
                if replies:
                    snapshots["routes"][route]["modbus_reply_origins"] = replies
                snapshots["routes"][route]["modbus_discards"] = [
                    {"transaction": transaction, "reply": reply, "reason": reason}
                    for transaction, reply, reason in discards[route]
                ]
            if native_abort is not None and not local_failures and error is terminal_failure:
                error = _completed_vm_image_failure(scan, local_snapshots, label) or error
            if local_failures and len(local_snapshots) > 1:
                first = next(iter(local_snapshots))
                signature = _local_fault_signature(local_snapshots[first])
                disagreement = next((route for route, observation in local_snapshots.items()
                                     if _local_fault_signature(observation) != signature), None)
                local_modbus_failure = None
                if disagreement is None and request_starts:
                    local_modbus_failure = _terminal_vm_modbus_failure(
                        scan, local_snapshots, request_starts, transport_events, discards, label,
                    )
                snapshots["local_faults_match"] = disagreement is None and local_modbus_failure is None
                if disagreement is not None and error is terminal_failure:
                    a, b = local_snapshots[first], local_snapshots[disagreement]
                    where = f"{scan} ({label})" if label else scan
                    details = f"{first}={a['status']}, {disagreement}={b['status']}"
                    if a["status"] == b["status"]:
                        details += " with different diagnostics or partial effects"
                        flags, other_flags = a["arithmetic_status"], b["arithmetic_status"]
                        flag = next((name for name in flags if flags[name] != other_flags[name]), None)
                        if flag is not None:
                            details += f" ({flag}: {first}={flags[flag]!r}, {disagreement}={other_flags[flag]!r})"
                    error = ScanFailure(scan, f"differential execution mismatch at scan {where}: {details}")
                elif local_modbus_failure is not None and error is terminal_failure:
                    error = local_modbus_failure
            error.observations = snapshots
            raise error

    replay_failures = {}
    if script is not None:
        for route, replay in replays.items():
            try:
                replay.verify_finished()
            except CompileError as error:
                replay_failures[route] = error

    native_failures = {route: error for route, error in native_failures.items() if route not in matched_native_traps}
    if native_failures or replay_failures:
        # Every scan completed. Report which routes failed to finish their
        # scripted exchange sequence without presenting a new scan image.
        scan = len(frames) + 1
        routes = {route: {"status": "completed"} for route in (*machines, *native_sources)}
        for route, failure in native_failures.items():
            routes[route] = _native_snapshot(scan, None, observed_words, failure)
        for route, failure in replay_failures.items():
            routes[route] = {"status": "failed", "diagnostic": str(failure).removeprefix("M200-E: ")}
        if native_failures:
            route, cause = next(iter(native_failures.items()))
            message = f"{str(cause).removeprefix('M200-E: ')} in {route}"
        else:
            route, cause = next(iter(replay_failures.items()))
            message = f"after trace in {route}: {str(cause).removeprefix('M200-E: ')}"
        error = ScanFailure(scan, message)
        _include_modbus_requests(routes, request_starts)
        error.observations = {"scan": scan, "phase": "after_trace", "routes": routes}
        raise error from cause

    result = {
        "status": "local_differential_checks_passed",
        "frames": len(frames),
        "original_cpp_vs_il": True,
        "reverse_cpp_vs_il": True,
        "official_editor": "pending",
        "physical_plc": "pending",
    }
    if template:
        result["generated_smbp_vs_il"] = True
        if smbp_optimization is not None:
            result["smbp_optimization"] = smbp_optimization
    if baseline:
        result["reference_smbp"] = True
    if expected_scans is not None:
        result["expected_trace"] = True
    if expected_fault_scans:
        result["expected_fault_scans"] = expected_fault_scans
        result["native_comparisons_through_scan"] = expected_fault_scans[0] - 1
        if expected_fault_scans[0] == 1:
            result["original_cpp_vs_il"] = False
            result["reverse_cpp_vs_il"] = False
    if watch_words:
        result["watched_words"] = watch_words
    if observed_statuses:
        result["watched_status"] = observed_statuses
    if compare_unoptimized:
        result["frontend_optimization_comparison"] = True
    if unshared is not None:
        compared_layouts = {}
        for mode, candidate in (("shared", program), ("unshared", unshared)):
            allocation = candidate.metadata["allocation"]
            compared_layouts[mode] = {
                "bits": allocation["allocated_bits"], "words": allocation["allocated_words"],
            }
        result["temporary_allocation_comparison"] = {**compared_layouts, "smbp_checked": template is not None}
    if script is not None:
        result["modbus_replay"] = {
            "transactions": script.transactions,
            "ignored_replies": replays["generated IL"].ignored_replies,
        }
    return result


def check_recording_failure(
    source, frames, directory, *, template=None, reference=None, expect=None,
    watch_words=(), compare_unoptimized=False, compare_unshared=False, modbus_script=None,
    source_root=None, smbp_optimization=None,
):
    """Check immutable local inputs and retain a portable replay on scan failure."""
    watch_words = tuple(watch_words)
    output = Path(directory)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() or output.is_symlink():
        fail("counterexample directory already exists; choose a new path")
    with TemporaryDirectory(prefix=".m200-replay-", dir=output.parent) as work:
        work = Path(work).resolve()
        draft = work / "replay"
        inputs = {}
        template_args = []
        if template is not None:
            draft.mkdir()
            copied_template = draft / "template.smbp"
            copyfile(template, copied_template)
            inputs["template"] = read_template(copied_template)
            template_args = ["--template", copied_template.name]
        source_file = snapshot_source(source, draft / "source", work, source_root=source_root)
        args = ["check", str(source_file.relative_to(draft)), "--trace", "trace.json", *template_args]
        for key, filename, path in (
            ("reference", "reference.smbp", reference),
            ("expect", "expected.json", expect),
            ("modbus_script", "modbus.json", modbus_script),
        ):
            if path is not None:
                copyfile(path, draft / filename)
                inputs[key] = draft / filename
                args.extend(("--" + key.replace("_", "-"), filename))
        for word in watch_words:
            args.extend(("--watch-word", str(word)))
        if compare_unoptimized:
            args.append("--compare-unoptimized")
        if compare_unshared:
            args.append("--compare-unshared")
        if smbp_optimization is not None:
            args.extend(("--optimize-smbp", smbp_optimization))
        try:
            return check_source(
                source_file, frames, **inputs, watch_words=watch_words,
                compare_unoptimized=compare_unoptimized, compare_unshared=compare_unshared,
                smbp_optimization=smbp_optimization,
            )
        except ScanFailure as error:
            # A Modbus script also validates later request starts. Keep its
            # full trace so truncation does not invalidate that script.
            observations = getattr(error, "observations", None)
            prefix = len(frames) if modbus_script is not None else min(error.scan, len(frames))
            # The first retained return opts in to the local %S1 provider for
            # the entire trace, including preceding scans.
            prefix = max(prefix, first_retained_power_return_scan(frames))
            (draft / "trace.json").write_text(json.dumps(frames[:prefix], indent=2) + "\n")
            if expect is not None and prefix < len(frames):
                path = inputs["expect"]
                rows = loads(path.read_text())
                path.write_text(json.dumps(rows[:prefix], indent=2) + "\n")
            record = {
                "first_failing_scan": error.scan,
                "frames": prefix,
                "diagnostic": str(error),
                "argv": args,
                "sha256": {
                    str(path.relative_to(draft)): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in sorted(draft.rglob("*")) if path.is_file()
                },
            }
            if observations is not None:
                record["scan_observations"] = observations
            (draft / "replay.json").write_text(json.dumps(record, indent=2) + "\n")
            if output.exists() or output.is_symlink():
                raise CompileError(f"{error}\ncounterexample destination appeared during the check") from error
            try:
                draft.rename(output)
            except OSError as publish_error:
                raise CompileError(f"{error}\ncounterexample could not be saved: {publish_error}") from publish_error
            raise CompileError(f"{error}\ncounterexample saved to {output}") from error
