#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
plc::WriteVar writer{0, plc::Link::Serial1, 1, 1,
                    plc::Object::Coils, 33, 16, 110};

void scan() {
    plc::write_word(110, 16387);
    // Poll the outgoing owner first so a terminal read can free the shared
    // serial line before a fresh write command in the same scan.
    reader.update(plc::input(0), false);
    writer.update(plc::input(1), false);

    if (reader.error()) {
        plc::write_output_bits_i16(16, 16, 0);
    } else if (writer.done()) {
        plc::write_output_bits_i16(16, 16, plc::read_word(110));
    } else if (reader.done()) {
        plc::write_output_bits_i16(16, 16, plc::read_word(100));
    }

    plc::output(0, plc::output_state(16));
    plc::output(1, plc::output_state(31));
    plc::output(2, reader.busy());
    plc::output(3, reader.error());
    plc::output(4, writer.busy());
    plc::output(5, writer.done());
    plc::output(6, writer.error());
    plc::write_word(101, reader.comm_error());
    plc::write_word(111, writer.comm_error());
    plc::write_dword(112, writer.oper_error());
}
