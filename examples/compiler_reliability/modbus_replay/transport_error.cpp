#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};

void scan() {
    if (plc::input(2)) { plc::write_word(100, 1234); }
    reader.update(plc::input(0), plc::input(1));
    plc::output(0, reader.done());
    plc::output(1, reader.busy());
    plc::output(2, reader.aborted());
    plc::output(3, reader.error());
    plc::write_word(101, reader.comm_error());
    plc::write_dword(102, reader.oper_error());
}
