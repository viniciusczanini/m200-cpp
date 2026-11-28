#include <plc.hpp>

plc::Tof delay{0, 10, 5, true, true};

void scan() {
    if (plc::input(1)) { delay.set_preset(7); }
    if (plc::input(2)) { delay.execute(plc::input(0)); }
    if (plc::input(3)) { plc::write_word(70, delay.preset()); }
    plc::write_word(71, delay.value());
    plc::output(0, delay.done());
}
