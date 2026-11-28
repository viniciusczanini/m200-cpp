#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};

void scan() {
    const bool start = plc::input(0);
    const bool ack = plc::input_rising(2);
    reader.update(start, false);
    plc::output(0, reader.busy());
    plc::output(1, reader.done());
    plc::write_word(103, reader.comm_error());

    if (plc::input(1)) {
        plc::write_output_bits_i16(16, 16, -32767);
        plc::write_m(9, true);
        plc::output(3, true);
        plc::write_word(122, 7);
        plc::div_word(122, 1, 0);
        plc::output(2, plc::read_word(122) == 0);
        plc::output(5, true);
    }

    if (ack && !start && !reader.busy()) {
        plc::write_word(122, 7);
        plc::reset_bit("%S18", true);
        plc::write_m(9, false);
    }

    const bool inhibited = plc::read_m(9);
    if (reader.done() && !inhibited) {
        plc::write_output_bits_i16(16, 16, plc::read_word(100));
    } else if (inhibited) {
        plc::write_output_bits_i16(16, 16, 0);
    }
    plc::output(3, inhibited);
    plc::output(4, plc::output_state(16));
    plc::output(6, plc::output_state(31));
}
