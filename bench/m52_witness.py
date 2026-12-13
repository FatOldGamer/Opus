"""M5.2 reference witness. Analytical geometry, independent of OCCT topology order.

The four M4.6 names no longer encode the whole port. Check their new aliases,
the named segments, swept walls, provenance and both caps from the drawing.
Keep the historical B-rep regression check separate from analytical expectations.
"""
from pathlib import Path
import math
import json

BREPS = json.loads((Path(__file__).parent / "audit/criteria/m52-breps.json").read_bytes())["cases"]


def check_ports(case, refs, width, height, area, centre, check):
    ids = list("ABCD")
    points = [(0, 0), (width, 0), (width, 80), (0, 80)]
    expected = {}

    def add(name, role, entities, target):
        expected[name] = ({"feature": "Extrusie", "operation": "extrude", "role": role,
                           "entities": entities}, target)

    for label, z in (("bottom", 0), ("top", height)):
        add(label, "cap_" + label, ids, [4, area, *centre, z])
    for i, a in enumerate(ids):
        b = ids[(i+1) % 4]
        p, q = points[i], points[(i+1) % 4]
        length = math.dist(p, q)
        mid = [(x+y)/2 for x, y in zip(p, q, strict=True)]
        for label, z in (("bottom", 0), ("top", height)):
            add(f"{label}:{a}→{b}", label, [a, b], [6, length, *mid, z])
        add(f"swept:{a}→{b}", "swept", [a, b], [4, length*height, *mid, height/2])
    aliases = {"face": "top", "edge": "bottom:A→B", "front_bottom": "bottom:A→B",
               "front_top": "top:A→B", "rear_top": "top:C→D"}
    check(refs.keys() == expected.keys() | aliases.keys(), (case, "named ports"))
    used = set()
    for key, (origin, target) in expected.items():
        ref = refs[key]
        check(ref["provenance"] == [origin] and ref["status"] == "resolved", (case, key, "identity"))
        actual, = ref["witness"]
        check(math.dist(target, actual) <= 1e-7, (case, key, actual))
        (index, orientation), = ref["indices"]
        check(index > 0 and index not in used and 0 <= orientation <= 3, (case, key, "index"))
        used.add(index)
        change, = ref["history"]
        cap = key in ("top", "bottom")
        check(not change["deleted"] and change["retained"] == (not cap), (case, key, "retention"))
        check(change["modified"] == (ref["indices"] if cap else []), (case, key, "descendant"))
        check(all(i > 0 and 0 <= o <= 3 for i, o in change["generated"]), (case, key, "generated"))
    for name, key in aliases.items():
        check(refs[name] == refs[key], (case, name, key))
