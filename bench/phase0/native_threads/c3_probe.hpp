#pragma once

#ifdef _WIN32
#include <BRep_Builder.hxx>
#include <TopLoc_Location.hxx>
#include <TopoDS_Compound.hxx>
#include <gp_Trsf.hxx>

namespace opus_c3_probe {

using opus_publication_probe::qpc;
using opus_publication_probe::memory;
using opus_publication_probe::print_memory;
using opus_scale_probe::cpu_mask;

Candidate small(std::size_t index) {
    return evaluate_candidate(index);
}

constexpr std::size_t holes = 150;
constexpr double plate_depth = 80;
constexpr double plate_height = 12;
constexpr double hole_radius = 1.5;

Stage stock(double width) {
    const std::array<gp_Pnt, 4> corners{
        gp_Pnt(0, 0, 0), gp_Pnt(width, 0, 0), gp_Pnt(width, plate_depth, 0), gp_Pnt(0, plate_depth, 0)};
    std::array<TopoDS_Vertex, 4> points;
    std::array<TopoDS_Edge, 4> edges;
    for (std::size_t i = 0; i < points.size(); ++i) {
        points[i] = BRepBuilderAPI_MakeVertex(corners[i]).Vertex();
    }
    for (std::size_t i = 0; i < points.size(); ++i) {
        edges[i] = BRepBuilderAPI_MakeEdge(points[i], points[(i + 1) % points.size()]).Edge();
    }
    BRepBuilderAPI_MakeWire wire;
    for (const auto& edge : edges) {
        wire.Add(edge);
    }
    auto profile = BRepBuilderAPI_MakeFace(wire.Wire()).Face();
    BRepPrimAPI_MakePrism prism(profile, gp_Vec(0, 0, plate_height));
    return {checked(prism), {prism.LastShape(), prism.FirstShape(edges.front())}};
}

Stage drill(const Stage& source, double width) {
    auto copied = isolate(source);
    NCollection_List<TopoDS_Shape> bodies, cutters;
    bodies.Append(copied.shape);
    for (std::size_t i = 0; i < holes; ++i) {
        double x = (i / 3 + 0.5) * width / 50;
        double y = 20 * (1 + i % 3);
        auto axis = gp_Ax2(gp_Pnt(x, y, plate_height + 1), gp_Dir(0, 0, -1));
        cutters.Append(BRepPrimAPI_MakeCylinder(axis, hole_radius, plate_height + 2).Shape());
    }
    BRepAlgoAPI_Cut cut;
    cut.SetArguments(bodies);
    cut.SetTools(cutters);
    cut.SetToFillHistory(true);
    cut.SetNonDestructive(true);
    cut.SetRunParallel(false);
    cut.Build();
    return forward(copied, cut, nullptr);
}

void verify_holes(const TopoDS_Shape& shape, double width) {
    std::array<bool, holes> located{};
    for (TopExp_Explorer explorer(shape, TopAbs_FACE); explorer.More(); explorer.Next()) {
        BRepAdaptor_Surface surface(TopoDS::Face(explorer.Current()));
        if (surface.GetType() != GeomAbs_Cylinder) {
            continue;
        }
        auto cylinder = surface.Cylinder();
        auto position = cylinder.Location();
        auto box = bounds(explorer.Current());
        auto column = static_cast<int>(std::llround(position.X() * 50 / width - 0.5));
        auto row = static_cast<int>(std::llround(position.Y() / 20) - 1);
        if (column < 0 || column >= 50 || row < 0 || row >= 3 || located[column * 3 + row]
            || std::abs(position.X() - (column + 0.5) * width / 50) > 1e-8
            || std::abs(position.Y() - 20 * (1 + row)) > 1e-8
            || std::abs(cylinder.Radius() - hole_radius) > 1e-9
            || std::abs(std::abs(cylinder.Axis().Direction().Z()) - 1) > 1e-12
            || std::abs(box[2]) > 1e-8 || std::abs(box[5] - plate_height) > 1e-8) {
            throw std::runtime_error("The 150-hole plate differs from the analytical layout");
        }
        located[column * 3 + row] = true;
    }
    if (std::find(located.begin(), located.end(), false) != located.end()) {
        throw std::runtime_error("The 150-hole plate is missing an analytical through hole");
    }
}

TopoDS_Shape compound(const TopoDS_Shape& base, std::size_t copies) {
    TopoDS_Compound shape;
    BRep_Builder builder;
    builder.MakeCompound(shape);
    builder.Add(shape, base);
    for (std::size_t index = 1; index < copies; ++index) {
        BRepBuilderAPI_Copy copy(base, true, false);
        if (!copy.IsDone() || copy.Shape().IsNull()) {
            throw std::runtime_error("A compound fixture copy did not finish");
        }
        gp_Trsf placement;
        placement.SetTranslation(gp_Vec(0, static_cast<double>(100 * index), 0));
        builder.Add(shape, copy.Shape().Moved(TopLoc_Location(placement)));
    }
    return shape;
}

template <typename ValidateFinal>
Witness validated_measure(const Stage& stage, double width, std::size_t pieces, ValidateFinal&& validate_final) {
    GProp_GProps volume, area, face, edge;
    BRepGProp::VolumeProperties(stage.shape, volume);
    BRepGProp::SurfaceProperties(stage.shape, area);
    BRepGProp::SurfaceProperties(stage.references[0], face);
    BRepGProp::LinearProperties(stage.references[1], edge);
    auto expected = pieces * plate_height * (width * plate_depth - holes * std::numbers::pi * hole_radius * hole_radius);
    auto count = [&](auto kind) {
        opus_publication_probe::StageTopology shapes;
        TopExp::MapShapes(stage.shape, kind, shapes);
        return static_cast<std::size_t>(shapes.Size());
    };
    std::array counts{count(TopAbs_SOLID), count(TopAbs_FACE), count(TopAbs_EDGE)};
    if (counts[0] != pieces || counts[1] != pieces * (6 + holes)
        || std::abs(volume.Mass() - expected) > 1e-5 || !validate_final(stage.shape)) {
        throw std::runtime_error("The drilled body or compound did not pass the analytic solid/volume oracle");
    }
    return diagnostic_measure({bounds(stage.shape), xyz(volume.CentreOfMass()), counts, volume.Mass(), area.Mass(),
                               {{{bounds(stage.references[0]), xyz(face.CentreOfMass()), face.Mass()},
                                 {bounds(stage.references[1]), xyz(edge.CentreOfMass()), edge.Mass()}}}});
}

Stage drilled_stage(double width, std::size_t copies) {
    auto stage = drill(stock(width), width);
    verify_holes(stage.shape, width);
    if (copies != 1) {
        stage.shape = compound(stage.shape, copies);
    }
    return stage;
}

Candidate build_drilled(std::size_t index, std::size_t copies) {
    auto width = static_cast<double>(1200 + 2 * index);
    auto stage = drilled_stage(width, copies);
    Candidate candidate{};
    auto witness = validated_measure(stage, width, copies, [](const auto& shape) {
        return BRepCheck_Analyzer(shape).IsValid();
    });
    static_cast<Body&>(candidate) = {stage.shape, witness, stage.history, {}};
    candidate.stages.back().stage = std::move(stage);
    candidate.recomputed_count = copies == 1 ? 2 : 3;
    return candidate;
}

Candidate plate150(std::size_t index) {
    return build_drilled(index, 1);
}

Candidate compound150(std::size_t index) {
    return build_drilled(index, 8);
}

opus_scale_probe::CandidateBuilder builder() {
    const auto* name = std::getenv("OPUS_C3_FIXTURE");
    const std::string_view fixture = name ? name : "";
    if (fixture == "small") return small;
    if (fixture == "plate150") return plate150;
    if (fixture == "compound") return compound150;
    throw std::runtime_error("Choose OPUS_C3_FIXTURE=small, plate150 or compound");
}

constexpr std::array<std::size_t, 8> sizes{
    sizeof(TopoDS_Shape), 64, 96, 128, 256, 512, 1024, 4096};
constexpr std::size_t loops = 24'576;
constexpr std::size_t live_blocks = 256;
constexpr std::size_t probe_bytes = 4 * 1024 * 1024;
constexpr std::size_t page_bytes = 4096;

enum class MemoryAction { allocator, touch, fault_only, commit };

struct Pages {
    std::array<void*, body_count> regions{};

    explicit Pages(MemoryAction action) {
        bool precommit = action != MemoryAction::commit;
        try {
            for (auto& region : regions) {
                region = VirtualAlloc(nullptr, probe_bytes, MEM_RESERVE | (precommit ? MEM_COMMIT : 0), PAGE_READWRITE);
                if (!region) throw std::runtime_error("Windows VM control reservation failed");
                if (action == MemoryAction::touch) {
                    auto* bytes = static_cast<volatile unsigned char*>(region);
                    for (std::size_t offset = 0; offset < probe_bytes; offset += page_bytes) bytes[offset] = 0;
                }
            }
        } catch (...) {
            release();
            throw;
        }
    }

    ~Pages() { release(); }

    void release() {
        for (auto* region : regions) {
            if (region) VirtualFree(region, 0, MEM_RELEASE);
        }
    }
};

struct AllocatorWork {
    const std::vector<std::size_t>& cores;
    std::vector<opus_scale_probe::Lane> lanes;
    std::array<std::exception_ptr, body_count> failures{};
    std::array<std::uint64_t, body_count> checksums{};
    MemoryAction action;
    const Pages* pages;

    void run_lane(std::size_t lane) {
        try {
            auto core = cores[lane];
            if (!SetThreadAffinityMask(GetCurrentThread(), cpu_mask(core)) || GetCurrentProcessorNumber() != core) {
                throw std::runtime_error("The allocator control did not get its lane's physical core");
            }
            auto cycles_begin = opus_pool_probe::thread_cycles();
            auto begin = qpc();
            for (std::size_t job = lane; job < body_count; job += cores.size()) {
                checksums[job] = action == MemoryAction::allocator ? allocate(job) : touch(job);
            }
            lanes[lane] = {begin, qpc(), opus_pool_probe::thread_cycles() - cycles_begin, core};
        } catch (...) {
            failures[lane] = std::current_exception();
        }
    }

    static std::uint64_t allocate(std::size_t job) {
        std::array<void*, live_blocks> ring{};
        std::uint64_t checksum = 0;
        try {
            for (std::size_t step = 0; step < loops; ++step) {
                auto& slot = ring[step % ring.size()];
                if (slot) {
                    Standard::Free(slot);
                    slot = nullptr;
                }
                auto* storage = static_cast<volatile unsigned char*>(Standard::Allocate(sizes[(step + job) % sizes.size()]));
                slot = const_cast<unsigned char*>(storage);
                storage[0] = static_cast<unsigned char>(step + job);
                checksum += storage[0];
            }
        } catch (...) {
            for (auto* item : ring) if (item) Standard::Free(item);
            throw;
        }
        for (auto* item : ring) if (item) Standard::Free(item);
        return checksum;
    }

    std::uint64_t touch(std::size_t job) {
        auto* region = pages->regions[job];
        if (action == MemoryAction::commit && !VirtualAlloc(region, probe_bytes, MEM_COMMIT, PAGE_READWRITE)) {
            throw std::runtime_error("Windows VM control commit failed");
        }
        auto* bytes = static_cast<volatile unsigned char*>(region);
        std::uint64_t result = 0;
        for (std::size_t offset = 0; offset < probe_bytes; offset += page_bytes) {
            bytes[offset] = static_cast<unsigned char>((offset / page_bytes + job) & 255);
            result += bytes[offset];
        }
        return result;
    }
};

int allocator_driver(int argc, char** argv) {
    if (argc != 2 + body_count) {
        throw std::runtime_error("Use --c3-allocator eight logical CPU IDs");
    }
    SYSTEM_INFO system_info{};
    GetSystemInfo(&system_info);
    if (system_info.dwPageSize != page_bytes) {
        throw std::runtime_error("The controlled virtual memory workload requires 4 KiB OS pages");
    }
    std::vector<std::size_t> cores;
    for (std::size_t i = 0; i < body_count; ++i) cores.push_back(std::stoul(argv[2 + i]));
    std::vector<std::size_t> first{cores.front()};
    opus_pool_probe::PersistentPoolFor<AllocatorWork> serial(1);
    opus_pool_probe::PersistentPoolFor<AllocatorWork> parallel(cores.size());
    opus_publication_probe::ready({});
    std::string command;
    while (std::getline(std::cin, command) && command != "stop") {
        std::istringstream input(command);
        std::string name;
        std::size_t workers;
        if (!(input >> name >> workers) || (workers != 1 && workers != 8)) {
            throw std::runtime_error("Choose an allocator control and one or eight workers");
        }
        MemoryAction action;
        if (name == "warm") action = MemoryAction::allocator;
        else if (name == "touch") action = MemoryAction::touch;
        else if (name == "fault_only") action = MemoryAction::fault_only;
        else if (name == "commit") action = MemoryAction::commit;
        else throw std::runtime_error("Unknown allocator control");
        std::optional<Pages> pages;
        if (action != MemoryAction::allocator) pages.emplace(action);
        auto& eligible = workers == 1 ? first : cores;
        AllocatorWork work{eligible, std::vector<opus_scale_probe::Lane>(workers), {}, {}, action, pages ? &*pages : nullptr};
        auto& pool = workers == 1 ? serial : parallel;
        if (action == MemoryAction::allocator) pool.execute(work);
        auto before = memory();
        auto ticks = qpc();
        pool.execute(work);
        auto finished = qpc();
        auto after = memory();
        for (const auto& error : work.failures) if (error) std::rethrow_exception(error);
        std::cout << "{\"action\":" << std::quoted(name) << ",\"workers\":" << workers
                  << ",\"offer\":" << ticks << ",\"end\":" << finished
                  << ",\"allocations\":" << (action == MemoryAction::allocator ? loops * body_count : 0)
                  << ",\"virtual_commit_calls\":" << (action == MemoryAction::commit ? body_count : 0)
                  << ",\"page_touches\":" << (action == MemoryAction::allocator ? 0 : probe_bytes / page_bytes * body_count)
                  << ",\"checksums\":";
        json_list(work.checksums);
        std::cout << ",\"sizes\":";
        json_list(sizes);
        std::cout << ",\"lanes\":[";
        for (std::size_t i = 0; i < work.lanes.size(); ++i) {
            const auto& lane = work.lanes[i];
            std::cout << (i ? "," : "") << "{\"core\":" << lane.cpu << ",\"start\":" << lane.begin
                      << ",\"end\":" << lane.end << ",\"thread_cycles\":" << lane.cycles << '}';
        }
        std::cout << "],\"memory_before\":";
        print_memory(before);
        std::cout << ",\"memory_after\":";
        print_memory(after);
        std::cout << '}' << std::endl;
    }
    return 0;
}

} // namespace opus_c3_probe
#endif
