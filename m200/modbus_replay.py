"""In-process replay of token-tagged Modbus outcomes for the local checker."""

from dataclasses import dataclass
import heapq
from pathlib import Path
import re
from typing import Optional, Union

from .jsonio import loads
from .modbus import BROADCAST_COMPLETE, ModbusTransportError
from .model import fail


DISCARD_REASONS = {"R": "retired", "D": "duplicate", "C": "canceled-ready"}


@dataclass(frozen=True)
class PollError:
    comm_error: int
    oper_error: int


@dataclass(frozen=True)
class Reply:
    after_ms: int
    # None represents the local transport confirming a broadcast send.
    payload: Union[bytes, PollError, None]
    ordinal: int


@dataclass(frozen=True)
class Exchange:
    request: bytes
    replies: tuple


@dataclass(frozen=True)
class ReplayScript:
    initial: tuple
    replacement: tuple = ()
    rebind_at_ms: Optional[int] = None

    @property
    def transactions(self):
        return len(self.initial) + len(self.replacement)


def _pdu(text, name):
    if not isinstance(text, str) or re.fullmatch(r"(?:[0-9A-Fa-f]{2}){1,253}", text) is None:
        fail(f"Modbus replay {name} must be 1..253 PDU bytes written as hexadecimal")
    return bytes.fromhex(text)


def parse_script(rows):
    if not isinstance(rows, list) or len(rows) > 1024:
        fail("Modbus replay script must be an array of up to 1024 exchanges")
    exchanges = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) != {"request", "replies"}:
            fail(f"Modbus replay exchange {index} requires request and replies")
        request = _pdu(row["request"], f"exchange {index} request")
        if not isinstance(row["replies"], list) or len(row["replies"]) > 16:
            fail(f"Modbus replay exchange {index} requires an array of up to 16 replies")
        replies = []
        for ordinal, reply in enumerate(row["replies"], 1):
            fields = set(reply) if isinstance(reply, dict) else set()
            if fields == {"after_ms", "pdu"}:
                payload = _pdu(reply["pdu"], f"exchange {index} reply")
            elif fields == {"after_ms", "kind"} and reply["kind"] == "broadcast":
                payload = None
            elif fields == {"after_ms", "kind", "comm_error", "oper_error"} and reply["kind"] == "error":
                comm, oper = reply["comm_error"], reply["oper_error"]
                if type(comm) is not int or not 0 <= comm <= 255:
                    fail(f"Modbus replay exchange {index} comm_error must be in 0..255")
                if type(oper) is not int or not -(1 << 31) <= oper < 1 << 31:
                    fail(f"Modbus replay exchange {index} oper_error must be a signed 32-bit integer")
                payload = PollError(comm, oper)
            else:
                fail(f'Modbus replay exchange {index} reply requires after_ms and pdu or kind "broadcast"/"error"')
            delay = reply["after_ms"]
            if type(delay) is not int or not 0 <= delay <= (1 << 63) - 1:
                fail(f"Modbus replay exchange {index} after_ms must be a nonnegative integer")
            replies.append(Reply(delay, payload, ordinal))
        exchanges.append(Exchange(request, tuple(sorted(replies, key=lambda reply: reply.after_ms))))
    return tuple(exchanges)


def read_script(path):
    data = loads(Path(path).read_text())
    if isinstance(data, list):
        return ReplayScript(parse_script(data))
    if not isinstance(data, dict) or set(data) != {"initial", "replacement", "rebind_at_ms"}:
        fail("Modbus replay rebind requires initial, replacement and rebind_at_ms")
    time = data["rebind_at_ms"]
    if type(time) is not int or not 0 <= time <= (1 << 63) - 1:
        fail("Modbus replay rebind_at_ms must be a nonnegative integer")
    script = ReplayScript(parse_script(data["initial"]), parse_script(data["replacement"]), time)
    if script.transactions > 1024:
        fail("Modbus replay allows up to 1024 exchanges across adapters")
    return script


class ModbusReplay:
    def __init__(self, exchanges, *, request_targets=None, transport_events=None, discards=None,
                 transaction_offset=0):
        self.exchanges = exchanges
        self.started = 0
        self.ignored_replies = 0
        self.request_targets = [] if request_targets is None else request_targets
        self.transport_events = [] if transport_events is None else transport_events
        self.discards = [] if discards is None else discards
        self.transaction_offset = transaction_offset
        self._active = {}
        self._delivery_queue = []

    def start(self, config, request, now_ms):
        index = self.started
        if index >= len(self.exchanges):
            fail(f"Modbus replay unexpected transaction {index + 1}: {request.hex()}")
        exchange = self.exchanges[index]
        if request != exchange.request:
            fail(f"Modbus replay transaction {index + 1}: expected {exchange.request.hex()}, got {request.hex()}")
        self.started += 1
        self.request_targets.append((config.link, config.id))
        token = self.started
        self._active[token] = None
        for reply in exchange.replies:
            heapq.heappush(self._delivery_queue, (now_ms + reply.after_ms, token, reply.ordinal, reply.payload))
        return token

    def advance(self, now_ms):
        """Advance arrivals even when the application does not poll this scan."""
        while self._delivery_queue and self._delivery_queue[0][0] <= now_ms:
            _, token, ordinal, payload = heapq.heappop(self._delivery_queue)
            origin = self.transaction_offset + token, ordinal
            if token not in self._active:
                self._record_discard(origin, "retired")
            elif self._active[token] is not None:
                self._record_discard(origin, "duplicate")
            else:
                self._active[token] = (payload, origin)

    def _record_discard(self, origin, reason):
        self.discards.append((*origin, reason))
        self.ignored_replies += 1

    def poll(self, token, now_ms):
        self.advance(now_ms)
        if token not in self._active:
            fail("Modbus replay polled a retired transaction")
        reply = self._active[token]
        if reply is None:
            return None
        del self._active[token]
        payload, origin = reply
        transaction = self.transaction_offset + token
        if isinstance(payload, PollError):
            self.transport_events.append((transaction, "transport error delivered", origin))
            raise ModbusTransportError("scripted Modbus transport error", payload.comm_error, payload.oper_error)
        action = "broadcast completed" if payload is None else "reply delivered"
        self.transport_events.append((transaction, action, origin))
        return BROADCAST_COMPLETE if payload is None else payload

    def cancel(self, token):
        # The communication engine may cancel after observing a terminal error.
        self.transport_events.append((self.transaction_offset + token, "cancel", None))
        reply = self._active.pop(token, None)
        if reply is not None:
            self._record_discard(reply[1], "canceled-ready")

    def verify_finished(self):
        if self.started != len(self.exchanges):
            fail(f"Modbus replay started {self.started} of {len(self.exchanges)} scripted transactions")


class ReplaySession:
    """Allow each adapter to finish or retire tokens issued before rebinding."""

    def __init__(self, script, engine):
        self.request_targets = []
        self.transport_events = []
        self.discards = []
        observations = {"request_targets": self.request_targets, "transport_events": self.transport_events,
                        "discards": self.discards}
        self.initial = ModbusReplay(script.initial, **observations)
        self.replacement = ModbusReplay(script.replacement, transaction_offset=len(script.initial), **observations)
        self.rebind_at_ms = script.rebind_at_ms
        self.engine = engine
        engine.transport = self.initial

    def before_scan(self, now_ms):
        self.transport_events.clear()
        self.discards.clear()
        self.initial.advance(now_ms)
        self.replacement.advance(now_ms)
        if self.rebind_at_ms is not None and now_ms >= self.rebind_at_ms:
            self.engine.transport = self.replacement

    @property
    def ignored_replies(self):
        return self.initial.ignored_replies + self.replacement.ignored_replies

    def verify_finished(self):
        self.initial.verify_finished()
        self.replacement.verify_finished()


def native_header(script):
    """Render a bounded C++ adapter with the same token and clock contract."""
    def encoded(pdu):
        return "{%d, {%s}}" % (len(pdu), ",".join(map(str, pdu)))

    plans, deliveries = [], []
    for transaction, exchange in enumerate(script.initial + script.replacement, 1):
        start = len(deliveries)
        for reply in exchange.replies:
            payload = reply.payload
            if isinstance(payload, PollError):
                kind, pdu, comm, oper = "Error", b"", payload.comm_error, payload.oper_error
            elif payload is None:
                kind, pdu, comm, oper = "BroadcastComplete", b"", 0, 0
            else:
                kind, pdu, comm, oper = "Response", payload, 0, 0
            deliveries.append("{%dULL, %s, %d, %d, ModbusPollKind::%s, %d, %d}" % (
                reply.after_ms, encoded(pdu), transaction, reply.ordinal, kind, comm, oper,
            ))
        plans.append("{%s, %d, %d}" % (encoded(exchange.request), start, len(deliveries)))
    return r"""
namespace _M200ModbusReplay {
using namespace plc::detail;
struct Pdu { unsigned size; unsigned char bytes[modbus_pdu_capacity]; };
struct Delivery {
    unsigned long long delay;
    Pdu pdu;
    unsigned transaction, ordinal;
    ModbusPollKind kind;
    plc::i16 comm_error;
    plc::i32 oper_error;
};
struct Plan { Pdu pdu; unsigned first; unsigned last; };
constexpr Delivery deliveries[] = {%s};
constexpr Plan plans[] = {%s};
constexpr unsigned count = %d;
constexpr unsigned initial_count = %d;
constexpr bool rebind_enabled = %s;
constexpr unsigned long long rebind_at = %dULL;
struct State {
    unsigned long long since;
    unsigned next;
    const Delivery* ready;
    bool active;
};
State states[count ? count : 1] = {};
struct Target { int link, id; };
Target targets[count ? count : 1] = {};
unsigned accepted = 0;
unsigned observed = 0;
struct TransportEvent { char action; unsigned transaction; const Delivery* reply; };
constexpr unsigned transport_capacity = count ? count * 2 : 1;
TransportEvent transport_events[transport_capacity] = {};
unsigned transport_event_count = 0;
struct Discard { const Delivery* reply; char reason; };
constexpr unsigned discard_capacity = %d;
Discard scan_discards[discard_capacity ? discard_capacity : 1] = {};
unsigned scan_discard_count = 0;
struct Adapter { unsigned first, end, next; };
Adapter adapters[] = {{0, initial_count, 0}, {initial_count, count, initial_count}};

[[noreturn]] void invalid(const char* message, unsigned token) {
    std::fprintf(stderr, "Modbus replay %%s (transaction %%u)\n", message, token);
    __builtin_trap();
}

void record_transport_event(char action, unsigned index, const Delivery* reply = nullptr) {
    // A terminal poll can be followed by cancellation after an error.
    if (transport_event_count == transport_capacity)
        invalid("too many transport callbacks on one scan", index + 1);
    transport_events[transport_event_count++] = {action, index + 1, reply};
}

void record_discard(const Delivery& reply, char reason) {
    if (scan_discard_count == discard_capacity)
        invalid("too many discarded outcomes on one scan", reply.transaction);
    scan_discards[scan_discard_count++] = {&reply, reason};
}

void advance(unsigned long long now) {
    for (const Adapter& adapter : adapters) {
        for (unsigned index = adapter.first; index < adapter.next; ++index) {
            State& state = states[index];
            while (state.next < plans[index].last && now - state.since >= deliveries[state.next].delay) {
                const Delivery& reply = deliveries[state.next++];
                if (state.active && !state.ready) state.ready = &reply;
                else record_discard(reply, state.active ? 'D' : 'R');
            }
        }
    }
}

ModbusStartResult start(void* context, const CommunicationConfig& config, const unsigned char* bytes,
                        unsigned size, unsigned long long now) {
    auto& adapter = *static_cast<Adapter*>(context);
    if (adapter.next == adapter.end) invalid("unexpected request", adapter.next + 1);
    const Plan& plan = plans[adapter.next];
    if (size != plan.pdu.size) invalid("request differs from script", adapter.next + 1);
    for (unsigned i = 0; i < size; ++i)
        if (bytes[i] != plan.pdu.bytes[i]) invalid("request differs from script", adapter.next + 1);
    states[adapter.next++] = {now, plan.first, nullptr, true};
    targets[accepted++] = {config.link, config.id};
    return {true, adapter.next - adapter.first};
}

void report_scan_events() {
    while (observed < accepted) {
        const Target& target = targets[observed++];
        std::printf(" %%d:%%d", target.link, target.id);
    }
    for (unsigned i = 0; i < transport_event_count; ++i) {
        const TransportEvent& event = transport_events[i];
        std::printf(" %%c:%%u", event.action, event.transaction);
        if (event.reply) std::printf(":%%u:%%u", event.reply->transaction, event.reply->ordinal);
    }
    transport_event_count = 0;
    for (unsigned i = 0; i < scan_discard_count; ++i) {
        const Discard& discard = scan_discards[i];
        std::printf(" X:%%u:%%u:%%c", discard.reply->transaction, discard.reply->ordinal, discard.reason);
    }
    scan_discard_count = 0;
}

unsigned exchange_index(void* context, ModbusToken token) {
    const auto& adapter = *static_cast<Adapter*>(context);
    if (!token || token > adapter.next - adapter.first)
        invalid("unknown request token", static_cast<unsigned>(token));
    return adapter.first + static_cast<unsigned>(token) - 1;
}

ModbusPollResult poll(void* context, ModbusToken token, unsigned long long now,
                      unsigned char* destination, unsigned capacity) {
    unsigned index = exchange_index(context, token);
    State& state = states[index];
    if (!state.active)
        invalid("polled a retired request", static_cast<unsigned>(token));
    advance(now);
    const Delivery* reply = state.ready;
    if (!reply) return {};
    if (reply->pdu.size > capacity) invalid("reply exceeds buffer", static_cast<unsigned>(token));
    for (unsigned i = 0; i < reply->pdu.size; ++i) destination[i] = reply->pdu.bytes[i];
    state.active = false;
    state.ready = nullptr;
    if (reply->kind == ModbusPollKind::Error) {
        record_transport_event('E', index, reply);
        return {ModbusPollKind::Error, 0, reply->comm_error, reply->oper_error};
    }
    if (reply->kind == ModbusPollKind::BroadcastComplete) {
        record_transport_event('B', index, reply);
        return {ModbusPollKind::BroadcastComplete, 0};
    }
    record_transport_event('R', index, reply);
    return {ModbusPollKind::Response, reply->pdu.size};
}

void cancel(void* context, ModbusToken token) {
    unsigned index = exchange_index(context, token);
    State& state = states[index];
    state.active = false;
    if (state.ready) record_discard(*state.ready, 'C');
    state.ready = nullptr;
    record_transport_event('C', index);
}

void install() {
    modbus_transport = {&adapters[0], start, poll, cancel};
}

void before_scan(unsigned long long now) {
    advance(now);
    if (rebind_enabled && now >= rebind_at)
        modbus_transport = {&adapters[1], start, poll, cancel};
}

void finish() {
    for (const Adapter& adapter : adapters)
        if (adapter.next != adapter.end) invalid("scripted request was never started", adapter.next + 1);
}
} // namespace _M200ModbusReplay
""" % (",\n".join(deliveries) or "{}", ",\n".join(plans) or "{}", script.transactions,
       len(script.initial), "true" if script.rebind_at_ms is not None else "false",
       script.rebind_at_ms or 0, len(deliveries))
