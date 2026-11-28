#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
bool acknowledged = false;
bool armed = false;
bool authorized_request = false;

void scan() {
    const bool warm = plc::system(1);
    const bool ack = plc::input(1);
    const bool permit = plc::input(2);
    const bool ack_edge = plc::input_rising(1);
    const bool permit_edge = plc::input_rising(2);
    const bool was_busy = reader.busy();
    const bool was_done = reader.done();
    reader.update(plc::input(0), false);
    const bool fresh = reader.done() && !was_done;

    if (warm) {
        acknowledged = false;
        armed = false;
        authorized_request = false;
        plc::write_output_bits_i16(16, 16, 0);
    } else {
        // Record the authorization of the accepted start before either
        // local button can change the permission on this scan.
        if (!was_busy && reader.busy()) { authorized_request = armed; }
        if (ack_edge && !permit) { acknowledged = true; }
        if (permit_edge && !ack && acknowledged) { armed = true; }

        if (fresh && armed && authorized_request) {
            plc::write_output_bits_i16(16, 16, plc::read_word(100));
        }
    }

    plc::output(0, plc::output_state(16));
    plc::output(1, plc::output_state(31));
    plc::output(2, warm);
    plc::output(3, acknowledged);
    plc::output(4, armed);
    plc::output(5, reader.busy());
    plc::output(6, reader.done());
    plc::output(7, authorized_request);
    plc::output(8, fresh);
}
