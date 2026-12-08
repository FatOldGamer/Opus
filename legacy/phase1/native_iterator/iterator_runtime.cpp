#include <pybind11/pybind11.h>

#include <exception>
#include <stdexcept>

namespace py = pybind11;

namespace {

void translate_stop_iteration(std::exception_ptr error) {
    try {
        std::rethrow_exception(error);
    } catch (const py::stop_iteration &stop) {
        stop.set_error();
    }
}

bool restore() {
    auto &translators = py::detail::get_internals().registered_exception_translators;
    auto predecessor = translators.before_begin();
    for (auto item = translators.begin(); item != translators.end(); ++item, ++predecessor) {
        if (*item != &translate_stop_iteration) {
            continue;
        }
        if (item == translators.begin()) {
            return false;
        }
        translators.splice_after(translators.before_begin(), translators, predecessor);
        return true;
    }
    throw std::runtime_error("The Opus StopIteration translator is absent from the shared registry");
}

} // namespace

PYBIND11_MODULE(_opus_occt_iterator_runtime, module) {
    py::register_exception_translator(&translate_stop_iteration);
    module.def("restore", &restore);
}
