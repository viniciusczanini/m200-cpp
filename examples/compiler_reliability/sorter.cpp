#include <plc.hpp>

plc::Ton arrival_deadline{0, 1000, 3};

void scan() {
    const bool start = plc::input_rising(0);
    const bool arrived = plc::input(1);
    const bool stop = plc::input(2);
    const bool reset = plc::input(3);
    plc::i16 state = plc::read_word(40);

    if (reset) {
        state = 0;
        plc::write_word(41, 0);
        plc::write_word(42, 0);
        plc::write_word(43, 0);
    } else if (stop) {
        if (state == 1) { state = 0; }
    } else if (start && (state == 0 || state == 3)) {
        state = 1;
        plc::write_word(41, plc::add_i16(plc::read_word(41), 1));
    }

    const bool expired = arrival_deadline.update(state == 1);
    if (state == 1) {
        // An arrival sampled on the deadline completes the cycle.
        if (arrived) {
            state = 3;
            plc::write_word(42, plc::add_i16(plc::read_word(42), 1));
        } else if (expired) {
            state = 2;
            plc::write_word(43, plc::add_i16(plc::read_word(43), 1));
        }
    }

    plc::write_word(40, state);
    plc::write_word(44, arrival_deadline.value());
    plc::output(0, state == 1);
    plc::output(1, state == 3);
    plc::output(2, state == 2);
    plc::output(3, expired);
}
