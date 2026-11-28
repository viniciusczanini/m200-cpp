#include <plc.hpp>

plc::Tof delay{0, 10, 3, false, true};

void scan() {
    if (plc::input(1)) { delay.set_preset(5); }
    if (plc::input(2)) { delay.execute(plc::input(0)); }
    plc::write_word(70, delay.value());
    plc::write_word(71, delay.preset());
    plc::output(0, delay.done());
}
