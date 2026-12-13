// Exercise the C ownership boundary directly, without Rust or Python wrappers.
#include "box.h"
#include "part.h"
#include "worker.h"
#include <cmath>
#include <cstdio>
#include <cstring>
#include <numbers>
#include <stdexcept>
#include <string_view>

namespace {
void check(bool ok, const char *what) {
    if (!ok)
        throw std::runtime_error(what);
}

struct Bytes {
    OpusBytes value{};
    Bytes() = default;
    Bytes(const Bytes &) = delete;
    Bytes &operator=(const Bytes &) = delete;
    ~Bytes() { opus_bytes_free(value); }
    bool matches(const Bytes &other) const {
        return value.size && value.size == other.value.size && value.data && other.value.data &&
               std::memcmp(value.data, other.value.data, value.size) == 0;
    }
};

struct Shape {
    OpusShape *value = nullptr;
    Shape() = default;
    Shape(const Shape &) = delete;
    Shape &operator=(const Shape &) = delete;
    ~Shape() { opus_shape_free(value); }
};

void test_geometry() {
    Bytes box;
    check(opus_box_brep(-1, 2, 3, &box.value) == 1 && !box.value.data && !box.value.size,
          "invalid box");
    check(opus_box_brep(1, 2, 3, &box.value) == 0 && box.value.data && box.value.size, "box");

    constexpr OpusPoint corners[] = {{0, 0}, {48, 0}, {48, 24}, {0, 24}};
    constexpr OpusPoint holes[] = {{10, 8}, {28, 8}};
    Shape plate, first, full, local;
    check(opus_sweep(corners, 4, 10, 0, &plate.value) == 0, "extrude");
    check(opus_holes(plate.value, holes, 1, 4, 0, 1, &first.value) == 0, "first hole");
    check(opus_cut(first.value, holes + 1, 1, 4, 0, 1, 0, &full.value) == 0, "full cut");
    check(opus_cut(first.value, holes + 1, 1, 4, 0, 1, 1, &local.value) == 0, "local cut");
    check(!opus_localized_cut(full.value) && opus_localized_cut(local.value), "cut routes");

    Bytes left, right, refs, other_refs, cylinders;
    check(opus_serialize(full.value, &left.value) == 0 &&
              opus_serialize(local.value, &right.value) == 0 && left.matches(right),
          "B-rep");
    check(opus_ports(full.value, &refs.value) == 0 &&
              opus_ports(local.value, &other_refs.value) == 0 && refs.matches(other_refs),
          "reference ports");
    OpusMeasure m{};
    check(opus_measure(local.value, &m, &cylinders.value) == 0 && m.valid && m.solids == 1 &&
              m.faces == 8 && cylinders.value.size == 6 * sizeof(double) &&
              std::abs(m.volume - (11520 - 80 * std::numbers::pi)) < 1e-6,
          "plate with two holes");

    int valid = 0;
    const int limit = opus_max_validation_threads();
    check(opus_validate(local.value, limit + 1, &valid) == 1, "invalid budget");
    const auto previous = opus_set_cancel({[](const void *) { return 1; }, nullptr});
    const int status = opus_validate(local.value, limit, &valid);
    opus_set_cancel(previous);
    check(status == 2 && !valid, "cancel validation");
    check(opus_validate(local.value, limit, &valid) == 0 && valid, "resume validation");
}
} // namespace

int main(int argc, char **argv) try {
    check(argc == 2, "expected stock or worker");
    const std::string_view mode(argv[1]);
    const bool worker = mode == "worker";
    check(worker || mode == "stock", "invalid variant");
    check(opus_worker_enter() == (worker ? 0 : 1), "unexpected TKernel");
    if (worker)
        check(opus_worker_enter() == 2, "nested worker");
    test_geometry();
    if (worker)
        opus_worker_leave();
    OpusWorkerStats stats{};
    check(opus_worker_stats(&stats) == (worker ? 0 : 1) && !stats.current_id &&
              stats.created == stats.released && stats.created == (worker ? 1u : 0u),
          "worker lease");
    std::printf("Shim checks passed (%s)\n", argv[1]);
    return 0;
} catch (const std::exception &error) {
    std::fprintf(stderr, "Shim failure: %s\n", error.what());
    return 1;
}
