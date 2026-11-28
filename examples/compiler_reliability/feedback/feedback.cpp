#include <plc.hpp>

plc::Ton confirm_high{0, 10, 2};
plc::Ton confirm_low{1, 10, 2};
plc::Ton discrepancy{2, 10, 5};
bool command = false;
bool stable_feedback = false;
bool fault = false;

void scan() {
    const bool start_edge = plc::input_rising(0);
    const bool stop = plc::input(1);
    const bool ack = plc::input(2);
    const bool ack_edge = plc::input_rising(2);
    const bool raw_feedback = plc::input(3);

    const bool confirmed_high = confirm_high.update(raw_feedback);
    const bool confirmed_low = confirm_low.update(!raw_feedback);
    if (confirmed_high) { stable_feedback = true; }
    if (confirmed_low) { stable_feedback = false; }

    if (stop) { command = false; }
    if (start_edge && !command && !stop && !ack && !fault && !raw_feedback && !stable_feedback) {
        command = true;
        plc::write_word(74, plc::add_i16(plc::read_word(74), 1));
    }

    const bool expired = discrepancy.update(command != stable_feedback);
    if (expired) {
        if (!fault) {
            plc::write_word(73, plc::add_i16(plc::read_word(73), 1));
        }
        command = false;
        fault = true;
    } else if (ack_edge && !command && !raw_feedback && !stable_feedback) {
        fault = false;
    }

    plc::output(0, command);
    plc::output(1, stable_feedback);
    plc::output(2, fault);
    plc::output(3, expired);
    plc::write_word(70, confirm_high.value());
    plc::write_word(71, confirm_low.value());
    plc::write_word(72, discrepancy.value());
}
