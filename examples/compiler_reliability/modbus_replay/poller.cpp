#include <plc.hpp>

plc::ReadVar reader{0, plc::Link::Serial1, 1, 1,
                   plc::Object::DiscreteInputs, 17, 16, 100};
plc::Ton qualify{0, 10, 2};
bool armed = false;

void scan() {
    const bool request = plc::input(0);
    const bool fresh = plc::input_rising(0);
    const bool interrupt = plc::input(1);

    if (plc::system(13) || !request || interrupt) { armed = false; }
    else if (fresh) { armed = true; }

    const bool execute = qualify.update(armed);
    reader.update(execute, interrupt);

    plc::output(0, reader.done());
    plc::output(1, reader.busy());
    plc::output(2, reader.aborted());
    plc::output(3, reader.error());
    plc::output(4, execute);
    plc::write_word(101, reader.comm_error());
    plc::write_word(102, qualify.value());
}
