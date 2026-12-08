#ifdef OPUS_PYBIND_IMPORT_CONTROL
#include <pybind11/pybind11.h>

PYBIND11_MODULE(_opus_pybind_import_probe, module) {}
#else
#include <Python.h>

PyMODINIT_FUNC PyInit__opus_capi_import_probe() {
    static PyModuleDef module{PyModuleDef_HEAD_INIT, "_opus_capi_import_probe", nullptr, -1, nullptr};
    return PyModule_Create(&module);
}
#endif
