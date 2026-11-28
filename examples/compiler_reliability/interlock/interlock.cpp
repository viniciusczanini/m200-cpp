#include <plc.hpp>

plc::Ton dead_time{0, 1000, 4};

void scan() {
    const bool request_a = plc::input(0);
    const bool request_b = plc::input(1);
    const bool permission = plc::input(2);
    const bool rise_a = plc::input_rising(0);
    const bool rise_b = plc::input_rising(1);
    const bool conflict = request_a && request_b;

    const plc::i16 previous = plc::read_word(50);
    plc::i16 phase = previous;
    bool armed = plc::read_word(51) == 1;
    if (!permission || conflict) {
        armed = false;
    } else if (!request_a && !request_b) {
        armed = true;
    }

    if (previous == 1 && (!permission || !request_a || request_b)) {
        phase = 3;
    }
    if (previous == 2 && (!permission || !request_b || request_a)) {
        phase = 3;
    }

    // Starting from the previous phase ensures a false timer update before
    // a second dead-time interval, even if a direction ran for only one scan.
    const bool expired = dead_time.update(previous == 3);
    if (expired) { phase = 0; }

    if (previous == 0 && armed && permission && !conflict) {
        if (rise_a) { phase = 1; }
        if (rise_b) { phase = 2; }
        if (rise_a || rise_b) {
            armed = false;
            plc::write_word(53, plc::add_i16(plc::read_word(53), 1));
        }
    }

    plc::write_word(50, phase);
    if (armed) { plc::write_word(51, 1); }
    else { plc::write_word(51, 0); }
    plc::write_word(52, dead_time.value());
    plc::output(0, phase == 1);
    plc::output(1, phase == 2);
    plc::output(2, phase == 3);
    plc::output(3, armed);
    plc::output(4, conflict);
    plc::output(5, expired);
}
