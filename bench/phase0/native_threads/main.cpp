// Reproduce phase0.model.evaluate_batch in C++ without starting Python.
#include "allocator_probe.hpp"
#include "allocator_memory.hpp"
#include <BRepAlgoAPI_Cut.hxx>
#include <BRepBndLib.hxx>
#include <BRepBuilderAPI_Copy.hxx>
#include <BRepBuilderAPI_MakeEdge.hxx>
#include <BRepBuilderAPI_MakeFace.hxx>
#include <BRepBuilderAPI_MakeWire.hxx>
#include <BRepCheck_Analyzer.hxx>
#include <BRepFilletAPI_MakeFillet.hxx>
#include <BRepGProp.hxx>
#include <BRepPrimAPI_MakeCylinder.hxx>
#include <BRepPrimAPI_MakePrism.hxx>
#include <BRepTools.hxx>
#include <Bnd_Box.hxx>
#include <GProp_GProps.hxx>
#include <NCollection_List.hxx>
#include <Standard_Failure.hxx>
#include <Standard_Version.hxx>
#include <TopExp_Explorer.hxx>
#include <TopoDS.hxx>
#include <TopoDS_Edge.hxx>
#include <TopoDS_Face.hxx>
#include <gp_Ax2.hxx>
#include <gp_Dir.hxx>
#include <gp_Pnt.hxx>
#include <gp_Vec.hxx>

#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <ctime>
#include <exception>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <numbers>
#include <numeric>
#include <optional>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <tlhelp32.h>
#endif

namespace {
static_assert(OCC_VERSION_MAJOR == 8 && OCC_VERSION_MINOR == 0 && OCC_VERSION_MAINTENANCE == 1,
              "Use the OCCT 8.0.1 headers for the registered comparison");
constexpr std::size_t body_count = 8;
constexpr std::array<std::size_t, 4> worker_modes{1, 2, 4, 8};
constexpr double depth = 24;
constexpr double height = 10;
using Bounds = std::array<double, 6>;
using References = std::array<TopoDS_Shape, 2>;
using Order = std::array<std::size_t, body_count>;
using Clock = std::chrono::steady_clock;

struct ReferenceHistory {
    std::size_t modified;
    std::size_t generated;
    bool deleted;
    bool unchanged;
    std::size_t accepted;
    bool operator==(const ReferenceHistory&) const = default;
};

using History = std::array<ReferenceHistory, 2>;

struct Stage {
    TopoDS_Shape shape;
    References references;
    History history{};
};

struct ReferenceWitness {
    Bounds bounds;
    std::array<double, 3> center;
    double measure;
    bool operator==(const ReferenceWitness&) const = default;
};

struct Witness {
    Bounds bounds;
    std::array<double, 3> center;
    std::array<std::size_t, 3> topology;
    double volume;
    double area;
    std::array<ReferenceWitness, 2> references;
    bool operator==(const Witness&) const = default;
};

struct Body {
    TopoDS_Shape shape;
    Witness witness;
    History cut_history;
    History fillet_history;
};

using Batch = std::array<Body, body_count>;

enum class Feature : std::size_t { extrude, cut, fillet };
constexpr std::array features{Feature::extrude, Feature::cut, Feature::fillet};

struct Params {
    double width;
    double hole_x = 10;
    double radius = 2;
    bool split = false;
};

struct StageKey {
    std::array<double, 3> values;
    std::size_t count;
    bool operator==(const StageKey&) const = default;
};

struct StageEntry {
    StageKey key;
    Stage stage;
};

struct Candidate : Body {
    Params params;
    std::array<StageEntry, features.size()> stages;
    std::array<Feature, features.size()> recomputed{};
    std::size_t recomputed_count{};
};

using CandidateBatch = std::array<Candidate, body_count>;

struct CandidateProfile {
    double input_validation_ms{};
    double feature_build_ms{};
    double measurement_ms{};
    double candidate_bookkeeping_ms{};
};

double millis(Clock::duration elapsed) {
    return std::chrono::duration<double, std::milli>(elapsed).count();
}

enum class CallStep : std::size_t { copy, build, validation, history, topology };
constexpr std::array call_names{"copy", "build", "validation", "history", "topology"};
constexpr std::array feature_names{"extrude", "cut", "fillet", "measure"};

struct CallProfile {
    struct Nested {
        Clock::duration wall{};
        std::uint64_t cycles = 0;
    };

    std::array<Clock::duration, call_names.size()> elapsed{};
    std::array<unsigned, call_names.size()> calls{};
    std::array<std::uint64_t, call_names.size()> cycles{};
    Nested* parent = nullptr;
    Clock::duration total{};
    std::uint64_t total_cycles = 0;
    bool cycle_profile = false;
    bool cycle_error = false;
};

using JobProfile = std::array<CallProfile, feature_names.size()>;

std::uint64_t phase_cycles(CallProfile& profile) noexcept {
#ifdef _WIN32
    if (profile.cycle_profile) {
        ULONG64 value = 0;
        if (!QueryThreadCycleTime(GetCurrentThread(), &value)) {
            profile.cycle_error = true;
        }
        return value;
    }
#endif
    return 0;
}

template <typename Callable>
decltype(auto) observe(CallProfile* profile, CallStep step, Callable&& call) {
    if (!profile) {
        return std::forward<Callable>(call)();
    }
    struct Timer {
        CallProfile& profile;
        std::size_t step;
        CallProfile::Nested* parent = profile.parent;
        CallProfile::Nested nested{};
        Clock::time_point start = Clock::now();
        std::uint64_t start_cycles = phase_cycles(profile);

        ~Timer() {
            auto duration = Clock::now() - start;
            auto end_cycles = phase_cycles(profile);
            auto cycles = end_cycles >= start_cycles ? end_cycles - start_cycles : 0;
            profile.elapsed[step] += duration - nested.wall;
            if (cycles < nested.cycles || end_cycles < start_cycles) {
                profile.cycle_error = true;
            } else {
                profile.cycles[step] += cycles - nested.cycles;
            }
            ++profile.calls[step];
            profile.parent = parent;
            if (parent) {
                parent->wall += duration;
                parent->cycles += cycles;
            }
        }
    } timer{*profile, static_cast<std::size_t>(step)};
    profile->parent = &timer.nested;
    return std::forward<Callable>(call)();
}

template <typename Callable>
decltype(auto) observe_feature(CallProfile* profile, Callable&& call) {
    if (!profile) {
        return std::forward<Callable>(call)();
    }
    auto start = Clock::now();
    auto starting_cycles = phase_cycles(*profile);
    auto result = std::forward<Callable>(call)();
    profile->total = Clock::now() - start;
    auto ending_cycles = phase_cycles(*profile);
    if (ending_cycles < starting_cycles) {
        profile->cycle_error = true;
    } else {
        profile->total_cycles = ending_cycles - starting_cycles;
    }
    return result;
}

std::array<double, 3> xyz(const gp_Pnt& point) {
    return {point.X(), point.Y(), point.Z()};
}

Bounds bounds(const TopoDS_Shape& shape) {
    Bnd_Box box;
    BRepBndLib::AddOptimal(shape, box, false, false);
    auto low = xyz(box.CornerMin());
    auto high = xyz(box.CornerMax());
    return {low[0], low[1], low[2], high[0], high[1], high[2]};
}

bool contains(const TopoDS_Shape& body, const TopoDS_Shape& target) {
    for (TopExp_Explorer cursor(body, target.ShapeType()); cursor.More(); cursor.Next()) {
        if (cursor.Current().IsSame(target)) {
            return true;
        }
    }
    return false;
}

void append_unique(std::vector<TopoDS_Shape>& shapes, const TopoDS_Shape& shape) {
    if (std::none_of(shapes.begin(), shapes.end(), [&](const auto& previous) { return shape.IsSame(previous); })) {
        shapes.push_back(shape);
    }
}

std::vector<TopoDS_Shape> subshapes(const TopoDS_Shape& shape, TopAbs_ShapeEnum type) {
    std::vector<TopoDS_Shape> result;
    for (TopExp_Explorer cursor(shape, type); cursor.More(); cursor.Next()) {
        append_unique(result, cursor.Current());
    }
    return result;
}

TopoDS_Shape checked(BRepBuilderAPI_MakeShape& operation) {
    if (!operation.IsDone() || operation.Shape().IsNull() || !BRepCheck_Analyzer(operation.Shape()).IsValid()) {
        throw std::runtime_error("OCCT produced an invalid feature result");
    }
    return operation.Shape();
}

Stage isolate(const Stage& source) {
    BRepBuilderAPI_Copy copy(source.shape, true, false);
    return {checked(copy), {copy.ModifiedShape(source.references[0]), copy.ModifiedShape(source.references[1])}};
}

Stage forward(const Stage& input, BRepBuilderAPI_MakeShape& operation, CallProfile* profile) {
    Stage output{observe(profile, CallStep::validation, [&] { return checked(operation); }), {}};
    auto has_shape = [&](const TopoDS_Shape& shape) {
        return observe(profile, CallStep::topology, [&] { return contains(output.shape, shape); });
    };
    observe(profile, CallStep::history, [&] {
        for (std::size_t i = 0; i < output.references.size(); ++i) {
            const auto& original = input.references[i];
            auto modified = operation.Modified(original);
            auto modified_count = static_cast<std::size_t>(modified.Size());
            auto generated_count = static_cast<std::size_t>(operation.Generated(original).Size());
            bool deleted = operation.IsDeleted(original);
            bool unchanged = has_shape(original);
            if (unchanged) {
                modified.Append(original);
            }
            std::vector<TopoDS_Shape> candidates;
            std::size_t accepted = 0;
            for (const auto& item : modified) {
                if (item.ShapeType() == original.ShapeType() && has_shape(item)) {
                    ++accepted;
                    append_unique(candidates, item);
                }
            }
            if (candidates.size() != 1) {
                throw std::runtime_error("Named face or edge lost its unique descendant");
            }
            output.references[i] = candidates.front();
            output.history[i] = {modified_count, generated_count, deleted, unchanged, accepted};
        }
    });
    return output;
}

Stage extrude(double width, CallProfile* profile = nullptr) {
    const std::array<gp_Pnt, 4> corners{
        gp_Pnt(0, 0, 0), gp_Pnt(width, 0, 0), gp_Pnt(width, depth, 0), gp_Pnt(0, depth, 0)};
    std::array<TopoDS_Edge, 4> edges;
    for (std::size_t i = 0; i < edges.size(); ++i) {
        edges[i] = BRepBuilderAPI_MakeEdge(corners[i], corners[(i + 1) % corners.size()]).Edge();
    }
    BRepBuilderAPI_MakeWire wire;
    for (const auto& edge : edges) {
        wire.Add(edge);
    }
    auto face = BRepBuilderAPI_MakeFace(wire.Wire()).Face();
    auto prism = observe(profile, CallStep::build, [&] { return BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, height)); });
    Stage output{observe(profile, CallStep::validation, [&] { return checked(prism); }),
                 observe(profile, CallStep::history, [&] { return References{prism.LastShape(), prism.FirstShape(edges.front())}; })};
    for (const auto& reference : output.references) {
        if (reference.IsNull() || !observe(profile, CallStep::topology, [&] { return contains(output.shape, reference); })) {
            throw std::runtime_error("Extrusion did not preserve the named profile outputs");
        }
    }
    return output;
}

Stage cut(const Stage& source, double hole_x = 10, CallProfile* profile = nullptr) {
    auto tool = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hole_x, 8, -1), gp_Dir(0, 0, 1)), 2, height + 2).Shape();
    auto stage = observe(profile, CallStep::copy, [&] { return isolate(source); });
    NCollection_List<TopoDS_Shape> arguments, tools;
    arguments.Append(stage.shape);
    tools.Append(tool);
    BRepAlgoAPI_Cut operation;
    operation.SetArguments(arguments);
    operation.SetTools(tools);
    operation.SetNonDestructive(true);
    operation.SetToFillHistory(true);
    operation.SetRunParallel(false);
    observe(profile, CallStep::build, [&] { operation.Build(); });
    return forward(stage, operation, profile);
}

Stage fillet(const Stage& source, double radius = 2, CallProfile* profile = nullptr) {
    auto stage = observe(profile, CallStep::copy, [&] { return isolate(source); });
    std::vector<TopoDS_Shape> back_edges;
    for (const auto& edge : observe(profile, CallStep::topology, [&] { return subshapes(stage.shape, TopAbs_EDGE); })) {
        auto box = observe(profile, CallStep::topology, [&] { return bounds(edge); });
        if (box[3] - box[0] > 1e-7 && std::abs(box[1] - depth) < 1e-7
            && std::abs(box[4] - depth) < 1e-7 && std::abs(box[2] - height) < 1e-7
            && std::abs(box[5] - height) < 1e-7) {
            back_edges.push_back(edge);
        }
    }
    if (back_edges.size() != 1) {
        throw std::runtime_error("Expected a single longitudinal back-top edge");
    }
    BRepFilletAPI_MakeFillet operation(stage.shape);
    operation.Add(radius, TopoDS::Edge(back_edges.front()));
    observe(profile, CallStep::build, [&] { operation.Build(); });
    return forward(stage, operation, profile);
}

Witness measure(const Stage& result, double width, double radius, CallProfile* profile = nullptr) {
    GProp_GProps volume, area, face, edge;
    BRepGProp::VolumeProperties(result.shape, volume);
    BRepGProp::SurfaceProperties(result.shape, area);
    BRepGProp::SurfaceProperties(result.references[0], face);
    BRepGProp::LinearProperties(result.references[1], edge);
    auto expected = width * (240 - radius * radius * (1 - std::numbers::pi / 4)) - 40 * std::numbers::pi;
    auto count = [&](auto type) {
        return observe(profile, CallStep::topology, [&] { return subshapes(result.shape, type).size(); });
    };
    auto box = [&](const auto& shape) {
        return observe(profile, CallStep::topology, [&] { return bounds(shape); });
    };
    auto solids = count(TopAbs_SOLID);
    auto valid = observe(profile, CallStep::validation, [&] { return BRepCheck_Analyzer(result.shape).IsValid(); });
    if (!valid || solids != 1 || std::abs(volume.Mass() - expected) > 1e-6) {
        throw std::runtime_error("The analytic solid oracle did not match");
    }
    return {box(result.shape), xyz(volume.CentreOfMass()),
            {solids, count(TopAbs_FACE), count(TopAbs_EDGE)},
            volume.Mass(), area.Mass(),
            {{{box(result.references[0]), xyz(face.CentreOfMass()), face.Mass()},
              {box(result.references[1]), xyz(edge.CentreOfMass()), edge.Mass()}}}};
}

Witness diagnostic_measure(Witness witness) {
    auto rounded = [](double value) { return std::nearbyint(value * 1e9) / 1e9 + 0.0; };
    auto round_coordinates = [&](auto& coordinates) {
        for (auto& value : coordinates) {
            value = rounded(value);
        }
    };
    witness.volume = rounded(witness.volume);
    witness.area = rounded(witness.area);
    round_coordinates(witness.bounds);
    round_coordinates(witness.center);
    for (auto& reference : witness.references) {
        round_coordinates(reference.bounds);
        round_coordinates(reference.center);
        reference.measure = rounded(reference.measure);
    }
    return witness;
}

Body evaluate_features(std::size_t index, JobProfile* profile = nullptr) {
    double width = 41.0 + index;
    History cut_history;
    auto calls = [profile](std::size_t feature) { return profile ? &(*profile)[feature] : nullptr; };
    auto result = [&] {
        auto input = [&] {
            auto prism = observe_feature(calls(0), [&] { return extrude(width, calls(0)); });
            return observe_feature(calls(1), [&] { return cut(prism, 10, calls(1)); });
        }();
        cut_history = input.history;
        return observe_feature(calls(2), [&] { return fillet(input, 2, calls(2)); });
    }();
    auto witness = observe_feature(calls(3), [&] { return measure(result, width, 2, calls(3)); });
    return {result.shape, witness, cut_history, result.history};
}

Body evaluate(std::size_t index) {
    return evaluate_features(index);
}

Candidate evaluate_candidate(std::size_t index, CandidateProfile* profile = nullptr,
                             const Candidate* previous = nullptr, JobProfile* call_profile = nullptr) {
    const auto sample = [&] { return profile ? Clock::now() : Clock::time_point{}; };
    auto started = sample();
    const Params params{41.0 + index};
    if (!std::isfinite(params.width) || !std::isfinite(params.hole_x) || !std::isfinite(params.radius)
        || params.width <= 0 || params.radius <= 0 || params.split) {
        throw std::runtime_error("Invalid parameters for the unsplit full-build fixture");
    }
    auto validated = sample();
    Candidate candidate;
    candidate.params = params;
    double feature_ms = 0;
    auto stage = [&](Feature feature, StageKey key, auto build) -> const Stage& {
        const auto slot = static_cast<std::size_t>(feature);
        auto& current = candidate.stages[slot];
        if (previous != nullptr && previous->stages[slot].key == key) {
            current = previous->stages[slot];
        } else {
            auto began = sample();
            auto result = observe_feature(call_profile ? &(*call_profile)[slot] : nullptr, build);
            if (profile) {
                feature_ms += millis(sample() - began);
            }
            current = {key, std::move(result)};
            candidate.recomputed[candidate.recomputed_count++] = feature;
        }
        return current.stage;
    };
    auto calls = [call_profile](std::size_t slot) { return call_profile ? &(*call_profile)[slot] : nullptr; };
    const auto& prism = stage(Feature::extrude, {{params.width, 0, 0}, 1}, [&] { return extrude(params.width, calls(0)); });
    const auto& hole = stage(Feature::cut, {{params.width, params.hole_x, 0}, 2},
                             [&] { return cut(prism, params.hole_x, calls(1)); });
    const auto& final = stage(Feature::fillet, {{params.width, params.hole_x, params.radius}, 3},
                              [&] { return fillet(hole, params.radius, calls(2)); });
    auto measuring = sample();
    auto measured = observe_feature(calls(3), [&] {
        return diagnostic_measure(measure(final, params.width, params.radius, calls(3)));
    });
    auto measured_at = sample();
    static_cast<Body&>(candidate) = {final.shape, measured, hole.history, final.history};
    if (profile) {
        auto elapsed = millis(sample() - started);
        auto input_ms = millis(validated - started);
        auto measure_ms = millis(measured_at - measuring);
        *profile = {input_ms, feature_ms, measure_ms, std::max(0.0, elapsed - input_ms - feature_ms - measure_ms)};
    }
    return candidate;
}

std::string brep(const TopoDS_Shape& shape) {
    std::ostringstream stream;
    BRepTools::Write(shape, stream);
    auto payload = stream.str();
    if (payload.empty()) {
        throw std::runtime_error("OCCT did not serialize the result");
    }
    return payload;
}

template <typename Evaluate>
auto batch(const Order& order, std::size_t worker_count, Evaluate evaluate_body) {
    std::array<decltype(evaluate_body(order[0])), body_count> results;
    if (worker_count == 1) {
        for (auto index : order) {
            results[index] = evaluate_body(index);
        }
        return results;
    }
    std::array<std::exception_ptr, body_count> failures{};
    {
        // Each job owns its input, kernel operations, and fixed result index.
        std::vector<std::jthread> workers;
        workers.reserve(worker_count);
        for (std::size_t lane = 0; lane < worker_count; ++lane) {
            workers.emplace_back([&, lane] {
                for (std::size_t i = lane; i < body_count; i += worker_count) {
                    auto index = order[i];
                    try {
                        results[index] = evaluate_body(index);
                    } catch (...) {
                        failures[index] = std::current_exception();
                    }
                }
            });
        }
    }
    for (auto failure : failures) {
        if (failure) {
            std::rethrow_exception(failure);
        }
    }
    return results;
}

template <typename Results>
void validate(const Results& result, const Batch& baseline, bool rounded_diagnostics = false) {
    for (std::size_t i = 0; i < body_count; ++i) {
        auto expected = rounded_diagnostics ? diagnostic_measure(baseline[i].witness) : baseline[i].witness;
        if (result[i].witness != expected || result[i].cut_history != baseline[i].cut_history
            || result[i].fillet_history != baseline[i].fillet_history
            || brep(result[i].shape) != brep(baseline[i].shape)) {
            throw std::runtime_error("Serial and threaded geometry differ at width " + std::to_string(41 + i));
        }
    }
}

void validate_candidates(const CandidateBatch& result, const Batch& baseline) {
    validate(result, baseline, true);
    for (std::size_t i = 0; i < body_count; ++i) {
        const auto& candidate = result[i];
        const auto width = static_cast<double>(41 + i);
        const std::array keys{StageKey{{width, 0, 0}, 1}, StageKey{{width, 10, 0}, 2},
                              StageKey{{width, 10, 2}, 3}};
        if (candidate.params.width != width || candidate.params.hole_x != 10 || candidate.params.radius != 2
            || candidate.params.split || candidate.recomputed_count != features.size()
            || candidate.recomputed != features || !candidate.shape.IsSame(candidate.stages.back().stage.shape)) {
            throw std::runtime_error("Full-build candidate did not retain the expected calculation");
        }
        for (std::size_t stage = 0; stage < keys.size(); ++stage) {
            if (candidate.stages[stage].key != keys[stage] || candidate.stages[stage].stage.shape.IsNull()) {
                throw std::runtime_error("Candidate did not retain its qualified stage key and B-rep");
            }
        }
    }
}

double median(std::vector<double> samples) {
    std::sort(samples.begin(), samples.end());
    auto middle = samples.size() / 2;
    return samples.size() % 2 ? samples[middle] : (samples[middle] + samples[middle - 1]) / 2;
}

double process_cpu_ms() {
#ifdef _WIN32
    FILETIME creation, exit, kernel, user;
    if (!GetProcessTimes(GetCurrentProcess(), &creation, &exit, &kernel, &user)) {
        throw std::runtime_error("GetProcessTimes could not observe process CPU time");
    }
    auto ticks = [](FILETIME value) {
        return (std::uint64_t{value.dwHighDateTime} << 32) + value.dwLowDateTime;
    };
    return static_cast<double>(ticks(kernel) + ticks(user)) / 10'000;
#else
    return static_cast<double>(std::clock()) * 1'000 / CLOCKS_PER_SEC;
#endif
}

using ModeSamples = std::array<std::vector<double>, worker_modes.size()>;

#ifdef _WIN32
std::uint64_t process_cycles() {
    ULONG64 cycles;
    if (!QueryProcessCycleTime(GetCurrentProcess(), &cycles)) {
        throw std::runtime_error("QueryProcessCycleTime could not observe process work");
    }
    return cycles;
}
#endif

struct Timing {
    ModeSamples wall;
    ModeSamples cpu;
#ifdef _WIN32
    std::array<std::vector<std::uint64_t>, worker_modes.size()> cycles;
#endif
};

template <typename Evaluate, typename Validate>
void sample_batch(const Order& order, std::size_t mode, Timing& timing, Evaluate evaluate_body, Validate verify) {
    auto cpu_started = process_cpu_ms();
#ifdef _WIN32
    auto cycles_started = process_cycles();
#endif
    auto started = Clock::now();
    auto result = batch(order, worker_modes[mode], evaluate_body);
    auto elapsed = Clock::now() - started;
#ifdef _WIN32
    timing.cycles[mode].push_back(process_cycles() - cycles_started);
#endif
    timing.cpu[mode].push_back(process_cpu_ms() - cpu_started);
    timing.wall[mode].push_back(millis(elapsed));
    verify(result);
}

template <typename Range>
void json_list(const Range& values) {
    std::cout << '[';
    for (std::size_t i = 0; i < values.size(); ++i) {
        std::cout << (i ? ", " : "") << values[i];
    }
    std::cout << ']';
}

template <typename Samples>
void json_samples(const Samples& samples) {
    std::cout << "{";
    for (std::size_t i = 0; i < worker_modes.size(); ++i) {
        std::cout << (i ? ", " : "") << '"' << worker_modes[i] << "\": ";
        json_list(samples[i]);
    }
    std::cout << "}";
}

void json_timing(const Timing& timing) {
    std::cout << "\"batch_wall_ms\": ";
    json_samples(timing.wall);
    std::cout << ",\n  \"batch_process_cpu_ms\": ";
    json_samples(timing.cpu);
#ifdef _WIN32
    std::cout << ",\n  \"batch_process_cycles\": ";
    json_samples(timing.cycles);
#endif
    std::cout << ",\n  \"speedup_vs_1\": {";
    auto serial = median(timing.wall[0]);
    for (std::size_t i = 0; i < worker_modes.size(); ++i) {
        std::cout << (i ? ", " : "") << '"' << worker_modes[i] << "\": " << serial / median(timing.wall[i]);
    }
    std::cout << '}';
}

void json_profile_samples(const std::vector<CandidateProfile>& samples) {
    std::cout << '[';
    for (std::size_t i = 0; i < samples.size(); ++i) {
        const auto& row = samples[i];
        std::cout << (i ? ", " : "") << "{\"input_validation_ms\":" << row.input_validation_ms
                  << ",\"feature_build_ms\":" << row.feature_build_ms
                  << ",\"measurement_ms\":" << row.measurement_ms
                  << ",\"candidate_bookkeeping_ms\":" << row.candidate_bookkeeping_ms << '}';
    }
    std::cout << ']';
}

void json_history(const char* operation, const History& history) {
    const std::array<const char*, 2> names{"face", "edge"};
    std::cout << '"' << operation << "\":{\"operation\":\"" << operation
              << "\",\"input_copies\":1,\"references\":{";
    for (std::size_t i = 0; i < names.size(); ++i) {
        const auto& row = history[i];
        std::cout << (i ? "," : "") << '"' << names[i] << "\":[{\"modified\":" << row.modified
                  << ",\"generated\":" << row.generated << ",\"deleted\":" << row.deleted
                  << ",\"unchanged\":" << row.unchanged << ",\"accepted\":" << row.accepted << "}]";
    }
    std::cout << "}}";
}

void json_witness(const Body& body, std::size_t width) {
    const std::array<const char*, 2> names{"face", "edge"};
    const auto& witness = body.witness;
    std::cout << "{\"width_mm\":" << width << ",\"measurement\":{\"valid\":true"
              << ",\"volume\":" << witness.volume << ",\"surface_area\":" << witness.area
              << ",\"solids\":" << witness.topology[0] << ",\"faces\":" << witness.topology[1]
              << ",\"edges\":" << witness.topology[2] << ",\"bounds\":";
    json_list(witness.bounds);
    std::cout << ",\"center_of_mass\":";
    json_list(witness.center);
    std::cout << ",\"references\":{";
    for (std::size_t i = 0; i < names.size(); ++i) {
        const auto& reference = witness.references[i];
        std::cout << (i ? "," : "") << '"' << names[i] << "\":[{\"type\":\"" << names[i] << "\",\"bounds\":";
        json_list(reference.bounds);
        std::cout << ",\"center\":";
        json_list(reference.center);
        std::cout << ",\"measure\":" << reference.measure << "}]";
    }
    std::cout << "}},\"reference_history\":{\"extrude\":{\"operation\":\"extrude\"},";
    json_history("cut", body.cut_history);
    std::cout << ',';
    json_history("fillet", body.fillet_history);
    std::cout << "}}";
}

template <typename Results>
void json_witnesses(const Results& baseline) {
    std::cout << "[\n";
    for (std::size_t i = 0; i < body_count; ++i) {
        std::cout << (i ? ",\n    " : "    ");
        json_witness(baseline[i], i + 41);
    }
    std::cout << "\n  ]";
}

void json_call_profile(const std::array<JobProfile, body_count>& jobs, const Order& order) {
    std::cout << '[';
    for (std::size_t position = 0; position < order.size(); ++position) {
        auto index = order[position];
        std::cout << (position ? "," : "") << "{\"width_mm\":" << 41 + index;
        const auto& job = jobs[index];
        for (std::size_t feature = 0; feature < job.size(); ++feature) {
            const auto& profile = job[feature];
            auto timed = std::accumulate(profile.elapsed.begin(), profile.elapsed.end(), Clock::duration{});
            std::cout << ",\"" << feature_names[feature] << "\":{\"total_ms\":" << millis(profile.total)
                      << ",\"other_ms\":" << millis(profile.total - timed);
            for (std::size_t step = 0; step < call_names.size(); ++step) {
                std::cout << ",\"" << call_names[step] << "_ms\":" << millis(profile.elapsed[step])
                          << ",\"" << call_names[step] << "_calls\":" << profile.calls[step];
            }
            std::cout << '}';
        }
        std::cout << '}';
    }
    std::cout << ']';
}
#ifdef _WIN32
void json_runtime(std::string_view newline = "\n") {
    DWORD_PTR mask = 0, system_mask = 0;
    if (!GetProcessAffinityMask(GetCurrentProcess(), &mask, &system_mask)) {
        throw std::runtime_error("Cannot determine native process affinity");
    }
    HANDLE snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE, GetCurrentProcessId());
    if (snapshot == INVALID_HANDLE_VALUE) {
        throw std::runtime_error("Cannot enumerate the loaded OCCT DLLs");
    }
    MODULEENTRY32W module{};
    module.dwSize = sizeof(module);
    std::vector<std::filesystem::path> libraries;
    for (BOOL have_module = Module32FirstW(snapshot, &module); have_module;
         have_module = Module32NextW(snapshot, &module)) {
        if (std::wstring(module.szModule).starts_with(L"TK")) {
            libraries.emplace_back(module.szExePath);
        }
    }
    CloseHandle(snapshot);
    std::sort(libraries.begin(), libraries.end());
    std::cout << ',' << newline << "  \"windows_affinity_mask\": " << mask << ','
              << newline << "  \"occt_dlls\": [";
    for (std::size_t i = 0; i < libraries.size(); ++i) {
        const auto path = libraries[i].u8string();
        std::cout << (i ? ", " : "") << std::quoted(std::string(path.begin(), path.end()));
    }
    std::cout << ']';
}
#endif

int feature_calls(int trials, const std::filesystem::path& directory) {
    std::cout << std::boolalpha << std::setprecision(17) << "{\"trials\":" << trials << ",\"samples\":[\n";
    Order order;
    std::iota(order.begin(), order.end(), 0);
    auto baseline = batch(order, 1, evaluate);
    std::mt19937 random(1729);
    for (int trial = 0; trial < trials; ++trial) {
        std::shuffle(order.begin(), order.end(), random);
        std::array<JobProfile, body_count> profiles;
        std::array<double, 2> wall;
        for (int visit = 0; visit < 2; ++visit) {
            auto mode = (trial + visit) % 2;
            auto started = Clock::now();
            auto result = batch(order, 1, [&](std::size_t index) {
                return evaluate_features(index, mode ? &profiles[index] : nullptr);
            });
            wall[mode] = millis(Clock::now() - started);
            validate(result, baseline);
        }
        std::cout << (trial ? ",\n" : "") << "{\"first\":\"" << (trial % 2 ? "profiled" : "plain")
                  << "\",\"plain_ms\":" << wall[0] << ",\"profiled_ms\":" << wall[1] << ",\"plates\":";
        json_call_profile(profiles, order);
        std::cout << '}';
    }
    if (!directory.empty()) {
        for (std::size_t i = 0; i < baseline.size(); ++i) {
            std::ofstream output(directory / (std::to_string(41 + i) + ".brep"), std::ios::binary);
            output << brep(baseline[i].shape);
            if (!output) {
                throw std::runtime_error("Could not write the profiled baseline B-rep");
            }
        }
    }
    std::cout << "\n],\"brep_and_reference_parity\":true,\"witnesses\":";
    json_witnesses(baseline);
#ifdef _WIN32
    json_runtime();
#endif
    std::cout << "\n}\n";
    return 0;
}
} // namespace

#include "pool_probe.hpp"
#include "reference_probe.hpp"
#include "scale_probe.hpp"
#include "publication_probe.hpp"
#include "c3_probe.hpp"
#include "c4_probe.hpp"
#include "c4_worker_cache.hpp"
#include "c5_arena.hpp"
#include "c5_pipeline.hpp"
#include "c5_severity.hpp"
#include "c6_native.hpp"

int main(int argc, char** argv) {
    try {
        const std::string_view command = argc > 1 ? argv[1] : "";
        if (command == "--pool-probe") {
            return opus_pool_probe::run(argc, argv, opus_allocator_probe::inspect().json());
        }
        if (command == "--reference-probe" && argc == 3) {
            return opus_reference_probe::run(argv[2]);
        }
#ifdef _WIN32
        if (command == "--c6-native") {
            return opus_c6_native::run(argc, argv);
        }
#if defined(OPUS_MIMALLOC_REDIRECT)
        if (command == "--c5-arena") {
            return opus_c5_arena::run(argc, argv);
        }
#endif
        if (command == "--c5-cache-producer") {
            return opus_c5_pipeline::producer(argc, argv);
        }
        if (command == "--c5-consumer") {
            return opus_c5_pipeline::consumer(argc, argv);
        }
        if (command == "--c5-severity" && argc == 2) {
            return opus_c5_severity::run();
        }
        if (command == "--c4-worker-cache") {
            return opus_c4_worker_cache::worker(argc, argv);
        }
        if (command == "--c4-worker") {
            return opus_c4_probe::worker(argc, argv);
        }
        if (command == "--c4-corpus" && argc == 3) {
            return opus_c4_probe::corpus(argv[2]);
        }
        if (command == "--c4-l3" && argc == 2) {
            return opus_c4_probe::l3_cache_info();
        }
        if (command == "--c4-topology" && argc == 3) {
            return opus_c4_probe::topology_driver(argv[2]);
        }
        if (command == "--c3-threads") {
            return opus_publication_probe::thread_driver(argc, argv, opus_c3_probe::builder());
        }
        if (command == "--c3-process") {
            return opus_publication_probe::process_lane(argc, argv, opus_c3_probe::builder());
        }
        if (command == "--c3-allocator") {
            return opus_c3_probe::allocator_driver(argc, argv);
        }
        if (command == "--publication-threads") {
            return opus_publication_probe::thread_driver(argc, argv);
        }
        if (command == "--publication-process") {
            return opus_publication_probe::process_lane(argc, argv);
        }
        if (command == "--scale-thread-probe") {
            return opus_scale_probe::thread_driver(argc, argv);
        }
        if (command == "--scale-process-lane") {
            return opus_scale_probe::process_lane(argc, argv);
        }
        if (command == "--allocator-memory") {
            return opus_allocator_memory::run(argc, argv, [](std::size_t workers) {
                Order order;
                std::iota(order.begin(), order.end(), 0);
                return batch(order, workers, evaluate);
            }, [](const Batch& actual, const Batch& expected) { validate(actual, expected); },
            [](const Batch& bodies) {
                std::cout << '[';
                for (std::size_t i = 0; i < bodies.size(); ++i) {
                    if (i) std::cout << ',';
                    json_witness(bodies[i], i + 41);
                }
                std::cout << ']';
            });
        }
#endif
        const auto allocator = opus_allocator_probe::inspect();
        if (command == "--feature-calls") {
            int trials = argc > 2 ? std::stoi(argv[2]) : 8;
            if (argc > 4 || trials < 1) {
                throw std::runtime_error("Usage: opus_native_threads --feature-calls [positive trials] [B-rep directory]");
            }
            return feature_calls(trials, argc > 3 ? std::filesystem::path(argv[3]) : std::filesystem::path{});
        }
        if (command == "--allocator-probe" && argc == 2) {
            std::cout << allocator.json() << '\n';
            return 0;
        }
        const bool compare_bookkeeping = command == "--bookkeeping";
        int first = compare_bookkeeping ? 2 : 1;
        int trials = argc > first ? std::stoi(argv[first]) : 9;
        if (argc > first + 2 || trials < 1) {
            throw std::runtime_error("Usage: opus_native_threads [--bookkeeping] [positive trials] [B-rep output directory]");
        }
        Order order;
        std::iota(order.begin(), order.end(), 0);
        auto baseline = batch(order, 1, evaluate);
        const auto full_builder = [](std::size_t index) { return evaluate_candidate(index); };
        std::optional<CandidateBatch> full_baseline;
        if (compare_bookkeeping) {
            full_baseline = batch(order, 1, full_builder);
            validate_candidates(*full_baseline, baseline);
            const auto& first = (*full_baseline)[0];
            auto replay = evaluate_candidate(0, nullptr, &first);
            if (replay.recomputed_count != 0 || !replay.shape.IsSame(first.shape) || replay.witness != first.witness) {
                throw std::runtime_error("Candidate did not retain its exact unchanged prefix on cache lookup");
            }
        }
        for (auto workers : worker_modes) {
            validate(batch(order, workers, evaluate), baseline);
            if (compare_bookkeeping) {
                validate_candidates(batch(order, workers, full_builder), baseline);
            }
        }
        Timing native_timing;
        Timing bookkeeping_timing;
        std::mt19937 random(1729);
        for (int trial = 0; trial < trials; ++trial) {
            std::shuffle(order.begin(), order.end(), random);
            for (std::size_t visit = 0; visit < worker_modes.size(); ++visit) {
                auto mode = (trial + visit) % worker_modes.size();
                auto native = [&] {
                    sample_batch(order, mode, native_timing, evaluate,
                                 [&](const Batch& result) { validate(result, baseline); });
                };
                auto bookkeeping = [&] {
                    sample_batch(order, mode, bookkeeping_timing, full_builder,
                                 [&](const CandidateBatch& result) { validate_candidates(result, baseline); });
                };
                if (compare_bookkeeping && trial % 2) {
                    bookkeeping();
                    native();
                } else {
                    native();
                    if (compare_bookkeeping) {
                        bookkeeping();
                    }
                }
            }
        }
        auto memory = opus_allocator_probe::process_memory_json();
        std::vector<CandidateProfile> profiles;
        if (compare_bookkeeping) {
            for (int sample = 0; sample < trials; ++sample) {
                std::shuffle(order.begin(), order.end(), random);
                std::array<CandidateProfile, body_count> individual{};
                auto result = batch(order, 1, [&](std::size_t index) {
                    return evaluate_candidate(index, &individual[index]);
                });
                validate_candidates(result, baseline);
                CandidateProfile sum;
                for (const auto& item : individual) {
                    sum.input_validation_ms += item.input_validation_ms;
                    sum.feature_build_ms += item.feature_build_ms;
                    sum.measurement_ms += item.measurement_ms;
                    sum.candidate_bookkeeping_ms += item.candidate_bookkeeping_ms;
                }
                profiles.push_back(sum);
            }
        }
        if (argc == first + 2) {
            std::filesystem::create_directories(argv[first + 1]);
            for (std::size_t i = 0; i < body_count; ++i) {
                auto path = std::filesystem::path(argv[first + 1]) / (std::to_string(i + 41) + ".brep");
                std::ofstream output(path, std::ios::binary);
                output << brep(baseline[i].shape);
                if (!output) {
                    throw std::runtime_error("Cannot write " + path.string());
                }
            }
        }
        std::cout << std::boolalpha << std::setprecision(std::numeric_limits<double>::max_digits10)
                  << "{\n  \"occt_sdk\": \"" << OCC_VERSION_COMPLETE << "\",\n  \"trials\": " << trials
                  << ",\n  \"body_widths_mm\": [41, 42, 43, 44, 45, 46, 47, 48],"
                  << "\n  ";
        json_timing(native_timing);
        std::cout << ",\n  \"brep_and_reference_parity\": true,\n  \"witnesses\": ";
        json_witnesses(baseline);
        std::cout << ",\n  \"allocator\": " << allocator.json() << ",\n  \"process_memory\": " << memory;
        if (compare_bookkeeping) {
            std::cout << ",\n  \"bookkeeping\": {\n  ";
            json_timing(bookkeeping_timing);
            std::cout << ",\n  \"verified_against_native\": true,\n  \"candidate_keys_verified\": true,"
                      << "\n  \"profile_samples\": ";
            json_profile_samples(profiles);
            std::cout << ",\n  \"witnesses\": ";
            json_witnesses(*full_baseline);
            std::cout << "\n  }";
        }
#ifdef _WIN32
        json_runtime();
#endif
        std::cout << "\n}\n";
    } catch (const Standard_Failure& error) {
        std::cerr << error.GetMessageString() << '\n';
        return 1;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
