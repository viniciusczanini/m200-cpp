#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};

void scan() {
    if (plc::input(1)) {
        plc::div_word(100, 1, 0);
        plc::div_word(101, 1, 0);
    }
    reader.update(plc::input(0), plc::input(2));

    plc::output(0, reader.done());
    plc::output(1, reader.busy());
    plc::output(2, false);
    if (reader.done()) { plc::output(2, plc::read_word(100) == 4660); }
    plc::output(3, reader.error());
    plc::output(4, plc::system(18));
    plc::write_word(104, reader.comm_error());
}
