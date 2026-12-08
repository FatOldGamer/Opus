#include <pybind11/pybind11.h>

#include <exception>
#include <utility>

namespace py = pybind11;

// Model a late native plugin with its own exception types. No sleeps or time
// checks are used. Mismatched exceptions traverse these real translators.
template <std::size_t Index>
struct LateError : std::exception {};

template <std::size_t Index>
void translate_late(std::exception_ptr error) {
    try {
        std::rethrow_exception(error);
    } catch (const LateError<Index> &) {
        PyErr_Format(PyExc_ValueError, "Late native plugin exception %zu", Index);
    }
}

template <std::size_t... Indices>
void install_translators(std::index_sequence<Indices...>) {
    (py::register_exception_translator(&translate_late<Indices>), ...);
}

PYBIND11_MODULE(_opus_occt_iterator_late_b7, module) {
    install_translators(std::make_index_sequence<48>{});
    module.def("raise_own_error", [] { throw LateError<0>{}; });
}
