#include <plc.hpp>

plc::Tof delay{0, 10, 3};

void scan() {
    if (plc::input(4)) { delay.set_preset(3); }
    if (plc::input(2)) { delay.execute(plc::input(0)); }
    plc::write_word(70, delay.value());
    plc::output(0, delay.done());
}
