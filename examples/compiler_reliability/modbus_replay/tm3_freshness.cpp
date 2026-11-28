#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
plc::Ton freshness{0, 10, 5};
bool active = false;
bool blocked = false;

void scan() {
    const bool start = plc::input(0);
    const bool ack = plc::input_rising(1);
    const bool expired = freshness.done();
    plc::write_word(102, freshness.value());

    const bool was_done = reader.done();
    reader.update(start, false);
    const bool fresh = reader.done() && !was_done;

    // An elapsed application deadline takes precedence over data received
    // on this scan, even while the Modbus exchange can still succeed.
    if (expired || reader.error()) {
        active = false;
        blocked = true;
        plc::write_output_bits_i16(16, 16, 0);
    } else if (blocked) {
        if (ack && !start && !reader.busy()) { blocked = false; }
    } else if (fresh) {
        plc::write_output_bits_i16(16, 16, plc::read_word(100));
        freshness.execute(false);
        active = true;
    }

    freshness.execute(active);
    plc::output(0, plc::output_state(16));
    plc::output(1, reader.busy());
    plc::output(2, reader.done());
    plc::output(3, expired);
    plc::output(4, blocked);
    plc::output(5, fresh);
    plc::write_word(101, reader.comm_error());
}
