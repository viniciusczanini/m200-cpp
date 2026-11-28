#include <plc.hpp>

plc::ReadVar serial{0, plc::Link::Serial1, 1, 1,
                    plc::Object::DiscreteInputs, 17, 16, 100};
plc::ReadVar ethernet{1, plc::Link::Ethernet, 1, 1,
                      plc::Object::DiscreteInputs, 33, 16, 110};

void scan() {
    if (plc::input(2)) {
        serial.set_property(plc::CommProperty::FirstObj, 18);
    }
    serial.update(plc::input(0), false);
    ethernet.update(plc::input(1), false);

    plc::output(0, serial.busy());
    plc::output(1, serial.done());
    plc::output(2, serial.error());
    plc::output(3, ethernet.busy());
    plc::output(4, ethernet.done());
    plc::output(5, ethernet.error());
    plc::write_word(101, serial.comm_error());
    plc::write_word(103, serial.property(plc::CommProperty::FirstObj));
}
