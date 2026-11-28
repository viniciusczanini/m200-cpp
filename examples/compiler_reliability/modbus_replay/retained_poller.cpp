#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
plc::Ton qualify{0, 10, 3};

void scan() {
    const bool warm = plc::system(1);
    const bool start = plc::input(0);
    const bool fresh_ack = plc::input_rising(1);
    bool blocked = plc::read_word(103) != 0;

    if (warm) {
        blocked = true;
        plc::write_word(104, plc::add_i16(plc::read_word(104), 1));
    } else if (!start && fresh_ack) {
        blocked = false;
    }

    const bool eligible = qualify.update(start && !blocked);
    reader.update(eligible, false);
    plc::output(0, warm);
    plc::output(1, reader.busy());
    plc::output(2, reader.done());
    plc::output(3, eligible);
    plc::output(4, blocked);
    plc::write_word(102, qualify.value());
    if (blocked) { plc::write_word(103, 1); }
    else { plc::write_word(103, 0); }
}
