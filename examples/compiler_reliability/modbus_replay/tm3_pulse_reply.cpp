#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
plc::Pulse command_pulse{0, 10, 3};

void scan() {
    const bool permit = plc::input(1);
    const bool was_done = reader.done();
    reader.update(plc::input(0), false);
    const bool fresh = reader.done() && !was_done;

    // Each pulse carries the value that was accepted at its start.
    if (fresh && permit && !command_pulse.done()) {
        plc::write_word(102, plc::read_word(100));
    }
    const bool active = command_pulse.update(fresh && permit);
    if (active && permit) {
        plc::write_output_bits_i16(16, 16, plc::read_word(102));
    } else {
        plc::write_output_bits_i16(16, 16, 0);
    }

    plc::output(0, plc::output_state(16));
    plc::output(1, plc::output_state(31));
    plc::output(2, active);
    plc::output(3, reader.busy());
    plc::output(4, reader.done());
    plc::output(5, reader.error());
    plc::output(6, fresh);
    plc::write_word(101, reader.comm_error());
    plc::write_word(103, command_pulse.value());
}
