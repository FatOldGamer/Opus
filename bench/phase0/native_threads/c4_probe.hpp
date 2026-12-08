#pragma once

#ifdef _WIN32
#include <bcrypt.h>
#include <BRep_Tool.hxx>
#include <Geom_Curve.hxx>
#include <TopoDS_Iterator.hxx>

namespace opus_c4_probe {

using opus_publication_probe::qpc;
using opus_publication_probe::cpu_mask;
using opus_publication_probe::print_lanes;
using opus_publication_probe::ready;

constexpr std::string_view validation_policy = "occt-8.0.1-final-brepcheck-geom-serial-v1";
constexpr std::size_t topology_jobs = 56;

std::string hash_bytes(const std::string& data) {
    std::array<unsigned char, 32> digest{};
    if (data.size() > std::numeric_limits<ULONG>::max()
        || BCryptHash(BCRYPT_SHA256_ALG_HANDLE, nullptr, 0,
                      reinterpret_cast<PUCHAR>(const_cast<char*>(data.data())), static_cast<ULONG>(data.size()),
                      digest.data(), static_cast<ULONG>(digest.size())) != 0) {
        throw std::runtime_error("Failed to hash validated native B-rep");
    }
    std::ostringstream result;
    result << std::hex << std::setfill('0');
    for (auto byte : digest) result << std::setw(2) << static_cast<int>(byte);
    return result.str();
}

int worker(int argc, char** argv) {
    if (argc != 5 || _setmode(_fileno(stdout), _O_BINARY) < 0) {
        throw std::runtime_error("Use --c4-worker event logical-CPU generation");
    }
    auto cpu = std::stoul(argv[3]);
    auto generation = std::stoull(argv[4]);
    if (!SetProcessAffinityMask(GetCurrentProcess(), cpu_mask(cpu))) {
        throw std::runtime_error("Could not pin the publication worker");
    }
    auto build = opus_c3_probe::builder();
    if (build != opus_c3_probe::plate150 && build != opus_c3_probe::compound150) {
        throw std::runtime_error("C4 needs a candidate route with full final BRepCheck in its builder");
    }
    opus_scale_probe::StartGate gate(argv[2]);
    ready({});
    std::string command;
    while (std::getline(std::cin, command) && command != "stop") {
        std::istringstream input(command);
        auto index = opus_scale_probe::read_width(input);
        std::uint64_t request;
        if (!(input >> request)) throw std::runtime_error("A publication needs an exact request ID");
        opus_scale_probe::Work work({index}, {cpu}, false, build);
        std::cout << "{\"waiting\":true}" << std::endl;
        gate.wait();
        auto cycles_start = process_cycles();
        work.run_lane(0);
        auto compute_cycles = process_cycles() - cycles_start;
        opus_publication_probe::ensure_worker_succeeded(work);
        auto encode_started = qpc();
        // The builder has checked the final shape with geometric controls on. Its
        // private OCCT shape does not leave this command until serialization.
        const auto& candidate = work.jobs[index].candidate;
        opus_publication_probe::StageTopology shapes;
        TopExp::MapShapes(candidate.shape, shapes);
        opus_publication_probe::MemberBindings bindings{};
        const auto& members = candidate.stages.back().stage.references;
        for (std::size_t i = 0; i < members.size(); ++i) {
            bindings[i] = {shapes.FindIndex(members[i]), static_cast<int>(members[i].Orientation())};
            if (bindings[i].first <= 0) throw std::runtime_error("Missing named member in the validated candidate");
        }
        auto bytes = brep(candidate.shape);
        auto encoded = qpc();
        auto digest = hash_bytes(bytes);
        auto attested = qpc();
        std::cout << "{\"bytes\":" << bytes.size() << ",\"width\":" << index + 41 << ",\"request\":" << request
                  << ",\"generation\":" << generation << ",\"pid\":" << GetCurrentProcessId()
                  << ",\"validation_policy\":" << std::quoted(std::string(validation_policy)) << ",\"validated\":true"
                  << ",\"sha256\":" << std::quoted(digest) << ",\"encode_started\":" << encode_started
                  << ",\"encoded\":" << encoded << ",\"attested\":" << attested << ",\"process_cycles\":" << compute_cycles
                  << ",\"lanes\":";
        print_lanes(work);
        std::cout << ",\"bindings\":[[" << bindings[0].first << ',' << bindings[0].second << "],["
                  << bindings[1].first << ',' << bindings[1].second << "]],\"witness\":";
        json_witness(candidate, index + 41);
        std::cout << "}\n";
        std::cout.write(bytes.data(), bytes.size());
        std::cout.flush();
    }
    return 0;
}

constexpr std::array<const char*, 7> damages{
    "open_shell", "reversed_face", "open_wire", "same_parameter_off", "same_range_off", "missing_pcurve", "shifted_3d_curve"};

TopoDS_Shape first_child(const TopoDS_Shape& parent) {
    TopoDS_Iterator cursor(parent, false, false);
    if (!cursor.More()) throw std::runtime_error("Damaged fixture lacks a component to modify");
    return cursor.Value();
}

TopoDS_Shape damaged(const TopoDS_Shape& original, std::size_t damage, bool last_solid) {
    BRepBuilderAPI_Copy copy(original, true, false);
    auto body = copy.Shape();
    TopoDS_Shape solid;
    for (TopExp_Explorer cursor(body, TopAbs_SOLID); cursor.More(); cursor.Next()) {
        solid = cursor.Current();
        if (!last_solid) break;
    }
    if (solid.IsNull()) throw std::runtime_error("Missing solid for deliberately damaged geometry");
    auto shell = first_child(solid);
    auto face = first_child(shell);
    auto wire = first_child(face);
    BRep_Builder builder;
    switch (damage) {
        case 0:
            shell.Free(true);
            builder.Remove(shell, face);
            break;
        case 1:
            shell.Free(true);
            builder.Remove(shell, face);
            builder.Add(shell, face.Reversed());
            break;
        case 2:
            wire.Free(true);
            builder.Remove(wire, first_child(wire));
            break;
        case 3:
            builder.SameParameter(TopoDS::Edge(first_child(wire)), false);
            break;
        case 4:
            builder.SameRange(TopoDS::Edge(first_child(wire)), false);
            break;
        case 5:
        case 6: {
            for (TopExp_Explorer faces(solid, TopAbs_FACE); faces.More(); faces.Next()) {
                auto cylinder = TopoDS::Face(faces.Current());
                if (BRepAdaptor_Surface(cylinder).GetType() != GeomAbs_Cylinder) continue;
                for (TopExp_Explorer edges(cylinder, TopAbs_EDGE); edges.More(); edges.Next()) {
                    auto edge = TopoDS::Edge(edges.Current());
                    if (BRep_Tool::IsClosed(edge, cylinder)) continue;
                    if (damage == 5) {
                        builder.UpdateEdge(edge, occ::handle<Geom2d_Curve>(), cylinder, BRep_Tool::Tolerance(edge));
                    } else {
                        double first, last;
                        TopLoc_Location placement;
                        const auto& original_curve = BRep_Tool::Curve(edge, placement, first, last);
                        auto displaced = occ::handle<Geom_Curve>::DownCast(original_curve->Copy());
                        displaced->Translate(gp_Vec(0.25, 0, 0));
                        builder.UpdateEdge(edge, displaced, placement, BRep_Tool::Tolerance(edge));
                    }
                    return body;
                }
            }
            throw std::runtime_error("Could not damage a curve on a cylindrical face");
        }
        default:
            throw std::runtime_error("Unknown damage mode");
    }
    return body;
}

void export_brep(const std::filesystem::path& path, const TopoDS_Shape& shape) {
    auto bytes = brep(shape);
    std::ofstream file(path, std::ios::binary);
    file.write(bytes.data(), bytes.size());
    if (!file) throw std::runtime_error("Could not export a native corpus B-rep");
}

int corpus(const std::filesystem::path& folder) {
    std::filesystem::create_directories(folder);
    for (std::size_t copies : {1U, 8U}) {
        for (std::size_t slot = 0; slot < 3; ++slot) {
            auto source = opus_c3_probe::build_drilled(slot, copies).shape;
            auto name = std::string(copies == 1 ? "plate150" : "compound") + '-' + std::to_string(slot + 41);
            export_brep(folder / (name + ".brep"), source);
            for (std::size_t mutation = 0; mutation < damages.size(); ++mutation) {
                auto body = damaged(source, mutation, copies > 1 && (slot + mutation) % 2 == 1);
                export_brep(folder / (name + '-' + damages[mutation] + ".brep"), body);
            }
        }
    }
    return 0;
}

int l3_cache_info() {
    DWORD length = 0;
    if (GetLogicalProcessorInformationEx(RelationCache, nullptr, &length)
        || GetLastError() != ERROR_INSUFFICIENT_BUFFER || !length) {
        throw std::runtime_error("Could not query size of the Windows cache topology");
    }
    std::vector<std::byte> bytes(length);
    if (!GetLogicalProcessorInformationEx(RelationCache,
            reinterpret_cast<SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX*>(bytes.data()), &length)) {
        throw std::runtime_error("Could not query the Windows L3 topology");
    }
    bool first = true;
    std::cout << "[";
    for (DWORD i = 0; i < length;) {
        const auto& row = *reinterpret_cast<const SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX*>(bytes.data() + i);
        if (!row.Size || row.Size > length - i) throw std::runtime_error("Invalid Windows cache record");
        if (row.Relationship == RelationCache && row.Cache.Level == 3) {
            const auto& cache = row.Cache;
            std::cout << (first ? "" : ",") << "{\"group\":" << cache.GroupMask.Group << ",\"mask\":"
                      << cache.GroupMask.Mask << ",\"bytes\":" << cache.CacheSize
                      << ",\"line_bytes\":" << cache.LineSize << '}';
            first = false;
        }
        i += row.Size;
    }
    std::cout << ']' << std::endl;
    return 0;
}

struct TopologyWork {
    std::vector<std::size_t> cores, slots;
    std::vector<opus_scale_probe::Lane> lanes;
    std::array<Candidate, topology_jobs> outputs;
    std::array<std::exception_ptr, 8> errors;

    void run_lane(std::size_t lane) {
        try {
            auto cpu = cores[lane];
            if (!SetThreadAffinityMask(GetCurrentThread(), cpu_mask(cpu)) || GetCurrentProcessorNumber() != cpu) {
                throw std::runtime_error("Topology worker did not acquire the requested physical core");
            }
            auto begin = qpc();
            auto cycles_begin = opus_pool_probe::thread_cycles();
            for (auto i = lane; i < slots.size(); i += cores.size()) outputs[i] = evaluate_candidate(slots[i]);
            lanes[lane] = {begin, qpc(), opus_pool_probe::thread_cycles() - cycles_begin, cpu};
        } catch (...) {
            errors[lane] = std::current_exception();
        }
    }
};

int topology_driver(const std::filesystem::path& folder) {
    auto baseline = opus_scale_probe::compose_baseline(folder);
    opus_pool_probe::PersistentPoolFor<TopologyWork> pool4(4), pool7(7), pool8(8);
    ready(baseline);
    std::string command;
    while (std::getline(std::cin, command) && command != "stop") {
        std::istringstream input(command);
        std::size_t count;
        if (!(input >> count) || (count != 4 && count != 7 && count != 8)) {
            throw std::runtime_error("Topology comparison expects four, seven or eight workers");
        }
        TopologyWork work{};
        for (std::size_t i = 0, cpu; i < count; ++i) {
            if (!(input >> cpu) || std::find(work.cores.begin(), work.cores.end(), cpu) != work.cores.end()) {
                throw std::runtime_error("Topology comparison needs distinct CPU targets");
            }
            work.cores.push_back(cpu);
        }
        for (std::size_t i = 0; i < topology_jobs; ++i) work.slots.push_back(opus_scale_probe::read_width(input));
        work.lanes.resize(count);
        auto started = qpc();
        (count == 4 ? pool4 : count == 7 ? pool7 : pool8).execute(work);
        auto finished = qpc();
        for (const auto& error : work.errors) if (error) std::rethrow_exception(error);
        for (std::size_t i = 0; i < work.slots.size(); ++i) {
            const auto& expected = baseline[work.slots[i]];
            const auto& actual = work.outputs[i];
            if (actual.witness != expected.candidate.witness || actual.cut_history != expected.candidate.cut_history
                || actual.fillet_history != expected.candidate.fillet_history || brep(actual.shape) != expected.body
                || opus_pool_probe::reference_bytes(actual) != expected.references) {
                throw std::runtime_error("Changing the CPU placement changed geometry or named members");
            }
        }
        std::cout << "{\"offer\":" << started << ",\"completed\":" << finished << ",\"verified_bodies\":"
                  << work.slots.size() << ",\"lanes\":[";
        for (std::size_t i = 0; i < work.lanes.size(); ++i) {
            const auto& lane = work.lanes[i];
            std::cout << (i ? "," : "") << "{\"core\":" << lane.cpu << ",\"start\":" << lane.begin
                      << ",\"end\":" << lane.end << ",\"thread_cycles\":" << lane.cycles << '}';
        }
        std::cout << "]}" << std::endl;
    }
    return 0;
}

} // namespace opus_c4_probe
#endif
