#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <psapi.h>

#include <BOPAlgo_Alerts.hxx>
#include <BRepAdaptor_Surface.hxx>
#include <BRepAlgoAPI_Cut.hxx>
#include <BRepBndLib.hxx>
#include <BRepBuilderAPI_Copy.hxx>
#include <BRepBuilderAPI_MakeEdge.hxx>
#include <BRepBuilderAPI_MakeFace.hxx>
#include <BRepBuilderAPI_MakeVertex.hxx>
#include <BRepBuilderAPI_MakeWire.hxx>
#include <BRepCheck_Analyzer.hxx>
#include <BRepFilletAPI_MakeFillet.hxx>
#include <BRepGProp.hxx>
#include <BRepPrimAPI_MakeCylinder.hxx>
#include <BRepPrimAPI_MakePrism.hxx>
#include <BRepTools.hxx>
#include <Bnd_Box.hxx>
#include <GProp_GProps.hxx>
#include <Message_ProgressIndicator.hxx>
#include <Message_ProgressRange.hxx>
#include <NCollection_IndexedMap.hxx>
#include <Standard_Failure.hxx>
#include <TopExp.hxx>
#include <TopExp_Explorer.hxx>
#include <TopTools_ShapeMapHasher.hxx>
#include <TopoDS.hxx>
#include <TopoDS_Edge.hxx>
#include <TopoDS_Face.hxx>
#include <TopoDS_Vertex.hxx>
#include <gp_Ax2.hxx>
#include <gp_Cylinder.hxx>
#include <gp_Dir.hxx>
#include <gp_Pnt.hxx>
#include <gp_Vec.hxx>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <memory>
#include <numbers>
#include <stdexcept>
#include <vector>

namespace {
using Clock = std::chrono::steady_clock;
constexpr std::size_t refs = 20, holes = 150;
constexpr double depth = 80, height = 12, fillet_radius = 2;
using ShapeMap = NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher>;
using Named = std::array<std::vector<TopoDS_Shape>, refs>;
using History = std::array<std::array<std::uint32_t, 6>, refs>;
using Bounds = std::array<double, 6>;

struct Witness {
    Bounds bounds{};
    double volume = 0;
    std::array<std::uint32_t, 4> counts{};
    std::array<std::array<double, 5>, holes> bores{};
    History cut{}, fillet{};
    std::array<std::array<double, 8>, refs> members{};
};

struct Control {
    std::atomic<std::uint64_t> begin{0}, exit{0}, checks{0}, request{0}, observed{0}, alert{0};
    std::atomic<DWORD> thread{0};
};

struct Stage {
    TopoDS_Shape shape;
    Named names;
};

struct Body {
    TopoDS_Shape shape;
    Witness witness;
};

std::atomic<std::uint64_t> made{0}, dropped{0}, full_builds{0}, shared_copies{0}, deep_copies{0}, control_made{0}, control_dropped{0};

std::uint64_t now() {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now().time_since_epoch()).count();
}

class Progress final : public Message_ProgressIndicator {
public:
    explicit Progress(Control& control) : control_(control) {}
protected:
    bool UserBreak() override {
        control_.checks.fetch_add(1, std::memory_order_relaxed);
        if (!control_.request.load(std::memory_order_acquire)) return false;
        std::uint64_t empty = 0;
        control_.observed.compare_exchange_strong(empty, now());
        return true;
    }
    void Show(const Message_ProgressScope&, bool) override {}
private:
    Control& control_;
};

void checked(const TopoDS_Shape& result) {
    if (result.IsNull() || !BRepCheck_Analyzer(result).IsValid()) throw std::runtime_error("Invalid exact body");
}

Bounds bounds(const TopoDS_Shape& shape) {
    Bnd_Box box;
    BRepBndLib::AddOptimal(shape, box, false, false);
    Bounds out;
    box.Get(out[0], out[1], out[2], out[3], out[4], out[5]);
    return out;
}

std::uint32_t count(const TopoDS_Shape& shape, TopAbs_ShapeEnum type) {
    ShapeMap members;
    TopExp::MapShapes(shape, type, members);
    return static_cast<std::uint32_t>(members.Size());
}

double volume(const TopoDS_Shape& shape) {
    GProp_GProps properties;
    BRepGProp::VolumeProperties(shape, properties);
    return properties.Mass();
}

Stage extrude(double width) {
    std::array<gp_Pnt, 4> points{gp_Pnt(0, 0, 0), gp_Pnt(width, 0, 0), gp_Pnt(width, depth, 0), gp_Pnt(0, depth, 0)};
    std::array<TopoDS_Vertex, 4> vertices;
    std::array<TopoDS_Edge, 4> edges;
    BRepBuilderAPI_MakeWire wire;
    for (std::size_t i = 0; i < edges.size(); ++i) vertices[i] = BRepBuilderAPI_MakeVertex(points[i]).Vertex();
    for (std::size_t i = 0; i < edges.size(); ++i) {
        edges[i] = BRepBuilderAPI_MakeEdge(vertices[i], vertices[(i + 1) % points.size()]).Edge();
        wire.Add(edges[i]);
    }
    auto profile = BRepBuilderAPI_MakeFace(wire.Wire()).Face();
    BRepPrimAPI_MakePrism prism(profile, gp_Vec(0, 0, height));
    Stage output{prism.Shape(), {}};
    checked(output.shape);
    output.names[0] = output.names[1] = {prism.LastShape()};
    output.names[2] = {prism.FirstShape()};
    for (std::size_t i = 0; i < edges.size(); ++i) {
        output.names[3 + i] = {prism.FirstShape(edges[i])};
        output.names[7 + i] = {prism.LastShape(edges[i])};
    }
    constexpr std::array<std::size_t, 4> sides{0, 2, 3, 1}; // front, rear, left, right
    for (std::size_t i = 0; i < sides.size(); ++i) {
        output.names[11 + 2 * i] = output.names[3 + sides[i]];
        output.names[12 + 2 * i] = output.names[7 + sides[i]];
    }
    output.names[19] = output.names[11];
    return output;
}

Stage isolated(const Stage& source) {
    BRepBuilderAPI_Copy copy(source.shape, true, false);
    if (!copy.IsDone()) throw std::runtime_error("Cannot isolate input");
    Stage output{copy.Shape(), {}};
    for (std::size_t i = 0; i < refs; ++i) {
        for (const auto& reference : source.names[i]) output.names[i].push_back(copy.ModifiedShape(reference));
    }
    return output;
}

Stage follow(const Stage& input, BRepBuilderAPI_MakeShape& operation, History& evidence) {
    Stage output{operation.Shape(), {}};
    ShapeMap members;
    TopExp::MapShapes(output.shape, members);
    for (std::size_t i = 0; i < refs; ++i) {
        if (input.names[i].size() != 1) throw std::runtime_error("Unexpected reference cardinality at input");
        auto& current = input.names[i].front();
        auto modified = operation.Modified(current);
        const auto generated = static_cast<std::uint32_t>(operation.Generated(current).Size());
        const bool deleted = operation.IsDeleted(current), unchanged = members.Contains(current);
        auto& row = evidence[i];
        row[0] = static_cast<std::uint32_t>(modified.Size());
        row[1] = generated;
        row[2] = unchanged;
        row[3] = deleted;
        if (unchanged) modified.Append(current);
        for (const auto& desc : modified) {
            if (desc.ShapeType() == current.ShapeType() && members.Contains(desc)) {
                ++row[4];
                if (std::none_of(output.names[i].begin(), output.names[i].end(),
                                 [&](const auto& past) { return desc.IsSame(past); })) output.names[i].push_back(desc);
            }
        }
        row[5] = static_cast<std::uint32_t>(output.names[i].size());
    }
    return output;
}

bool cut(Stage& working, double width, double first_radius, double last_radius, Control& control, History& history) {
    const auto input = isolated(working);
    NCollection_List<TopoDS_Shape> bodies, tools;
    bodies.Append(input.shape);
    double squares = 0;
    for (std::size_t i = 0; i < holes; ++i) {
        const double radius = i == 0 ? first_radius : (i + 1 == holes ? last_radius : 1.5);
        squares += radius * radius;
        gp_Ax2 axis(gp_Pnt((i / 3 + .5) * width / 50, (i % 3 + 1) * 20., height + 1), gp_Dir(0, 0, -1));
        tools.Append(BRepPrimAPI_MakeCylinder(axis, radius, height + 2).Shape());
    }
    BRepAlgoAPI_Cut operation;
    operation.SetArguments(bodies);
    operation.SetTools(tools);
    operation.SetToFillHistory(true);
    operation.SetNonDestructive(true);
    operation.SetRunParallel(false);
    occ::handle<Message_ProgressIndicator> progress = new Progress(control);
    control.thread.store(GetCurrentThreadId(), std::memory_order_release);
    control.begin.store(now(), std::memory_order_release);
    operation.Build(progress->Start());
    control.exit.store(now(), std::memory_order_release);
    if (operation.HasError(STANDARD_TYPE(BOPAlgo_AlertUserBreak))) {
        control.alert.store(1, std::memory_order_release);
        return false;
    }
    if (!operation.IsDone() || operation.HasErrors()) throw std::runtime_error("Boolean failed");
    checked(operation.Shape());
    if (count(operation.Shape(), TopAbs_SOLID) != 1 || count(operation.Shape(), TopAbs_FACE) != holes + 6
        || std::abs(volume(operation.Shape()) - (volume(input.shape) - std::numbers::pi * height * squares)) > 1e-6)
        throw std::runtime_error("Qualified hole cut changed the expected body");
    working = follow(input, operation, history);
    if (std::any_of(working.names.begin(), working.names.end(), [](const auto& list) { return list.size() != 1; }))
        throw std::runtime_error("Qualified holes changed reference cardinality");
    return true;
}

Stage round(Stage& input, History& history) {
    auto copy = isolated(input);
    BRepFilletAPI_MakeFillet operation(copy.shape);
    operation.Add(fillet_radius, TopoDS::Edge(copy.names[14].front()));
    operation.Build();
    if (!operation.IsDone()) throw std::runtime_error("Fillet failed");
    checked(operation.Shape());
    return follow(copy, operation, history);
}

void observe(const Stage& stage, Witness& witness) {
    witness.bounds = bounds(stage.shape);
    witness.volume = volume(stage.shape);
    std::uint32_t actual = 0;
    for (TopExp_Explorer cursor(stage.shape, TopAbs_FACE); cursor.More(); cursor.Next()) {
        auto face = TopoDS::Face(cursor.Current());
        BRepAdaptor_Surface surface(face);
        if (surface.GetType() != GeomAbs_Cylinder) continue;
        auto cylinder = surface.Cylinder();
        if (std::abs(std::abs(cylinder.Axis().Direction().Z()) - 1) > 1e-10) continue;
        if (actual == holes) throw std::runtime_error("Unexpected additional vertical cylinder");
        auto point = cylinder.Location();
        auto span = bounds(face);
        witness.bores[actual++] = {point.X(), point.Y(), cylinder.Radius(), span[2], span[5]};
    }
    std::sort(witness.bores.begin(), witness.bores.end());
    witness.counts = {count(stage.shape, TopAbs_SOLID), count(stage.shape, TopAbs_FACE), actual, refs};
    for (std::size_t i = 0; i < refs; ++i) {
        if (stage.names[i].size() != 1) continue;
        const auto& member = stage.names[i].front();
        auto box = bounds(member);
        GProp_GProps properties;
        if (member.ShapeType() == TopAbs_FACE) BRepGProp::SurfaceProperties(member, properties);
        else BRepGProp::LinearProperties(member, properties);
        std::copy(box.begin(), box.end(), witness.members[i].begin());
        witness.members[i][6] = properties.Mass();
        witness.members[i][7] = static_cast<double>(member.Orientation());
    }
}

void* owned(TopoDS_Shape shape, Witness witness) {
    auto body = std::make_unique<Body>(Body{std::move(shape), std::move(witness)});
    ++made;
    return body.release();
}
} // namespace

#define E3 extern "C" __declspec(dllexport)
E3 std::uint64_t opus_e3_now() noexcept { return now(); }
E3 void* opus_e3_control() noexcept {
    try { auto* control = new Control; ++control_made; return control; }
    catch (...) { return nullptr; }
}
E3 void opus_e3_control_drop(void* pointer) noexcept {
    delete static_cast<Control*>(pointer);
    ++control_dropped;
}
E3 void opus_e3_control_state(const void* pointer, std::uint64_t* out) noexcept {
    auto& c = *static_cast<const Control*>(pointer);
    out[0] = c.begin.load(); out[1] = c.exit.load(); out[2] = c.checks.load();
    out[3] = c.request.load(); out[4] = c.observed.load(); out[5] = c.alert.load();
}
E3 void opus_e3_thread(const void* pointer, std::uint64_t* out) noexcept {
    auto& c = *static_cast<const Control*>(pointer);
    out[0] = c.thread.load(std::memory_order_acquire);
    out[1] = 0;
    if (out[0]) {
        HANDLE worker = OpenThread(THREAD_QUERY_LIMITED_INFORMATION, FALSE, static_cast<DWORD>(out[0]));
        if (worker) {
            QueryThreadCycleTime(worker, &out[1]);
            CloseHandle(worker);
        }
    }
}
E3 std::uint64_t opus_e3_cancel(void* pointer) noexcept {
    auto& c = *static_cast<Control*>(pointer);
    if (!c.begin.load() || c.exit.load() || !c.checks.load()) return 0;
    std::uint64_t empty = 0, tick = now();
    return c.request.compare_exchange_strong(empty, tick) ? tick : 0;
}
E3 std::uint32_t opus_e3_build(double width, double first, double last, void* pointer, void** output) noexcept {
    try {
        ++full_builds;
        auto model = extrude(width);
        Witness witness;
        if (!cut(model, width, first, last, *static_cast<Control*>(pointer), witness.cut)) return 1;
        model = round(model, witness.fillet);
        observe(model, witness);
        *output = owned(std::move(model.shape), witness);
        return 0;
    } catch (const Standard_Failure& error) {
        std::fprintf(stderr, "E3 OCCT audit error: %s\n", error.GetMessageString());
        return 2;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "E3 native audit error: %s\n", error.what());
        return 2;
    } catch (...) {
        std::fprintf(stderr, "E3 native audit error: unknown exception\n");
        return 2;
    }
}
E3 void opus_e3_drop(void* pointer) noexcept {
    delete static_cast<Body*>(pointer);
    ++dropped;
}
E3 void* opus_e3_copy(const void* pointer, std::uint32_t deep) noexcept {
    try {
        auto& source = *static_cast<const Body*>(pointer);
        if (deep) {
            BRepBuilderAPI_Copy copy(source.shape, true, false);
            if (!copy.IsDone() || copy.Shape().IsNull() || copy.Shape().IsPartner(source.shape)) return nullptr;
            auto* result = owned(copy.Shape(), source.witness);
            ++deep_copies;
            return result;
        }
        auto* result = owned(source.shape, source.witness);
        ++shared_copies;
        return result;
    } catch (...) { return nullptr; }
}
E3 void opus_e3_witness(const void* pointer, Witness* output) noexcept { *output = static_cast<const Body*>(pointer)->witness; }
E3 std::uint32_t opus_e3_brep(const void* pointer, const char* path) noexcept {
    try {
        std::ofstream output(std::filesystem::u8path(path), std::ios::binary);
        BRepTools::Write(static_cast<const Body*>(pointer)->shape, output, false, false, TopTools_FormatVersion_CURRENT);
        output.close();
        return output.good();
    } catch (...) { return 0; }
}
E3 void opus_e3_counts(std::uint64_t* out) noexcept {
    out[0] = made.load(); out[1] = dropped.load(); out[2] = full_builds.load();
    out[3] = shared_copies.load(); out[4] = deep_copies.load();
    out[5] = control_made.load(); out[6] = control_dropped.load();
}
E3 std::uint64_t opus_e3_private() noexcept {
    PROCESS_MEMORY_COUNTERS_EX data{};
    data.cb = sizeof(data);
    if (!K32GetProcessMemoryInfo(GetCurrentProcess(), reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&data), sizeof(data))) return 0;
    return data.PrivateUsage;
}
