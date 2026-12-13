#include "box.h"
#include <BRepPrimAPI_MakeBox.hxx>
#include <BRepTools.hxx>
#include <Standard_Version.hxx>
#include <cmath>
#include <cstring>
#include <locale>
#include <new>
#include <sstream>

static_assert(OCC_VERSION_MAJOR == 8 && OCC_VERSION_MINOR == 0 && OCC_VERSION_MAINTENANCE == 1);

int opus_box_brep(double dx, double dy, double dz, OpusBytes *out) {
    if (!out)
        return 1;
    *out = {};
    if (!(std::isfinite(dx) && std::isfinite(dy) && std::isfinite(dz) && dx > 0 && dy > 0 &&
          dz > 0))
        return 1;
    try {
        BRepPrimAPI_MakeBox box(dx, dy, dz);
        std::ostringstream stream;
        stream.imbue(std::locale::classic());
        BRepTools::Write(box.Shape(), stream);
        const auto bytes = stream.str();
        if (!stream || bytes.empty())
            return 2;
        auto *data = new uint8_t[bytes.size()];
        std::memcpy(data, bytes.data(), bytes.size());
        *out = {data, bytes.size()};
        return 0;
    } catch (const std::bad_alloc &) {
        return 3;
    } catch (...) {
        return 2;
    }
}

void opus_bytes_free(OpusBytes bytes) { delete[] bytes.data; }
