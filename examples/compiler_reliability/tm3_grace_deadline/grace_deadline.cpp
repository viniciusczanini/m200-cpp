#include <plc.hpp>

plc::Ton confirmation{0, 10, 2};
plc::Tof permit_grace{1, 10, 3};

void scan() {
    const bool start = plc::input(0);
    const bool permit = plc::input(1);
    const bool feedback = plc::input(2);
    const bool fresh_start = plc::input_rising(0);
    const bool acknowledge = plc::input_rising(3);
    bool pending = plc::read_m(80);
    bool blocked = plc::read_m(81);

    if (fresh_start && permit && !blocked) { pending = true; }
    const bool ready = confirmation.update(pending && feedback);
    const bool within_grace = permit_grace.update(permit);

    // Expiry rejects confirmation on the same scan, including the first RUN.
    if (pending && !within_grace) {
        pending = false;
        blocked = true;
    } else if (acknowledge && !start && !feedback && permit) {
        blocked = false;
    }
    if (pending && ready && !blocked) {
        plc::write_output_bits_i16(16, 16, -32767);
        pending = false;
    } else {
        plc::write_output_bits_i16(16, 16, 0);
    }

    plc::write_m(80, pending);
    plc::write_m(81, blocked);
    plc::output(0, plc::output_state(16));
    plc::output(1, plc::output_state(31));
    plc::output(2, ready);
    plc::output(3, within_grace);
    plc::output(4, blocked);
    plc::output(5, pending);
    plc::output(6, plc::system(13));
    plc::write_word(70, confirmation.value());
    plc::write_word(71, permit_grace.value());
}
