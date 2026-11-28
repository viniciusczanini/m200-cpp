#include <plc.hpp>

// %MW101 is both the second received word and the first transmitted word.
plc::WriteReadVar exchange{0, plc::Link::Serial1, 1, 1,
                          17, 2, 101, 41, 2, 100};

void scan() {
    if (plc::input(1)) {
        plc::write_word(101, -21846);
        plc::write_word(102, 4660);
    }
    exchange.update(plc::input(0), false);

    const bool retained_return = plc::system(1);
    if (retained_return || exchange.error()) {
        plc::write_output_bits_i16(16, 16, 0);
    } else if (exchange.done()) {
        plc::write_output_bits_i16(16, 16, plc::read_word(100));
    }

    plc::output(0, plc::output_state(16));
    plc::output(1, plc::output_state(31));
    plc::output(2, retained_return);
    plc::output(3, exchange.busy());
    plc::output(4, exchange.done());
    plc::output(5, exchange.error());
    plc::write_word(103, exchange.comm_error());
}
