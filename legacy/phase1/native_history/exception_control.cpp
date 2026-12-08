#include <pybind11/pybind11.h>

#include <stdexcept>

namespace py = pybind11;

// Test-only intervention on the translator that this DLL added when imported.
py::tuple place_translator(bool first) {
    auto& translators = py::detail::get_internals().registered_exception_translators;
    const auto own = &py::detail::translate_local_exception;
    auto last = translators.before_begin();
    auto predecessor = last;
    std::size_t count = 0;
    std::size_t matches = 0;
    for (auto item = translators.begin(); item != translators.end(); ++item) {
        if (*item == own) {
            predecessor = last;
            ++matches;
        }
        last = item;
        ++count;
    }
    if (matches != 1 || count < 2) {
        throw std::runtime_error("Expected a single new translator in a shared registry");
    }
    auto target = first ? translators.before_begin() : last;
    translators.splice_after(target, translators, predecessor);
    return py::make_tuple(count, first ? 0 : count - 1);
}

PYBIND11_MODULE(_opus_pybind_exception_probe, module) {
    module.def("place_translator", &place_translator);
}
