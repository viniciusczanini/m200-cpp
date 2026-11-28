#include <plc.hpp>

plc::WriteVar writer{0, plc::Link::Serial1, 1, 1,
                     plc::Object::SingleRegister, 17, 1, 100};

void scan() {
    const bool start = plc::input(0);
    const bool launch = plc::input_rising(0);
    if (plc::input(1)) { plc::write_word(100, -32767); }
    if (plc::input(2)) { plc::write_word(100, -16382); }
    if (plc::input(3)) { plc::write_word(100, 16389); }

    // The staging word may change while a write is in flight. Show what the
    // validated transaction sent, even if the next command is already staged.
    if (launch && !writer.busy()) { plc::write_word(104, plc::read_word(100)); }
    const bool was_done = writer.done();
    writer.update(start, false);
    if (writer.error()) {
        plc::write_output_bits_i16(16, 16, 0);
    } else if (writer.done() && !was_done) {
        plc::write_output_bits_i16(16, 16, plc::read_word(104));
    }

    plc::output(0, plc::output_state(16));
    plc::output(1, plc::output_state(31));
    plc::output(2, writer.busy());
    plc::output(3, writer.done());
    plc::output(4, writer.error());
    plc::write_word(101, writer.comm_error());
    plc::write_dword(102, writer.oper_error());
}
