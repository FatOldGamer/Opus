#include <pybind11/pybind11.h>
#include <BRepBuilderAPI_Copy.hxx>
#include <BRepBuilderAPI_MakeShape.hxx>
#include <NCollection_IndexedMap.hxx>
#include <Standard_Failure.hxx>
#include <Standard_Version.hxx>
#include <TopTools_ShapeMapHasher.hxx>

#include <algorithm>
#include <array>
#include <chrono>
#include <stdexcept>
#include <vector>

namespace py = pybind11;

namespace {
using Topology = NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher>;
static_assert(OCC_VERSION_MAJOR == 8 && OCC_VERSION_MINOR == 0 && OCC_VERSION_MAINTENANCE == 1);
static_assert(PYBIND11_INTERNALS_VERSION == 5, "Use the registry of the OCP 8.0.1.1 wheel");

enum class Step : std::size_t { input, copy, modified, generated, deleted, filter, output };
constexpr std::array step_names{"input_conversion", "modified_shape", "modified", "generated", "is_deleted",
                                "topology_filter", "output_conversion"};
using Clock = std::chrono::steady_clock;

struct Profile {
    std::array<std::size_t, step_names.size()> calls{};
    std::array<Clock::duration, step_names.size()> elapsed{};
};

template <typename Action>
decltype(auto) observe(Profile* profile, Step step, Action&& action) {
    if (!profile) {
        return action();
    }
    struct Timer {
        Profile& profile;
        std::size_t index;
        Clock::time_point started = Clock::now();

        ~Timer() {
            ++profile.calls[index];
            profile.elapsed[index] += Clock::now() - started;
        }
    } timer{*profile, static_cast<std::size_t>(step)};
    return action();
}

py::dict transfer(BRepBuilderAPI_Copy& copy, BRepBuilderAPI_MakeShape& operation,
                  const Topology& topology, const py::dict& requested, const py::set* inherited, Profile* profile) {
    py::dict resolved;
    for (const auto& [name, sources] : requested) {
        auto inputs = sources.cast<py::tuple>();
        std::vector<TopoDS_Shape> matches;
        py::list evidence;
        for (auto source : inputs) {
            const auto& input = observe(profile, Step::input, [&]() -> const TopoDS_Shape& {
                return source.cast<const TopoDS_Shape&>();
            });
            auto original = observe(profile, Step::copy, [&] { return copy.ModifiedShape(input); });
            if (original.IsNull()) {
                throw std::runtime_error("Input copy lost a named source");
            }
            const auto& modified = observe(profile, Step::modified, [&]() -> decltype(auto) {
                return operation.Modified(original);
            });
            const auto modified_count = modified.Size();
            bool unchanged = false;
            std::size_t accepted = 0;
            auto match = [&](const TopoDS_Shape& candidate) {
                if (candidate.ShapeType() == original.ShapeType() && topology.Contains(candidate)) {
                    ++accepted;
                    if (std::none_of(matches.begin(), matches.end(),
                                     [&](const auto& previous) { return candidate.IsSame(previous); })) {
                        matches.push_back(candidate);
                    }
                }
            };
            observe(profile, Step::filter, [&] {
                unchanged = topology.Contains(original);
                for (const auto& candidate : modified) {
                    match(candidate);
                }
                if (unchanged) {
                    match(original);
                }
            });
            auto generated = observe(profile, Step::generated, [&] { return operation.Generated(original).Size(); });
            auto deleted = observe(profile, Step::deleted, [&] { return operation.IsDeleted(original); });
            observe(profile, Step::output, [&] {
                py::dict item;
                item["modified"] = modified_count;
                item["generated"] = generated;
                item["unchanged"] = unchanged;
                item["deleted"] = deleted;
                item["accepted"] = accepted;
                evidence.append(std::move(item));
            });
        }
        observe(profile, Step::output, [&] {
            py::tuple candidates(matches.size());
            for (std::size_t index = 0; index < matches.size(); ++index) {
                candidates[index] = py::cast(std::move(matches[index]));
            }
            if (inherited) {
                bool ambiguous = inputs.size() > 1 || matches.size() > 1 || inherited->contains(name);
                resolved[name] = py::make_tuple(std::move(candidates), std::move(evidence), ambiguous);
            } else {
                resolved[name] = py::make_tuple(std::move(candidates), std::move(evidence));
            }
        });
    }
    return resolved;
}

py::dict checked_transfer(BRepBuilderAPI_Copy& copy, BRepBuilderAPI_MakeShape& operation,
                          const Topology& topology, const py::dict& requested, const py::set* inherited = nullptr,
                          Profile* profile = nullptr) {
    try {
        return transfer(copy, operation, topology, requested, inherited, profile);
    } catch (const Standard_Failure& error) {
        throw std::runtime_error(error.GetMessageString());
    }
}

py::tuple profiled_transfer(BRepBuilderAPI_Copy& copy, BRepBuilderAPI_MakeShape& operation,
                            const Topology& topology, const py::dict& requested, const py::set* inherited) {
    Profile profile;
    auto started = Clock::now();
    auto result = checked_transfer(copy, operation, topology, requested, inherited, &profile);
    auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - started).count();
    py::dict groups;
    for (std::size_t index = 0; index < step_names.size(); ++index) {
        auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(profile.elapsed[index]).count();
        groups[step_names[index]] = py::make_tuple(profile.calls[index], ns);
    }
    return py::make_tuple(std::move(result), elapsed, std::move(groups));
}
}

PYBIND11_MODULE(_opus_reference_history, module) {
    module.def("transfer", [](BRepBuilderAPI_Copy& copy, BRepBuilderAPI_MakeShape& operation,
                             const Topology& topology, const py::dict& requested) {
        return checked_transfer(copy, operation, topology, requested);
    });
    module.def("transfer_profiled", [](BRepBuilderAPI_Copy& copy, BRepBuilderAPI_MakeShape& operation,
                                      const Topology& topology, const py::dict& requested) {
        return profiled_transfer(copy, operation, topology, requested, nullptr);
    });
    module.def("transfer_batch", [](BRepBuilderAPI_Copy& copy, BRepBuilderAPI_MakeShape& operation,
                                   const Topology& topology, const py::dict& requested, const py::set& inherited) {
        return checked_transfer(copy, operation, topology, requested, &inherited);
    });
    module.def("transfer_batch_profiled", [](BRepBuilderAPI_Copy& copy, BRepBuilderAPI_MakeShape& operation,
                                            const Topology& topology, const py::dict& requested,
                                            const py::set& inherited) {
        return profiled_transfer(copy, operation, topology, requested, &inherited);
    });
}
