#include "opus_spike.h"

#include <BRepCheck_Analyzer.hxx>
#include <BRepTools.hxx>
#include <BRep_Builder.hxx>
#include <TopoDS_Shape.hxx>

#include <sstream>
#include <string>

extern "C" __declspec(dllexport) uint32_t opus_cpp_gate_v1(
    const uint8_t* before, size_t before_size, const uint8_t* after, size_t after_size) noexcept {
    return opus_spike_gate_v1(before, before_size, after, after_size);
}

extern "C" __declspec(dllexport) uint32_t opus_cpp_verify_brep_v1(const uint8_t* data, size_t size) noexcept {
    if (!data || size == 0) return 0;
    try {
        std::string bytes(reinterpret_cast<const char*>(data), size);
        std::istringstream input(bytes);
        TopoDS_Shape body;
        BRepTools::Read(body, input, BRep_Builder());
        if (body.IsNull() || !BRepCheck_Analyzer(body).IsValid()) return 0;
        std::ostringstream output;
        BRepTools::Write(body, output, false, false, TopTools_FormatVersion_CURRENT);
        return output.str() == bytes ? 3 : 1;
    } catch (...) {
        return 0;
    }
}
