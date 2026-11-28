#include <plc.hpp>

plc::ReadVar heartbeat{0, plc::Link::Ethernet, 1, 1,
                       plc::Object::DiscreteInputs, 17, 16, 100};
plc::ReadVar payload{1, plc::Link::Serial1, 1, 1,
                     plc::Object::DiscreteInputs, 33, 16, 110};
plc::Ton heartbeat_age{0, 10, 4};
bool armed = false;
bool inhibited = false;

void scan() {
    const bool start_heartbeat = plc::input(0);
    const bool start_payload = plc::input(1);
    const bool ack = plc::input_rising(2);
    const bool expired = heartbeat_age.done();
    plc::write_word(102, heartbeat_age.value());

    const bool heartbeat_was_done = heartbeat.done();
    heartbeat.update(start_heartbeat, false);
    const bool fresh_heartbeat = heartbeat.done() && !heartbeat_was_done;

    const bool payload_was_done = payload.done();
    payload.update(start_payload, expired);
    const bool fresh_payload = payload.done() && !payload_was_done;

    // The command exchange must abort even if the heartbeat link succeeds
    // on the scan that reaches the deadline.
    if (expired) {
        inhibited = true;
        armed = false;
        plc::write_output_bits_i16(16, 16, 0);
    } else if (inhibited) {
        if (ack && !start_heartbeat && !start_payload) { inhibited = false; }
    } else {
        if (fresh_heartbeat) {
            heartbeat_age.execute(false);
            armed = true;
        }
        if (armed && fresh_payload) {
            plc::write_output_bits_i16(16, 16, plc::read_word(110));
        }
    }

    heartbeat_age.execute(armed);
    plc::output(0, plc::output_state(16));
    plc::output(1, heartbeat.done());
    plc::output(2, payload.aborted());
    plc::output(3, payload.done());
    plc::output(4, expired);
    plc::output(5, inhibited);
    plc::output(6, payload.busy());
    plc::output(7, plc::output_state(31));
    plc::output(8, heartbeat.busy());
    plc::write_word(101, payload.comm_error());
}
