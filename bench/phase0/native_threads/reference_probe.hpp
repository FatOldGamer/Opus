#pragma once

#include <BRepAdaptor_Surface.hxx>
#include <BRepBuilderAPI_MakeVertex.hxx>
#include <TopExp.hxx>
#include <map>
#include <memory>
#include <set>

namespace opus_reference_probe {

using NamedMembers = std::map<std::string, std::vector<TopoDS_Shape>>;
using NamedHistory = std::map<std::string, std::vector<ReferenceHistory>>;
using Topology = NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher>;

struct Origin {
    std::string role;
    std::vector<std::string> entities;
};

using Origins = std::map<std::string, Origin>;

struct ShapeStage {
    TopoDS_Shape shape;
    NamedMembers refs;
    NamedHistory history;
    std::shared_ptr<const Origins> origins;
    std::set<std::string> ambiguous;
};

constexpr std::array<const char*, 3> names{"extrude", "hole", "fillet"};

struct FeatureSample {
    double wall_ms = 0;
    double topology_ms = 0;
    double history_ms = 0;
    std::size_t live_refs = 0;
    std::size_t distinct_refs = 0;
};

TopoDS_Shape checked_shape(BRepBuilderAPI_MakeShape& operation, bool validate = true) {
    if (!operation.IsDone()) {
        throw std::runtime_error("Phase1 OCCT operation did not complete");
    }
    auto shape = operation.Shape();
    if (shape.IsNull() || !TopExp_Explorer(shape, TopAbs_SOLID).More()
        || (validate && !BRepCheck_Analyzer(shape).IsValid())) {
        throw std::runtime_error("Phase1 operation returned invalid geometry");
    }
    return shape;
}

ShapeStage stock(double width, FeatureSample& timing) {
    const std::array<gp_Pnt, 4> corners{
        gp_Pnt(0, 0, 0), gp_Pnt(width, 0, 0), gp_Pnt(width, depth, 0), gp_Pnt(0, depth, 0)};
    std::array<TopoDS_Vertex, 4> vertices;
    std::array<TopoDS_Edge, 4> edges;
    for (std::size_t index = 0; index < corners.size(); ++index) {
        vertices[index] = BRepBuilderAPI_MakeVertex(corners[index]).Vertex();
    }
    for (std::size_t index = 0; index < edges.size(); ++index) {
        edges[index] = BRepBuilderAPI_MakeEdge(vertices[index], vertices[(index + 1) % vertices.size()]).Edge();
    }
    BRepBuilderAPI_MakeWire wire;
    for (const auto& edge : edges) {
        wire.Add(edge);
    }
    auto profile = BRepBuilderAPI_MakeFace(wire.Wire()).Face();
    BRepPrimAPI_MakePrism prism(profile, gp_Vec(0, 0, height));
    ShapeStage output{checked_shape(prism)};
    auto origins = std::make_shared<Origins>();
    output.origins = origins;
    auto bind = [&](const std::string& key, const TopoDS_Shape& shape, const Origin& origin) {
        output.refs[key] = {shape};
        (*origins)[key] = origin;
    };
    bind("face", prism.LastShape(), {"top"});
    bind("top", prism.LastShape(), {"top"});
    bind("bottom", prism.FirstShape(), {"bottom"});
    constexpr std::array<const char*, 4> sides{"front", "right", "rear", "left"};
    constexpr std::array<const char*, 4> ids{"A", "B", "C", "D"};
    for (std::size_t index = 0; index < edges.size(); ++index) {
        std::vector<std::string> pair{ids[index], ids[(index + 1) % ids.size()]};
        std::sort(pair.begin(), pair.end());
        auto edge_name = pair[0] + "\xE2\x86\x92" + pair[1];
        auto lower = prism.FirstShape(edges[index]);
        auto upper = prism.LastShape(edges[index]);
        Origin lower_origin{"bottom edge", pair};
        Origin upper_origin{"top edge", pair};
        bind("bottom:" + edge_name, lower, lower_origin);
        bind("top:" + edge_name, upper, upper_origin);
        bind(std::string(sides[index]) + "_bottom", lower, lower_origin);
        bind(std::string(sides[index]) + "_top", upper, upper_origin);
    }
    bind("edge", output.refs.at("front_bottom").front(), origins->at("front_bottom"));
    auto started = Clock::now();
    Topology topology;
    TopExp::MapShapes(output.shape, topology);
    timing.topology_ms = millis(Clock::now() - started);
    for (const auto& [key, values] : output.refs) {
        if (values.front().IsNull() || !topology.Contains(values.front())) {
            throw std::runtime_error("Named extrusion member is outside the result topology");
        }
    }
    return output;
}

std::pair<TopoDS_Shape, NamedMembers> isolate(const ShapeStage& source) {
    BRepBuilderAPI_Copy copy(source.shape, true, false);
    auto body = checked_shape(copy, false);
    NamedMembers members;
    for (const auto& [name, originals] : source.refs) {
        auto& candidates = members[name];
        for (const auto& item : originals) {
            candidates.push_back(copy.ModifiedShape(item));
        }
    }
    return {body, std::move(members)};
}

ShapeStage propagate(const ShapeStage& source, const NamedMembers& copied, BRepBuilderAPI_MakeShape& maker,
                     FeatureSample& timing) {
    auto shape = checked_shape(maker);
    auto started = Clock::now();
    Topology topology;
    TopExp::MapShapes(shape, topology);
    timing.topology_ms = millis(Clock::now() - started);
    started = Clock::now();
    ShapeStage output{shape, {}, {}, source.origins, source.ambiguous};
    for (const auto& [name, members] : copied) {
        auto& candidates = output.refs[name];
        auto& ancestry = output.history[name];
        for (const auto& original : members) {
            auto modified = maker.Modified(original);
            auto modified_count = static_cast<std::size_t>(modified.Size());
            auto generated = static_cast<std::size_t>(maker.Generated(original).Size());
            auto unchanged = topology.Contains(original);
            if (unchanged) {
                modified.Append(original);
            }
            std::size_t accepted = 0;
            for (const auto& item : modified) {
                if (item.ShapeType() == original.ShapeType() && topology.Contains(item)) {
                    ++accepted;
                    append_unique(candidates, item);
                }
            }
            ancestry.push_back({modified_count, generated, maker.IsDeleted(original), unchanged, accepted});
        }
        if (members.size() > 1 || candidates.size() > 1) {
            output.ambiguous.insert(name);
        }
    }
    timing.history_ms = millis(Clock::now() - started);
    return output;
}

ShapeStage hole(const ShapeStage& source, FeatureSample& timing) {
    BRepAdaptor_Surface support(TopoDS::Face(source.refs.at("face").front()));
    if (support.GetType() != GeomAbs_Plane || std::abs(std::abs(support.Plane().Axis().Direction().Z()) - 1) > 1e-12) {
        throw std::runtime_error("Phase1 hole requires a horizontal face");
    }
    auto top = support.Plane().Location().Z();
    auto depth = top - bounds(source.shape)[2] + 1;
    auto cylinder = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(10, 8, top + 1), gp_Dir(0, 0, -1)), 2, depth + 1).Shape();
    auto [body, copied] = isolate(source);
    NCollection_List<TopoDS_Shape> arguments, tools;
    arguments.Append(body);
    tools.Append(cylinder);
    BRepAlgoAPI_Cut maker;
    maker.SetArguments(arguments);
    maker.SetTools(tools);
    maker.SetToFillHistory(true);
    maker.SetNonDestructive(true);
    maker.SetRunParallel(false);
    maker.Build();
    return propagate(source, copied, maker, timing);
}

ShapeStage round_edge(const ShapeStage& source, FeatureSample& timing) {
    auto [body, copied] = isolate(source);
    BRepFilletAPI_MakeFillet maker(body);
    maker.Add(2, TopoDS::Edge(copied.at("rear_top").front()));
    maker.Build();
    return propagate(source, copied, maker, timing);
}

using Stages = std::array<ShapeStage, names.size()>;
using Sample = std::array<FeatureSample, names.size()>;

Stages evaluate_plate(double width, Sample& samples) {
    Stages stages;
    auto started = Clock::now();
    stages[0] = stock(width, samples[0]);
    samples[0].wall_ms = millis(Clock::now() - started);
    started = Clock::now();
    stages[1] = hole(stages[0], samples[1]);
    samples[1].wall_ms = millis(Clock::now() - started);
    started = Clock::now();
    stages[2] = round_edge(stages[1], samples[2]);
    samples[2].wall_ms = millis(Clock::now() - started);
    for (std::size_t step = 1; step < samples.size(); ++step) {
        Topology unique;
        for (const auto& [key, values] : stages[step - 1].refs) {
            samples[step].live_refs += values.size();
            for (const auto& item : values) {
                unique.Add(item);
            }
        }
        samples[step].distinct_refs = unique.Size();
    }
    return stages;
}

void write_brep(const std::filesystem::path& path, const TopoDS_Shape& shape) {
    auto bytes = brep(shape);
    std::ofstream out(path, std::ios::binary);
    out.write(bytes.data(), bytes.size());
    if (!out) {
        throw std::runtime_error("Could not export a Phase1 reference probe B-rep");
    }
}

std::string evidence(const Stages& stages, double width, const std::filesystem::path* directory = nullptr) {
    std::ostringstream out;
    out << std::boolalpha << '[';
    for (std::size_t step = 0; step < stages.size(); ++step) {
        const auto& stage = stages[step];
        auto prefix = std::to_string(static_cast<int>(width)) + "-" + names[step];
        if (directory) {
            write_brep(*directory / (prefix + ".brep"), stage.shape);
        }
        out << (step ? "," : "") << "{\"operation\":" << std::quoted(names[step])
            << ",\"input_copies\":" << (step ? 1 : 0) << ",\"references\":{";
        std::size_t index = 0;
        for (const auto& [name, members] : stage.refs) {
            if (directory) {
                for (std::size_t j = 0; j < members.size(); ++j) {
                    write_brep(*directory / (prefix + "-" + std::to_string(index) + "-" + std::to_string(j) + ".brep"),
                               members[j]);
                }
            }
            out << (index++ ? "," : "") << std::quoted(name) << ':' << members.size();
        }
        out << "},\"history\":{";
        index = 0;
        for (const auto& [name, histories] : stage.history) {
            out << (index++ ? "," : "") << std::quoted(name) << ":[";
            for (std::size_t j = 0; j < histories.size(); ++j) {
                const auto& row = histories[j];
                out << (j ? "," : "") << "{\"modified\":" << row.modified << ",\"generated\":" << row.generated
                    << ",\"deleted\":" << row.deleted << ",\"unchanged\":" << row.unchanged
                    << ",\"accepted\":" << row.accepted << '}';
            }
            out << ']';
        }
        out << "},\"origins\":{";
        index = 0;
        for (const auto& [name, origin] : *stage.origins) {
            out << (index++ ? "," : "") << std::quoted(name) << ":[{\"feature\":\"Stock\",\"operation\":\"extrude\""
                << ",\"role\":" << std::quoted(origin.role) << ",\"entities\":[";
            for (std::size_t j = 0; j < origin.entities.size(); ++j) {
                out << (j ? "," : "") << std::quoted(origin.entities[j]);
            }
            out << "]}]";
        }
        out << "},\"ambiguous\":[";
        index = 0;
        for (const auto& name : stage.ambiguous) {
            out << (index++ ? "," : "") << std::quoted(name);
        }
        out << "]}";
    }
    out << ']';
    return out.str();
}

using ByteEvidence = std::vector<std::string>;

ByteEvidence exact_bytes(const Stages& stages) {
    ByteEvidence shapes;
    for (const auto& stage : stages) {
        shapes.push_back(brep(stage.shape));
        for (const auto& [key, members] : stage.refs) {
            for (const auto& item : members) {
                shapes.push_back(brep(item));
            }
        }
    }
    return shapes;
}

int run(const std::filesystem::path& directory) {
    std::filesystem::create_directories(directory);
    std::array<std::string, body_count> reference;
    std::array<ByteEvidence, body_count> geometry;
    std::cout << std::setprecision(std::numeric_limits<double>::max_digits10)
              << "{\"allocator\":" << opus_allocator_probe::inspect().json() << ",\"fixtures\":{";
    for (std::size_t index = 0; index < body_count; ++index) {
        auto width = static_cast<int>(41 + index);
        Sample warmup;
        auto stages = evaluate_plate(width, warmup);
        reference[index] = evidence(stages, width, &directory);
        geometry[index] = exact_bytes(stages);
        std::cout << (index ? "," : "") << '"' << width << "\":" << reference[index];
    }
    std::cout << '}';
#ifdef _WIN32
    json_runtime("");
#endif
    std::cout << '}' << std::endl;
    std::string command;
    while (std::getline(std::cin, command)) {
        if (command == "stop") {
            return 0;
        }
        std::istringstream input(command);
        std::array<int, body_count> order;
        std::set<int> seen;
        for (auto& width : order) {
            if (!(input >> width) || width < 41 || width > 48 || !seen.insert(width).second) {
                throw std::runtime_error("Phase1 reference probe requires one order of the eight registered widths");
            }
        }
        std::cout << '[';
        for (std::size_t position = 0; position < order.size(); ++position) {
            auto width = order[position];
            Sample samples;
            auto stages = evaluate_plate(width, samples);
            if (evidence(stages, width) != reference[width - 41] || exact_bytes(stages) != geometry[width - 41]) {
                throw std::runtime_error("A repeated Phase1 native sample changed a body or reference");
            }
            std::cout << (position ? "," : "") << "{\"width_mm\":" << width << ",\"features\":{";
            for (std::size_t step = 0; step < samples.size(); ++step) {
                const auto& row = samples[step];
                std::cout << (step ? "," : "") << std::quoted(names[step])
                          << ":{\"wall_ms\":" << row.wall_ms << ",\"topology_ms\":" << row.topology_ms
                          << ",\"history_ms\":" << row.history_ms << ",\"live_refs\":" << row.live_refs
                          << ",\"distinct_refs\":" << row.distinct_refs << '}';
            }
            std::cout << "}}";
        }
        std::cout << ']' << std::endl;
    }
    return 0;
}
} // namespace opus_reference_probe
