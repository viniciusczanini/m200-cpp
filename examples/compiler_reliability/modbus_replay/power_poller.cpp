#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
plc::Ton diagnostic_timer{0, 10, 2};

void scan() {
    if (plc::input(2)) {
        reader.set_property(plc::CommProperty::FirstObj, 18);
        reader.set_property(plc::CommProperty::Timeout, 2);
        diagnostic_timer.set_preset(3);
    }
    diagnostic_timer.execute(plc::input(3));

    reader.update(plc::input(0), plc::input(1));
    plc::output(0, reader.done());
    plc::output(1, reader.busy());
    plc::output(2, reader.aborted());
    plc::output(3, reader.error());
    plc::write_word(101, reader.comm_error());
    plc::write_word(102, diagnostic_timer.preset());
    plc::write_word(103, reader.property(plc::CommProperty::FirstObj));
    plc::write_word(104, reader.property(plc::CommProperty::Timeout));
    plc::write_word(105, diagnostic_timer.value());
}
