"""Index and metric checks on an oriented triangle soup. No CAD inputs or calls."""
import json
import math
from pathlib import Path

import numpy as np


def edge_counts(tri):
    """Undirected multiplicity and directed opposition. Corners are half edges."""
    start = tri.ravel()
    end = tri[:, [1, 2, 0]].ravel()
    low = np.minimum(start, end).astype(np.uint64)
    key = (low << 32) | np.maximum(start, end).astype(np.uint64)
    del low
    order = np.argsort(key, kind="stable").astype(np.int32)
    sorted_keys = key[order]
    del key
    first = np.r_[0, np.flatnonzero(sorted_keys[1:] != sorted_keys[:-1]) + 1, len(order)]
    multiplicity = np.diff(first)
    boundary = int(np.count_nonzero(multiplicity == 1))
    nonmanifold = int(np.count_nonzero(multiplicity > 2))
    pairs = first[:-1][multiplicity == 2]
    conflict = int(np.count_nonzero(start[order[pairs]] == start[order[pairs+1]]))
    result = dict(edges=len(multiplicity), boundary=boundary, nonmanifold=nonmanifold,
                  winding_conflicts=conflict, split_fans=None)
    if boundary or nonmanifold or conflict:
        return result

    # Crossing an edge to its twin and advancing a corner stays at the same
    # vertex. Exactly one orbit per used vertex is required, including pinches.
    del sorted_keys, pairs, first, multiplicity, end
    twin = np.empty_like(order)
    twin[order[0::2]] = order[1::2]
    twin[order[1::2]] = order[0::2]
    del order
    nxt = twin + np.where(twin % 3 == 2, np.int32(-2), np.int32(1))
    del twin
    roots = np.arange(len(nxt), dtype=np.int32)
    for _ in range(len(nxt).bit_length()):
        lower = roots[nxt]
        if not (lower < roots).any():
            break
        np.minimum(roots, lower, out=roots)
        nxt = nxt[nxt]
    reps = roots == np.arange(len(nxt), dtype=np.int32)
    _, counts = np.unique(start[reps], return_counts=True)
    result["split_fans"] = int(np.count_nonzero(counts > 1))
    return result


def compare(value, reference, tolerance):
    if reference is None or not math.isfinite(reference) or reference <= 0:
        return None, None
    relative = abs(value - reference) / reference
    return value > 0 and relative <= tolerance, relative


def inspect(points, triangles, faces, reference, criteria):
    """Three zero-based vertex indices and a one-based source face per row."""
    xyz = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    records = np.asarray(triangles).reshape(-1, 4)
    if not len(records):
        records = np.empty((0, 4), dtype=np.int32)
    if (faces <= 0 or not np.isfinite(xyz).all() or records.dtype.kind not in 'iu'
            or (records[:, :3] < 0).any() or (records[:, :3] >= len(xyz)).any()
            or (records[:, 3] < 1).any() or (records[:, 3] > faces).any()
            or len(xyz) >= 2**31 or len(records) * 3 >= 2**31):
        raise ValueError("Invalid coordinates, indices or face IDs")
    tri = np.ascontiguousarray(records[:, :3], dtype=np.int32)
    valid = np.empty(len(tri), dtype=bool)
    # Anchor near the model to limit floating-point cancellation off origin.
    # On an open soup this volume is only a diagnostic.
    centre = xyz[tri[0, 0]] if len(tri) else np.zeros(3)
    surfaces, volumes = [], []
    with np.errstate(over='raise', invalid='raise'):
        for i in range(0, len(tri), 32768):
            a, b, c = xyz[tri[i:i+32768].T]
            cross = np.cross(b-a, c-a)
            norm = np.sqrt((cross*cross).sum(axis=1))
            valid[i:i+len(norm)] = norm > 0.
            surfaces.append(float(norm.sum()) / 2)
            volumes.append(float(((a-centre)*cross).sum(axis=1).sum()) / 6)
    area, volume = math.fsum(surfaces), math.fsum(volumes)
    degenerate = int((~valid).sum())
    counts = np.bincount(records[valid, 3].astype(np.int64), minlength=faces+1)
    missing = (np.flatnonzero(counts[1:] == 0)+1).tolist()
    edges = edge_counts(tri[valid]) if valid.any() else {}
    closed = bool(edges) and not degenerate and edges["split_fans"] == 0
    surface_ok, area_error = compare(area, reference.get("mm2"), criteria["relative_surface_max"])
    volume_ok, volume_error = compare(volume, reference.get("mm3"), criteria["relative_volume_max"])
    tests = dict(coverage=not missing, closed=closed, surface=surface_ok, volume=volume_ok)
    return dict(passed=all(tests.values()), tests=tests, degenerate=degenerate,
                faces_uncovered=missing, face_triangles=counts[1:].tolist(), incidence=edges,
                mm2=area, mm3=volume, relative_surface_error=area_error,
                relative_volume_error=volume_error)


def controls(criteria):
    base = Path(__file__).parent
    cases = json.loads((base/"cases/controls.json").read_bytes())
    expected = json.loads((base/"expected/controls.json").read_bytes())
    if set(cases) != set(expected) or not cases:
        raise ValueError("Missing or unexpected control")
    results = {}
    for key, case in cases.items():
        ref = expected[key]
        verdict = inspect(case["points"], case["triangles"], ref["faces"], ref, criteria)
        results[key] = verdict
        if verdict["tests"] != ref["tests"] or verdict["passed"] != all(ref["tests"].values()):
            raise ValueError((key, verdict, ref))
    return results


if __name__ == "__main__":
    rule = Path(__file__).resolve().parents[2]/"bench/audit/criteria/m55-mesh.json"
    print(json.dumps(controls(json.loads(rule.read_bytes())["oracle"]), allow_nan=False))
