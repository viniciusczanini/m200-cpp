#include <plc.hpp>

plc::Pulse window{0, 10, 3};

void scan() {
    const bool request = plc::input(0);
    const bool fresh_request = plc::input_rising(0);
    const bool unsafe = !plc::input(1) || plc::input(2);
    const bool acknowledge = plc::input_rising(3);
    const bool before = window.done();
    bool locked = plc::read_word(80) != 0;

    if (unsafe) { locked = true; }
    else if (acknowledge && !request && !before) { locked = false; }

    const bool active = window.update(fresh_request && !locked);
    if (locked) { plc::write_word(80, 1); }
    else { plc::write_word(80, 0); }
    plc::output(0, active && !locked);
    plc::output(1, locked);
    plc::output(2, before);
    plc::output(3, active);
    plc::write_word(70, window.value());
}
