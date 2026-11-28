#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
bool blocked = false;

void scan() {
    const bool start = plc::input(0);
    const bool ack = plc::input_rising(1);
    reader.update(start, false);

    // A valid remote Busy exception leaves the last confirmed image in place.
    // A malformed reply inhibits the image until a fresh idle ACK.
    const bool retryable = reader.error() && reader.comm_error() == 254
                           && reader.oper_error() == 6;
    if (reader.error() && !retryable) {
        blocked = true;
    } else if (ack && !start && !reader.busy()) {
        blocked = false;
    }

    if (blocked) {
        plc::write_output_bits_i16(16, 16, 0);
    } else if (reader.done()) {
        plc::write_output_bits_i16(16, 16, plc::read_word(100));
    }

    plc::output(0, plc::output_state(16));
    plc::output(1, plc::output_state(31));
    plc::output(2, reader.busy());
    plc::output(3, reader.done());
    plc::output(4, reader.error());
    plc::output(5, retryable);
    plc::output(6, blocked);
    plc::write_word(101, reader.comm_error());
    plc::write_dword(102, reader.oper_error());
}
