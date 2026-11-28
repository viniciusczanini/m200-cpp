#include <plc.hpp>

plc::Ton qualify{0, 10, 3};

void scan() {
    const bool start = plc::input(0);
    const bool fault = plc::input(1);
    bool pending = plc::read_word(80) != 0;
    bool blocked = plc::read_word(81) != 0;

    if (plc::input_rising(0) && !blocked && !fault && !qualify.done()) { pending = true; }
    const bool ready = qualify.update(pending);
    if (fault) {
        blocked = true;
        pending = false;
    } else if (plc::input_rising(2) && !start) {
        blocked = false;
    }
    if (ready) { pending = false; }

    if (ready && !blocked) { plc::write_output_bits_i16(16, 16, -32767); }
    else { plc::write_output_bits_i16(16, 16, 0); }
    plc::output(0, blocked);
    plc::output(15, ready);
    plc::write_word(70, qualify.value());
    if (pending) { plc::write_word(80, 1); }
    else { plc::write_word(80, 0); }
    if (blocked) { plc::write_word(81, 1); }
    else { plc::write_word(81, 0); }
}
