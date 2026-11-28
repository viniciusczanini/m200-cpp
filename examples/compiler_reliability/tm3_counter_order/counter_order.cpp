#include <plc.hpp>

plc::Counter steps{0, 2};

void scan() {
    const bool first_scan = plc::system(13);
    steps.reset(first_scan);
    steps.count_up(plc::input(0));
    const bool done_after_up = steps.done();
    plc::write_word(70, steps.value());

    steps.count_down(plc::input(1));
    const bool done_after_down = steps.done();
    plc::write_word(71, steps.value());

    // An increment can reach the preset before a simultaneous decrement.
    // Only the result after both count instructions controls the expansion.
    if (done_after_down) {
        plc::write_output_bits_i16(16, 16, -32767);
    } else {
        plc::write_output_bits_i16(16, 16, 0);
    }
    plc::output(0, done_after_up);
    plc::output(1, done_after_down);
    plc::output(2, first_scan);
    plc::output(3, plc::output_state(16));
    plc::output(4, plc::output_state(31));
}
