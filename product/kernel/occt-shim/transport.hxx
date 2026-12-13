// Private in-process transport between owner lanes. This is not a storage format.
// One ShapeSet retains shared surfaces, orientation and locations inside a new
// copy. Making a temporary compound instead would clear Free on the live inputs.
#include <BinTools_FormatVersion.hxx>
#include <BinTools_ShapeSet.hxx>
#include <cstdint>
#include <stdexcept>
#include <type_traits>

namespace {
namespace transfer {
constexpr uint32_t version = 0x4f505301;
struct Writer {
    std::ostringstream stream{std::ios::binary};
    BinTools_ShapeSet shapes;

    template <class T> void scalar(T x) {
        static_assert(std::is_arithmetic_v<T>);
        stream.write(reinterpret_cast<const char *>(&x), sizeof(x));
    }

    void members(const OpusShape::Members &items) {
        scalar(items.size());
        for (auto [index, orientation] : items) {
            scalar(index);
            scalar(orientation);
        }
    }

    void write(const OpusShape &body) {
        stream.exceptions(std::ios::badbit | std::ios::failbit);
        scalar(version);
        shapes.SetWithTriangles(true);
        shapes.SetWithNormals(false);
        shapes.SetFormatNb(BinTools_FormatVersion_CURRENT);
        shapes.Add(body.shape);
        if (body.support) {
            shapes.Add(body.support->solid);
            shapes.Add(body.support->top);
        }
        for (const auto &refs : body.refs)
            for (const auto &ref : refs)
                shapes.Add(ref);
        shapes.Write(stream);
        shapes.Write(body.shape, stream);
        scalar(body.stock_height);
        scalar(uint8_t(body.localized));
        scalar(uint8_t(bool(body.support)));
        if (body.support) {
            shapes.Write(body.support->solid, stream);
            shapes.Write(body.support->top, stream);
            scalar(body.support->profile.size());
            for (auto point : body.support->profile) {
                scalar(point.x);
                scalar(point.y);
            }
        }
        for (const auto &refs : body.refs) {
            scalar(refs.size());
            for (const auto &ref : refs)
                shapes.Write(ref, stream);
        }
        for (const auto &changes : body.history) {
            scalar(changes.size());
            for (const auto &change : changes) {
                scalar(uint8_t(change.deleted));
                scalar(uint8_t(change.retained));
                members(change.modified);
                members(change.generated);
            }
        }
    }
};

struct Reader {
    std::istringstream stream;
    BinTools_ShapeSet shapes;
    const size_t limit;

    Reader(const uint8_t *src, size_t size)
        : stream(std::string(reinterpret_cast<const char *>(src), size), std::ios::binary),
          limit(size) {
        stream.exceptions(std::ios::badbit | std::ios::failbit);
    }

    template <class T> T scalar() {
        static_assert(std::is_arithmetic_v<T>);
        T value{};
        stream.read(reinterpret_cast<char *>(&value), sizeof(value));
        return value;
    }

    size_t count() {
        const auto n = scalar<size_t>();
        if (n > limit)
            throw std::runtime_error("invalid capsule count");
        return n;
    }

    void read_shape(TopoDS_Shape &s) {
        shapes.ReadSubs(s, stream, shapes.NbShapes());
        if (s.IsNull())
            throw std::runtime_error("missing capsule shape");
    }

    void members(OpusShape::Members &items) {
        items.resize(count());
        for (auto &item : items) {
            item[0] = scalar<size_t>();
            item[1] = scalar<size_t>();
        }
    }

    void read(OpusShape &body) {
        if (scalar<uint32_t>() != version)
            throw std::runtime_error("invalid capsule version");
        shapes.SetWithTriangles(true);
        shapes.Read(stream);
        read_shape(body.shape);
        body.stock_height = scalar<double>();
        body.localized = scalar<uint8_t>() != 0;
        if (scalar<uint8_t>()) {
            auto support = std::make_shared<Support>();
            read_shape(support->solid);
            read_shape(support->top);
            support->profile.resize(count());
            for (auto &point : support->profile) {
                point.x = scalar<double>();
                point.y = scalar<double>();
            }
            body.support = std::move(support);
        }
        for (auto &refs : body.refs) {
            refs.resize(count());
            for (auto &ref : refs)
                read_shape(ref);
        }
        for (auto &changes : body.history) {
            changes.resize(count());
            for (auto &change : changes) {
                change.deleted = scalar<uint8_t>() != 0;
                change.retained = scalar<uint8_t>() != 0;
                members(change.modified);
                members(change.generated);
            }
        }
        if (stream.tellg() != std::streampos(limit))
            throw std::runtime_error("trailing capsule bytes");
        retain_edges(body);
    }
};
} // namespace transfer
} // namespace

int opus_freeze(const OpusShape *base, OpusBytes *out) {
    if (!out)
        return 1;
    *out = {};
    if (!base)
        return 1;
    return guarded([&] {
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        transfer::Writer writer;
        writer.write(*base);
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        const auto data = std::move(writer.stream).str();
        bytes(data.data(), data.size(), out);
        return 0;
    });
}

int opus_thaw(const uint8_t *data, size_t size, OpusShape **out) {
    if (!out)
        return 1;
    *out = nullptr;
    if (!data || size < sizeof(transfer::version))
        return 1;
    return guarded([&] {
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        auto body = std::make_unique<OpusShape>();
        transfer::Reader(data, size).read(*body);
        if (cancel.poll && cancel.poll(cancel.context))
            return 2;
        *out = body.release();
        return 0;
    });
}
