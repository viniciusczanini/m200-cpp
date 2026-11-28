#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
plc::Ton qualify{0, 10, 2};

void scan() {
    const bool eligible = qualify.update(plc::input(0));
    reader.update(eligible, false);

    const bool warm = plc::system(1);
    if (warm || reader.error()) {
        plc::write_output_bits_i16(16, 16, 0);
    } else if (reader.done()) {
        plc::write_output_bits_i16(16, 16, plc::read_word(100));
    }
    plc::output(0, plc::output_state(16));
    plc::output(1, warm);
    plc::output(15, reader.busy());
    plc::write_word(102, qualify.value());
}
