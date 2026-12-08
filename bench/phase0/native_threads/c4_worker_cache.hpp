#pragma once

#ifdef _WIN32
#include <list>

namespace opus_c4_worker_cache {

using opus_publication_probe::qpc;

struct Key {
    std::string digest;
    std::size_t size;
    std::string_view route;
    std::string_view policy;

    bool operator==(const Key&) const = default;
};

struct Proof {
    std::string bytes;
    std::string digest;
    bool cache_hit = false;
    bool ran_full_validation = false;
    bool valid = false;
    bool evicted = false;
    std::uint64_t full_validation_qpc = 0;
};

class ValidityCache {
public:
    ValidityCache(std::size_t capacity, std::string_view route) : capacity_(capacity), route_(route) {}

    Proof certify(const TopoDS_Shape& shape) {
        // The serialized bytes and the checked shape come from this same
        // private candidate. Callers cannot supply a digest or a prior result.
        Proof proof;
        proof.bytes = brep(shape);
        proof.digest = opus_c4_probe::hash_bytes(proof.bytes);
        Key key{proof.digest, proof.bytes.size(), route_, opus_c4_probe::validation_policy};
        auto found = std::find(valid_.begin(), valid_.end(), key);
        if (found != valid_.end()) {
            valid_.splice(valid_.begin(), valid_, found);
            proof.cache_hit = proof.valid = true;
            return proof;
        }
        auto started = qpc();
        proof.ran_full_validation = true;
        proof.valid = BRepCheck_Analyzer(shape).IsValid();
        proof.full_validation_qpc = qpc() - started;
        if (proof.valid && brep(shape) != proof.bytes) {
            throw std::runtime_error("Validation changed the serialized body before publication");
        }
        if (proof.valid && capacity_) {
            valid_.push_front(std::move(key));
            if (valid_.size() > capacity_) {
                valid_.pop_back();
                proof.evicted = true;
            }
        }
        return proof;
    }

    std::size_t size() const { return valid_.size(); }

private:
    std::size_t capacity_;
    std::string_view route_;
    std::list<Key> valid_;
};

void print_proof(const Proof& proof, const ValidityCache& cache) {
    std::cout << ",\"sha256\":" << std::quoted(proof.digest) << ",\"cache_hit\":" << proof.cache_hit
              << ",\"ran_full_validation\":" << proof.ran_full_validation << ",\"validated\":" << proof.valid
              << ",\"full_validation_qpc\":" << proof.full_validation_qpc << ",\"evicted\":" << proof.evicted
              << ",\"cache_entries\":" << cache.size();
}

int worker(int argc, char** argv) {
    if (argc != 4 || _setmode(_fileno(stdout), _O_BINARY) < 0) {
        throw std::runtime_error("Use --c4-worker-cache logical-CPU capacity");
    }
    auto cpu = std::stoul(argv[2]);
    auto capacity = std::stoul(argv[3]);
    if (capacity > 64 || !SetProcessAffinityMask(GetCurrentProcess(), opus_scale_probe::cpu_mask(cpu))) {
        throw std::runtime_error("Invalid worker cache capacity or physical core");
    }
    auto build = opus_c3_probe::builder();
    if (build != opus_c3_probe::plate150 && build != opus_c3_probe::compound150) {
        throw std::runtime_error("Choose the 150-hole plate or the compound for the worker cache probe");
    }
    auto copies = build == opus_c3_probe::plate150 ? 1U : 8U;
    std::string_view route = copies == 1 ? "plate150" : "compound";
    ValidityCache cache(capacity, route);
    opus_publication_probe::ready({});

    std::string command;
    while (std::getline(std::cin, command) && command != "stop") {
        std::istringstream input(command);
        std::string opcode;
        if (!(input >> opcode) || (opcode != "body" && opcode != "damage")) {
            throw std::runtime_error("Choose body or damage in the worker cache probe");
        }
        auto slot = opus_scale_probe::read_width(input);
        auto started = qpc();
        auto width = static_cast<double>(1200 + 2 * slot);
        auto stage = opus_c3_probe::drilled_stage(width, copies);
        if (opcode == "damage") {
            std::cout << "{\"width\":" << slot + 41 << ",\"damages\":[";
            for (std::size_t i = 0; i < opus_c4_probe::damages.size(); ++i) {
                auto body = opus_c4_probe::damaged(stage.shape, i, copies > 1 && i % 2 == 1);
                auto proof = cache.certify(body);
                std::cout << (i ? "," : "") << "{\"mutation\":" << std::quoted(opus_c4_probe::damages[i]) << ",\"bytes\":0";
                print_proof(proof, cache);
                std::cout << '}';
            }
            std::cout << "]}" << std::endl;
            continue;
        }

        Proof proof;
        auto witness = opus_c3_probe::validated_measure(stage, width, copies, [&](const auto& shape) {
            proof = cache.certify(shape);
            return proof.valid;
        });
        opus_publication_probe::StageTopology shapes;
        TopExp::MapShapes(stage.shape, shapes);
        opus_publication_probe::MemberBindings bindings{};
        for (std::size_t i = 0; i < bindings.size(); ++i) {
            const auto& member = stage.references[i];
            bindings[i] = {shapes.FindIndex(member), static_cast<int>(member.Orientation())};
            if (bindings[i].first <= 0) throw std::runtime_error("Named member missing from cached-validity body");
        }
        auto completed = qpc();
        std::cout << "{\"bytes\":" << proof.bytes.size() << ",\"width\":" << slot + 41 << ",\"route\":"
                  << std::quoted(std::string(route)) << ",\"validation_policy\":"
                  << std::quoted(std::string(opus_c4_probe::validation_policy)) << ",\"whole_worker_qpc\":"
                  << completed - started;
        print_proof(proof, cache);
        std::cout << ",\"bindings\":[[" << bindings[0].first << ',' << bindings[0].second << "],["
                  << bindings[1].first << ',' << bindings[1].second << "]],\"witness\":";
        json_witness({stage.shape, witness, stage.history, {}}, slot + 41);
        std::cout << "}\n";
        std::cout.write(proof.bytes.data(), proof.bytes.size());
        std::cout.flush();
    }
    return 0;
}

} // namespace opus_c4_worker_cache
#endif
