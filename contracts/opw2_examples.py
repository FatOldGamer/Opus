"""Independent executable examples for docs/OPW2.md, stock OCCT profile.

Run python -B contracts/opw2_examples.py WORKER [--out NEW.json].
For a trusted replacement in the same profile, stage a fresh --target directory
containing the unchanged opus-contract-adapter.exe and *all* compatible client
and worker DLLs. Put their common versions together, avoiding DLL name clashes.
Run contracts/worker_acceptance.py NEW_DIR --target STAGE --worker WORKER.
That test copies DLLs from STAGE only, not from beside WORKER. Its result binds
the client, candidate and staged DLLs by hash. Native libraries resolved via PATH
must be pinned separately. A conflicting dependency needs separate packaging.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
import subprocess as sp

KEY = ["OCCT/8.0.1", "BRepTools.Write/default", 4502148214488346440]
OWNER = "opus.occt"
ROOT = Path(__file__).resolve().parents[1]
META = 1 << 26
IMAGE = 1 << 30


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def frames(seq, task, parent=None, *, key=KEY, release=(), delta=None, duplicate=False):
    request = dict(key=key, seq=seq, task=task, parent=parent, other=None, release=release)
    if delta is not None:
        request["delta_from"] = delta
    payload = json.dumps(request).encode()
    if duplicate:
        needle = b'"x": 2'
        check(payload.count(needle) == 1, "test requires one x argument")
        payload = payload.replace(needle, b'"x": 0, "x": 2')
    return b"".join(struct.pack("<4sQ", b"OPW2", len(x)) + x for x in [payload, b"", b""])


def decode(output, expected):
    rest = output
    rows = {}
    topologies = {}
    for name, sequence, shape in expected:
        chunks = []
        for limit in [META, IMAGE, IMAGE]:
            magic, n = struct.unpack_from("<4sQ", rest)
            check(magic == b"OPW2" and n <= min(len(rest) - 12, limit), ("frame", name))
            chunks.append(rest[12:12+n])
            rest = rest[12+n:]
        seq, result = json.loads(chunks[0])
        check(type(seq) is int and seq == sequence and not chunks[1] and bool(chunks[2]) == shape,
              ("wrong sequence or payload", name))
        rows[name] = result
        if shape:
            topologies[name] = chunks[2]
    check(not rest, "trailing bytes")
    return rows, topologies


def check_measure(row, holes):
    # The 4 x 3 x 2 plate has disjoint through holes of radius 0.5.
    props, valid = row["Measured"]
    n = len(holes)
    volume = 24 - n * math.pi / 2
    props = props.copy()
    check(valid is True and abs(props.pop("volume") - volume) < 1e-9
          and props == dict(faces=6+n, edges=12+3*n, solids=1, holes=holes), "shape")


def check_plan(items, topo, bases):
    check(len(items) == len(bases), "plan length")
    for item, (seq, parent, against) in zip(items, bases, strict=True):
        count = item["bytes"]
        check(type(count) is int and 9 < count <= len(topo), "plan span")
        check(item == dict(id=seq, against=against, distinct=False, local=False, bytes=count),
              "unexpected comparison or identity")
        check(topo[:9] == struct.pack("<BQ", 0xD1, parent), "delta predecessor")
        topo = topo[count:]
    check(not topo, "trailing topology")


def probe(exe):
    binary = digest(exe.read_bytes())
    descriptor = dict(name="opus.through-hole", version=1,
                      ports=dict(x="length", y="length", diameter="length"))
    coords = dict(x=2, y=1, diameter=1)

    def registered(owner=OWNER, spec=descriptor, values=coords):
        return {"Registered": [owner, spec, values, False]}

    def sweep(h):
        return {"Sweep": [[[0,0],[4,0],[4,3],[0,3]], h, False]}

    def cut(seq, x, y, against=None):
        return dict(id=seq, against=against, op={"Cut": [[[x,y]], 1, None, False]})

    requests = []
    expected = []

    def add(name, seq, task, parent=None, *, shape=False, **kwargs):
        requests.append(frames(seq, task, parent, **kwargs))
        expected.append((name, seq, shape))

    add("hello", 0, "Describe")
    add("base", 1, sweep(2), shape=True)
    add("before", 2, {"Measure": 1}, 1)
    add("owner", 3, registered(owner="wrong"), 1)
    add("hole", 4, registered(), 1, shape=True)
    add("through", 5, {"Measure": 1}, 4)
    add("version", 6, registered(spec=dict(descriptor, version=2)), 1)
    add("missing", 7, registered(values=dict(x=2, diameter=1)), 1)
    add("extra", 8, registered(values=dict(coords, z=1)), 1)
    add("zero", 0, sweep(4))
    add("overwrite", 1, sweep(4))
    add("describe_release", 0, "Describe", release=[1])
    add("wrong_delta", 9, registered(), 1, delta=4)
    add("after", 10, {"Measure": 1}, 1)
    # First compare the two-step plan with the independent one-hole result.
    add("pair", 11, {"Plan1": [cut(11, 2, 1), cut(12, .75, 2)]}, 1, delta=1, shape=True)
    add("first", 13, {"Measure": 1}, 11)
    add("second", 14, {"Measure": 1}, 12)
    # No proof of inequality against the existing identical first result.
    add("cutoff", 15, {"Plan1": [cut(15, 2, 1, 11), cut(16, .75, 2)]},
        1, delta=1, shape=True)
    add("absent", 17, {"Measure": 1}, 16)
    add("gap", 18, {"Plan1": [cut(18, 2, 1), cut(20, .75, 2)]}, 1, delta=1)
    add("partial", 21, {"Measure": 1}, 18)
    add("original", 22, {"Measure": 1}, 1)

    stream = b"".join(requests)
    output = sp.run([exe], input=stream, stdout=sp.PIPE, check=True, timeout=180).stdout
    rows, topo = decode(output, expected)
    header = rows["hello"]["Catalogue"]
    check(header["identity"] == KEY and header["version"] == [2, 1]
          and header["owner"] == OWNER and descriptor in header["extensions"]
          and header["plans"] == header["deltas"] == [1]
          and header["limits"][:2] == [META, IMAGE] and 1 <= header["limits"][2] <= 4
          and all(header["operations"][op] == 1 for op in ("Sweep","Measure","Cut","Distinct")),
          "catalogue")
    check(rows["base"] == rows["hole"] == {"Shape": False}
          and all(topo[name][0] in (0, 2) for name in ("base", "hole")), "full topology")
    refusals = ["owner", "version", "missing", "extra", "zero", "overwrite", "describe_release",
                "wrong_delta", "absent", "gap", "partial"]
    for name in refusals:
        check(rows[name] == "Invalid", ("invalid request accepted", name))
    for name in ("before", "after", "original"):
        check_measure(rows[name], [])
    for name in ("through", "first"):
        check_measure(rows[name], [[2, 1, .5]])
    check_measure(rows["second"], [[.75, 2, .5], [2, 1, .5]])
    check_plan(rows["pair"]["Plan1"], topo["pair"], [(11, 1, None), (12, 11, None)])
    check_plan(rows["cutoff"]["Plan1"], topo["cutoff"], [(15, 1, 11)])

    malformed = {
        "magic": b"OPW1" + requests[0][4:],
        "identity": frames(0, "Describe", key=["?", "?", 0]),
        "oversize": struct.pack("<4sQ", b"OPW2", META + 1),
        "truncated": requests[0][:-1],
        "duplicate_argument": frames(3, registered(), 1, duplicate=True),
    }
    rejected = {}
    for case, bad in malformed.items():
        test = sp.run([exe], input=bad, capture_output=True, timeout=180)
        check(test.returncode and not test.stdout, case)
        rejected[case] = test.returncode
    check(binary == digest(exe.read_bytes()), "changed worker")
    return dict(worker_sha256=binary, input_sha256=digest(stream), output_sha256=digest(output),
                replies=rows, refused=refusals, rejected=rejected,
                invalid_inputs_sha256={k:digest(v) for k,v in malformed.items()})


def clean():
    def git(*args):
        return sp.check_output(["git", *args], cwd=ROOT, text=True).strip()
    check(not git("status", "--porcelain"), "unclean checkout")
    return git("rev-parse", "HEAD")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("worker", type=Path)
    cli.add_argument("--out", type=Path)
    args = cli.parse_args()
    revision = clean()
    source = digest(Path(__file__).read_bytes())
    evidence = probe(args.worker.resolve())
    check(clean() == revision and source == digest(Path(__file__).read_bytes()), "changed source")
    result = dict(git_commit=revision, dirty=False, checker_sha256=source, **evidence)
    if args.out:
        with args.out.open("x", encoding="utf-8", newline="\n") as f:
            json.dump(result, f, indent=2, allow_nan=False)
            f.write("\n")
    else:
        print(json.dumps(result, allow_nan=False))
