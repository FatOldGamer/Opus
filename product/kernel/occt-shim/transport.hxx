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
constexpr uint32_t version = 0x4f505302;
constexpr uint32_t with_bores = 0x4f505303;
struct Writer {
    std::ostringstream stream{std::ios::binary};
    BinTools_ShapeSet shapes;

    template <class T> void scalar(T x) {
        static_assert(std::is_arithmetic_v<T>);
        stream.write(reinterpret_cast<const char *>(&x), sizeof(x));
    }

    void write(const OpusShape &body) {
        stream.exceptions(std::ios::badbit | std::ios::failbit);
        scalar(body.bores.empty() ? version : with_bores);
        shapes.SetWithTriangles(true);
        shapes.SetWithNormals(false);
        shapes.SetFormatNb(BinTools_FormatVersion_CURRENT);
        shapes.Add(body.shape);
        if (body.support) {
            shapes.Add(body.support->solid);
            for (const auto &cap : body.support->caps)
                shapes.Add(cap);
        }
        shapes.Write(stream);
        shapes.Write(body.shape, stream);
        scalar(body.stock_height);
        scalar(uint8_t(body.localized));
        scalar(uint8_t(bool(body.support)));
        if (body.support) {
            shapes.Write(body.support->solid, stream);
            for (const auto &cap : body.support->caps)
                shapes.Write(cap, stream);
            scalar(body.support->profile.size());
            for (auto point : body.support->profile) {
                scalar(point.x);
                scalar(point.y);
            }
        }
        scalar(body.members.size());
        for (const auto &member : body.members)
            shapes.Write(member, stream);
        scalar(body.topology.size());
        for (auto item : body.topology)
            scalar(item);
        if (!body.bores.empty()) {
            scalar(body.bores.size());
            for (const auto &row : body.bores)
                for (auto value : row)
                    scalar(value);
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

    void read(OpusShape &body) {
        const auto format = scalar<uint32_t>();
        if (format != version && format != with_bores)
            throw std::runtime_error("invalid capsule version");
        shapes.SetWithTriangles(true);
        shapes.Read(stream);
        read_shape(body.shape);
        body.stock_height = scalar<double>();
        body.localized = scalar<uint8_t>() != 0;
        if (scalar<uint8_t>()) {
            auto support = std::make_shared<Support>();
            read_shape(support->solid);
            for (auto &cap : support->caps)
                read_shape(cap);
            support->profile.resize(count());
            for (auto &point : support->profile) {
                point.x = scalar<double>();
                point.y = scalar<double>();
            }
            body.support = std::move(support);
        }
        ShapeIndex index;
        TopExp::MapShapes(body.shape, index);
        if (count() != size_t(index.Size()))
            throw std::runtime_error("changed member count");
        body.members = in_order(index);
        for (const auto &member : body.members) {
            TopoDS_Shape original;
            read_shape(original);
            if (!original.IsEqual(member))
                throw std::runtime_error("changed member order");
        }
        body.topology.resize(count());
        for (auto &item : body.topology)
            item = scalar<size_t>();
        if (format == with_bores) {
            const auto n = count();
            if (!n || n > 256)
                throw std::runtime_error("invalid capsule bore count");
            body.bores.resize(n);
            for (auto &row : body.bores)
                for (auto &value : row) {
                    value = scalar<double>();
                    if (!std::isfinite(value))
                        throw std::runtime_error("invalid capsule bore data");
                }
        }
        if (stream.tellg() != std::streampos(limit))
            throw std::runtime_error("trailing capsule bytes");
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
