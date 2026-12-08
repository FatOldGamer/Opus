#include <BRepBndLib.hxx>
#include <BRepCheck_Analyzer.hxx>
#include <BRepGProp.hxx>
#include <BRepPrimAPI_MakeBox.hxx>
#include <Bnd_Box.hxx>
#include <GProp_GProps.hxx>
#include <NCollection_IndexedMap.hxx>
#include <TopExp.hxx>
#include <TopTools_ShapeMapHasher.hxx>
#include <TopoDS_Shape.hxx>

#include <atomic>
#include <cstdint>

struct Witness {
    double bounds[6];
    double volume;
    std::uint32_t topology[3];
};

namespace {
std::atomic<std::uint64_t> created{0}, destroyed{0}, live{0};

std::uint32_t count(const TopoDS_Shape& shape, TopAbs_ShapeEnum type) {
    NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher> members;
    TopExp::MapShapes(shape, type, members);
    return static_cast<std::uint32_t>(members.Size());
}
} // namespace

extern "C" __declspec(dllexport) void* opus_shape_create(std::uint32_t x, std::uint32_t y, std::uint32_t z) noexcept {
    try {
        BRepPrimAPI_MakeBox build(x, y, z);
        const auto shape = build.Shape();
        if (!build.IsDone() || shape.IsNull() || !BRepCheck_Analyzer(shape).IsValid()) return nullptr;
        auto* body = new TopoDS_Shape(shape);
        ++created;
        ++live;
        return body;
    } catch (...) {
        return nullptr;
    }
}

extern "C" __declspec(dllexport) std::uint32_t opus_shape_witness(const void* body, Witness* result) noexcept {
    if (!body || !result) return 0;
    try {
        const auto& shape = *static_cast<const TopoDS_Shape*>(body);
        Bnd_Box bounds;
        BRepBndLib::AddOptimal(shape, bounds, false, false);
        bounds.Get(result->bounds[0], result->bounds[1], result->bounds[2],
                   result->bounds[3], result->bounds[4], result->bounds[5]);
        GProp_GProps properties;
        BRepGProp::VolumeProperties(shape, properties);
        result->volume = properties.Mass();
        result->topology[0] = count(shape, TopAbs_SOLID);
        result->topology[1] = count(shape, TopAbs_FACE);
        result->topology[2] = count(shape, TopAbs_EDGE);
        return 1;
    } catch (...) {
        return 0;
    }
}

extern "C" __declspec(dllexport) void opus_shape_drop(void* body) noexcept {
    if (!body) return;
    delete static_cast<TopoDS_Shape*>(body);
    ++destroyed;
    --live;
}

extern "C" __declspec(dllexport) void opus_shape_counts(std::uint64_t* out) noexcept {
    out[0] = created.load();
    out[1] = destroyed.load();
    out[2] = live.load();
}
