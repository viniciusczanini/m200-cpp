#include <plc.hpp>

plc::WriteVar writer{0, plc::Link::Serial1, 0, 1,
                    plc::Object::Coils, 17, 16, 100};

void scan() {
    plc::write_word(100, 42);
    writer.update(plc::input(0), plc::input(1));

    plc::output(0, writer.done());
    plc::output(1, writer.busy());
    plc::output(2, writer.aborted());
    plc::output(3, writer.error());
    plc::write_word(101, writer.comm_error());
    plc::write_dword(102, writer.oper_error());
}
