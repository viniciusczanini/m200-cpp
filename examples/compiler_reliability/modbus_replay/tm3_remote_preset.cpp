#include <plc.hpp>

plc::ReadVar settings{0, plc::Link::Serial1, 1, 1,
                     plc::Object::HoldingWords, 17, 2, 100};
plc::Ton qualification{0, 10, 2, false, true};
bool configured = false;

void scan() {
    const bool was_ready = qualification.done();
    const bool was_done = settings.done();
    settings.update(plc::input(0), false);
    const bool received = settings.done() && !was_done;

    // A new preset and image arrive together. Restart qualification even
    // when the old timer has just completed and the input remains enabled.
    if (received) {
        qualification.set_preset(plc::read_word(100));
        qualification.execute(false);
        configured = true;
    }
    const bool ready = qualification.update(plc::input(1));
    if (configured && ready) {
        plc::write_output_bits_i16(16, 16, plc::read_word(101));
    } else {
        plc::write_output_bits_i16(16, 16, 0);
    }

    plc::output(0, plc::output_state(16));
    plc::output(1, plc::output_state(31));
    plc::output(2, was_ready);
    plc::output(3, ready);
    plc::output(4, settings.busy());
    plc::output(5, settings.done());
    plc::output(6, received);
    plc::write_word(102, qualification.preset());
    plc::write_word(103, qualification.value());
}
