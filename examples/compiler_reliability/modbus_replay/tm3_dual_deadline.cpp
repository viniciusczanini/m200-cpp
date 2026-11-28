#include <plc.hpp>

plc::ReadVar serial{0, plc::Link::Serial1, 1, 1,
                    plc::Object::DiscreteInputs, 17, 16, 100};
plc::ReadVar ethernet{1, plc::Link::Ethernet, 1, 1,
                      plc::Object::DiscreteInputs, 33, 16, 110};

void scan() {
    serial.update(plc::input(0), false);
    ethernet.update(plc::input(1), false);

    if (plc::input(2)) {
        plc::write_word(100, -32767);
        plc::write_output_bits_i16(16, 16, plc::read_word(100));
    }

    // A successful read on the other link cannot clear the serial fault latch.
    if (serial.error()) {
        plc::write_m(20, true);
    } else if (serial.done()) {
        plc::write_m(20, false);
    }
    const bool blocked = plc::read_m(20);
    if (blocked) {
        plc::write_output_bits_i16(16, 16, 0);
    } else if (serial.done()) {
        plc::write_output_bits_i16(16, 16, plc::read_word(100));
    } else if (ethernet.done()) {
        plc::write_output_bits_i16(16, 16, plc::read_word(110));
    }

    plc::output(0, plc::output_state(16));
    plc::output(1, serial.busy());
    plc::output(2, ethernet.busy());
    plc::output(3, serial.error());
    plc::output(4, serial.done());
    plc::output(5, ethernet.done());
    plc::output(6, blocked);
    plc::write_word(101, serial.comm_error());
}
