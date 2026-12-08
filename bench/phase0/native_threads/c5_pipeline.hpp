#pragma once

#ifdef _WIN32

namespace opus_c5_pipeline {

using opus_scale_probe::qpc;
using opus_c4_probe::hash_bytes;
using opus_c4_probe::validation_policy;

std::string file_bytes(const std::filesystem::path& path) {
    std::ifstream input(path, std::ios::binary | std::ios::ate);
    auto length = input.tellg();
    if (length <= 0 || static_cast<std::uint64_t>(length) > (1ULL << 30)) {
        throw std::runtime_error("Failed to read the loaded executable or OCCT module");
    }
    std::string bytes(static_cast<std::size_t>(length), '\0');
    input.seekg(0);
    input.read(bytes.data(), static_cast<std::streamsize>(bytes.size()));
    if (!input) throw std::runtime_error("Incomplete loaded binary fingerprint");
    return bytes;
}

struct Identity {
    std::string executable;
    std::vector<std::pair<std::string, std::string>> kernel;

    std::string token() const {
        std::string source = executable;
        for (const auto& entry : kernel) source += '\n' + entry.first + ' ' + entry.second;
        return hash_bytes(source);
    }
};

struct LoadedIdentity {
    Identity identity;
    std::filesystem::path executable;
    std::vector<std::filesystem::path> libraries;
};

LoadedIdentity loaded_identity() {
    std::array<wchar_t, 32768> path{};
    auto length = GetModuleFileNameW(nullptr, path.data(), static_cast<DWORD>(path.size()));
    if (!length || length >= path.size()) throw std::runtime_error("Cannot locate the worker executable");
    LoadedIdentity ready;
    ready.executable = std::filesystem::path(std::wstring_view(path.data(), length));
    ready.identity.executable = hash_bytes(file_bytes(ready.executable));
    HANDLE modules = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE, GetCurrentProcessId());
    if (modules == INVALID_HANDLE_VALUE) throw std::runtime_error("Cannot enumerate loaded kernel modules");
    MODULEENTRY32W module{};
    module.dwSize = sizeof(module);
    for (BOOL have = Module32FirstW(modules, &module); have; have = Module32NextW(modules, &module)) {
        if (std::wstring_view(module.szModule).starts_with(L"TK")) ready.libraries.emplace_back(module.szExePath);
    }
    CloseHandle(modules);
    std::sort(ready.libraries.begin(), ready.libraries.end());
    if (ready.libraries.empty()) throw std::runtime_error("No loaded OCCT kernel libraries for the cache identity");
    for (const auto& library : ready.libraries) {
        ready.identity.kernel.emplace_back(library.filename().string(), hash_bytes(file_bytes(library)));
    }
    return ready;
}

struct CacheKey {
    opus_c4_worker_cache::Key body;
    std::string engine;
    bool operator==(const CacheKey&) const = default;
};

class Cache {
public:
    bool contains(const CacheKey& key) {
        auto found = std::find(keys_.begin(), keys_.end(), key);
        if (found == keys_.end()) return false;
        keys_.splice(keys_.begin(), keys_, found);
        return true;
    }
    void forget(const CacheKey& key) { keys_.remove(key); }
    void remember(CacheKey key) {
        keys_.push_front(std::move(key));
        if (keys_.size() > body_count) keys_.pop_back();
    }
private:
    std::list<CacheKey> keys_;
};

void print_identity(const Identity& identity, bool executable_miss, bool library_miss) {
    std::cout << "{\"executable\":" << std::quoted(identity.executable) << ",\"kernel\":{";
    for (std::size_t i = 0; i < identity.kernel.size(); ++i) {
        const auto& file = identity.kernel[i];
        std::cout << (i ? "," : "") << std::quoted(file.first) << ':' << std::quoted(file.second);
    }
    std::cout << "},\"engine\":" << std::quoted(identity.token()) << ",\"changed_executable_miss\":" << executable_miss
              << ",\"changed_library_miss\":" << library_miss << '}' << std::endl;
}

void verify_identity(const LoadedIdentity& loaded) {
    auto executable_change = loaded.identity;
    auto executable_bytes = file_bytes(loaded.executable);
    executable_bytes.back() ^= 1;
    executable_change.executable = hash_bytes(executable_bytes);
    auto library_change = loaded.identity;
    auto library_bytes = file_bytes(loaded.libraries.front());
    library_bytes.back() ^= 1;
    library_change.kernel.front().second = hash_bytes(library_bytes);
    Cache cache;
    constexpr std::string_view fixture = "identity-control";
    opus_c4_worker_cache::Key body{hash_bytes("unchanged positive-control body"), 31, fixture, validation_policy};
    CacheKey unchanged{body, loaded.identity.token()};
    cache.remember(unchanged);
    const bool executable_miss = !cache.contains({body, executable_change.token()});
    const bool library_miss = !cache.contains({body, library_change.token()});
    if (!executable_miss || !library_miss || !cache.contains(unchanged)) {
        throw std::runtime_error("Changing a loaded binary digest did not invalidate the cache key");
    }
    print_identity(loaded.identity, executable_miss, library_miss);
}

std::size_t pin_worker(const char* core) {
    auto cpu = std::stoul(core);
    if (!SetProcessAffinityMask(GetCurrentProcess(), opus_scale_probe::cpu_mask(cpu))) {
        throw std::runtime_error("Cannot pin pipeline worker to its physical CPU");
    }
    return cpu;
}

int producer(int argc, char** argv) {
    if (argc != 5 || _setmode(_fileno(stdout), _O_BINARY) < 0) {
        throw std::runtime_error("Use --c5-cache-producer event logical-CPU generation");
    }
    auto cpu = pin_worker(argv[3]);
    const auto generation = std::stoull(argv[4]);
    auto builder = opus_c3_probe::builder();
    if (builder != opus_c3_probe::plate150 && builder != opus_c3_probe::compound150) {
        throw std::runtime_error("C5 cache producer needs the plate or compound");
    }
    auto pieces = builder == opus_c3_probe::plate150 ? 1U : 8U;
    std::string_view route = pieces == 1 ? "plate150" : "compound";
    auto identity = loaded_identity();
    auto token = identity.identity.token();
    opus_scale_probe::StartGate gate(argv[2]);
    Cache cache;
    opus_publication_probe::ready({});
    verify_identity(identity);
    std::string line;
    while (std::getline(std::cin, line) && line != "stop") {
        std::istringstream input(line);
        auto slot = opus_scale_probe::read_width(input);
        std::uint64_t request;
        int cold;
        if (!(input >> request >> cold) || (cold != 0 && cold != 1)) throw std::runtime_error("Invalid digest-cache request");
        std::cout << "{\"waiting\":true}" << std::endl;
        gate.wait();
        auto started = qpc();
        auto cycles = opus_pool_probe::thread_cycles();
        double width = static_cast<double>(1200 + 2 * slot);
        auto stage = opus_c3_probe::drilled_stage(width, pieces);
        std::string bytes, digest;
        bool hit = false;
        std::uint64_t validation = 0;
        auto witness = opus_c3_probe::validated_measure(stage, width, pieces, [&](const auto& body) {
            bytes = brep(body);
            digest = hash_bytes(bytes);
            CacheKey key{{digest, bytes.size(), route, validation_policy}, token};
            if (cold) cache.forget(key);
            hit = cache.contains(key);
            if (hit) return true;
            auto checking = qpc();
            bool valid = BRepCheck_Analyzer(body).IsValid();
            validation = qpc() - checking;
            if (!valid) return false;
            if (brep(body) != bytes) throw std::runtime_error("Validation changed the next worker's certified bytes");
            cache.remember(std::move(key));
            return true;
        });
        auto exact = qpc();
        opus_publication_probe::StageTopology shapes;
        TopExp::MapShapes(stage.shape, shapes);
        opus_publication_probe::MemberBindings bindings{};
        for (std::size_t i = 0; i < bindings.size(); ++i) {
            const auto& member = stage.references[i];
            bindings[i] = {shapes.FindIndex(member), static_cast<int>(member.Orientation())};
            if (bindings[i].first <= 0) throw std::runtime_error("Cached producer lost a named member");
        }
        auto attested = qpc();
        std::cout << "{\"bytes\":" << bytes.size() << ",\"width\":" << slot + 41 << ",\"request\":" << request
                  << ",\"generation\":" << generation << ",\"pid\":" << GetCurrentProcessId()
                  << ",\"validation_policy\":" << std::quoted(std::string(validation_policy)) << ",\"validated\":true"
                  << ",\"sha256\":" << std::quoted(digest) << ",\"cache_hit\":" << hit << ",\"validation_qpc\":" << validation
                  << ",\"attested\":" << attested << ",\"lanes\":[{\"core\":" << cpu << ",\"start\":" << started << ",\"end\":"
                  << exact << ",\"thread_cycles\":" << opus_pool_probe::thread_cycles() - cycles << "}],\"bindings\":[["
                  << bindings[0].first << ',' << bindings[0].second << "],[" << bindings[1].first << ',' << bindings[1].second
                  << "]],\"witness\":";
        json_witness({stage.shape, witness, stage.history, {}}, slot + 41);
        std::cout << "}\n";
        std::cout.write(bytes.data(), bytes.size());
        std::cout.flush();
    }
    return 0;
}

int consumer(int argc, char** argv) {
    if (argc != 3 || _setmode(_fileno(stdin), _O_BINARY) < 0) throw std::runtime_error("Use --c5-consumer logical-CPU");
    pin_worker(argv[2]);
    opus_publication_probe::ready({});
    std::string line;
    while (std::getline(std::cin, line) && line != "stop") {
        std::istringstream command(line);
        std::uint64_t request;
        std::size_t length, slot, solids;
        std::string digest;
        std::array<std::string, 2> named_digests;
        opus_publication_probe::MemberBindings bindings{};
        double original_volume;
        if (!(command >> request >> slot >> length >> digest >> solids >> original_volume
              >> bindings[0].first >> bindings[0].second >> named_digests[0]
              >> bindings[1].first >> bindings[1].second >> named_digests[1]) || length == 0 || length > (16U << 20)) {
            throw std::runtime_error("Invalid consumer frame");
        }
        std::string bytes(length, '\0');
        std::cin.read(bytes.data(), static_cast<std::streamsize>(bytes.size()));
        auto received = qpc();
        if (!std::cin || digest != hash_bytes(bytes)) throw std::runtime_error("Consumer did not receive the exact producer bytes");
        std::istringstream payload(std::move(bytes));
        TopoDS_Shape body;
        BRep_Builder brep_builder;
        BRepTools::Read(body, payload, brep_builder);
        if (body.IsNull()) throw std::runtime_error("Consumer could not parse the validated B-rep");
        auto decoded = qpc();
        opus_publication_probe::StageTopology topology;
        TopExp::MapShapes(body, topology);
        const std::array kind{TopAbs_FACE, TopAbs_EDGE};
        for (std::size_t i = 0; i < bindings.size(); ++i) {
            auto [ordinal, orientation] = bindings[i];
            if (ordinal <= 0 || ordinal > topology.Size() || orientation < 0 || orientation > 3) {
                throw std::runtime_error("Invalid consumer named-reference ordinal");
            }
            auto shape = topology.FindKey(ordinal).Oriented(static_cast<TopAbs_Orientation>(orientation));
            if (shape.ShapeType() != kind[i] || named_digests[i] != hash_bytes(brep(shape))) {
                throw std::runtime_error("Consumer decoded different named references");
            }
        }
        // A genuine late through hole on the first plate, away from the original three hole rows.
        constexpr double radius = 1.5;
        gp_Ax2 axis(gp_Pnt(600, 10, 13), gp_Dir(0, 0, -1));
        NCollection_List<TopoDS_Shape> arguments, tools;
        arguments.Append(body);
        tools.Append(BRepPrimAPI_MakeCylinder(axis, radius, 14).Shape());
        BRepAlgoAPI_Cut cut;
        cut.SetArguments(arguments);
        cut.SetTools(tools);
        cut.SetNonDestructive(true);
        cut.SetRunParallel(false);
        auto operation_start = qpc();
        cut.Build();
        auto operation_done = qpc();
        if (!cut.IsDone() || cut.Shape().IsNull()) throw std::runtime_error("Consumer's actual follow-up cut failed");
        GProp_GProps properties;
        BRepGProp::VolumeProperties(cut.Shape(), properties);
        opus_publication_probe::StageTopology components;
        TopExp::MapShapes(cut.Shape(), TopAbs_SOLID, components);
        double expected = original_volume - std::numbers::pi * radius * radius * 12;
        if (std::abs(properties.Mass() - expected) > 1e-4 || static_cast<std::size_t>(components.Size()) != solids) {
            throw std::runtime_error("Consumer follow-up cut changed an unexpected volume or solid count");
        }
        std::cout << "{\"request\":" << request << ",\"slot\":" << slot << ",\"digest\":" << std::quoted(digest)
                  << ",\"received\":" << received << ",\"decoded\":" << decoded << ",\"operation_start\":" << operation_start
                  << ",\"operation_done\":" << operation_done << ",\"volume\":" << properties.Mass()
                  << ",\"solids\":" << components.Size() << '}' << std::endl;
    }
    return 0;
}

} // namespace opus_c5_pipeline
#endif
