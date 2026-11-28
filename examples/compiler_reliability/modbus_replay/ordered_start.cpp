#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};

void scan() {
    reader.update(plc::input(0) && plc::input(1), false);
    plc::output(0, reader.done());
}
