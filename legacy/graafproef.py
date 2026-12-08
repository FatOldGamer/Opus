"""Speel de symbolische afhankelijkheden uit §4 na met Python 3.9+.

De proef telt uitgevoerde knopen. Geometrie en projecties zijn symbolische
waarden en de verschillende volgordes worden op één thread afgespeeld.
"""

from collections import defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush
from typing import Callable


@dataclass(frozen=True)
class Node:
    inputs: tuple[str, ...]
    compute: Callable[..., dict[str, object]]
    level: int
    order: int


class Graph:
    def __init__(self, source):
        self.nodes = {"bron": Node((), source, 0, 0)}
        self.readers = defaultdict(set)

    def add(self, name, inputs, compute):
        inputs = tuple(inputs)
        level = 1 + max(self.nodes[ref.rsplit(".", 1)[0]].level for ref in inputs)
        self.nodes[name] = Node(inputs, compute, level, len(self.nodes))
        for ref in inputs:
            self.readers[ref].add(name)

    def evaluate(self, name, values, revision):
        node = self.nodes[name]
        outputs = node.compute(revision) if name == "bron" else node.compute(
            *(values[ref] for ref in node.inputs)
        )
        return {f"{name}.{port}": value for port, value in outputs.items()}

    def full(self, revision):
        values = {}
        for name in self.nodes:
            values.update(self.evaluate(name, values, revision))
        return values

    def replay(self, before, revision, *, coarse=False, reverse=False):
        values = before.copy()
        pending = []
        scheduled = set()
        executed = []

        def enqueue(name):
            if name not in scheduled:
                scheduled.add(name)
                node = self.nodes[name]
                order = -node.order if reverse else node.order
                heappush(pending, (node.level, order, name))

        enqueue("bron")
        while pending:
            _, _, name = heappop(pending)
            executed.append(name)
            for ref, value in self.evaluate(name, values, revision).items():
                changed = values[ref] != value
                values[ref] = value
                if coarse or changed:
                    for reader in self.readers.get(ref, ()):
                        enqueue(reader)
        return values, executed


def part():
    graph = Graph(lambda edit: {"body": (edit,), "datum": 0})
    body = "bron.body"
    for index in range(12):
        name = f"feature{index}"
        graph.add(name, [body], lambda shape, index=index: {"body": shape + (index,)})
        body = f"{name}.body"
    graph.add("mesh", [body], lambda shape: {"data": ("mesh", shape)})
    for index in range(4):
        graph.add(f"datum{index}", ["bron.datum"], lambda plane: {"ref": ("vlak", plane)})
    return graph


def assembly():
    graph = Graph(lambda edit: {"brep": edit, "bounds": (-1, 1), "mate": 0})

    def placement(bounds, mate, index):
        offset = 4 * index + mate
        return {"box": (bounds[0] + offset, bounds[1] + offset)}

    for index in range(10_000):
        graph.add(f"occ{index}", ["bron.bounds", "bron.mate"],
                  lambda bounds, mate, index=index: placement(bounds, mate, index))
    for group in range(100):
        start = 100 * group
        graph.add(f"groep{group}", (f"occ{i}.box" for i in range(start, start + 100)),
                  lambda *boxes: {"box": (min(b[0] for b in boxes), max(b[1] for b in boxes))})
    graph.add("mesh", ["bron.brep"], lambda shape: {"data": ("mesh", shape)})
    for index in range(8):
        graph.add(f"botsing{index}", ["bron.brep", f"groep{index}.box"],
                  lambda shape, box, index=index: {"uitkomst": (index, shape, box)})
    return graph


def drawings():
    def source(revision):
        inputs = {f"view{i}": revision if i < 12 else 0 for i in range(120)}
        return {"rev": revision, **inputs}

    graph = Graph(source)
    publication = ["bron.rev"]
    for index in range(120):
        view, label = f"projectie{index}", f"annotatie{index}"
        graph.add(view, [f"bron.view{index}"],
                  lambda context, i=index: {"lijnen": (i, context),
                                            "getuige": (i, context if i < 3 else 0)})
        graph.add(label, [f"{view}.getuige"], lambda witness: {"maat": ("maat", witness)})
        publication.extend([f"{view}.lijnen", f"{label}.maat"])
    graph.add("publicatie", publication, lambda revision, *views: {"set": (revision, views)})
    return graph


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def verify_replay(name, graph, expected_counts):
    before, expected = graph.full(0), graph.full(1)
    check(before != expected, f"{name}: wijziging levert geen andere uitvoer op")
    orders = []
    for coarse, reverse, count in ((True, False, expected_counts[0]),
                                   (False, False, expected_counts[1]),
                                   (False, True, expected_counts[1])):
        values, executed = graph.replay(before, 1, coarse=coarse, reverse=reverse)
        check(len(executed) == count, f"{name}: {len(executed)} knopen, verwacht {count}")
        check(values == expected, f"{name}: uitkomst wijkt af van volledige evaluatie")
        orders.append(executed)
    levels = defaultdict(list)
    for task in orders[1]:
        levels[graph.nodes[task].level].append(task)
    reversed_order = [task for level in levels.values() for task in reversed(level)]
    check(orders[2] == reversed_order, f"{name}: onverwachte omgekeerde volgorde")
    check(before == graph.full(0), f"{name}: het basissnapshot is gewijzigd")
    print(f"{name}: {len(orders[0]):_} / {len(orders[1]):_}, alle uitvoer gelijk")


def verify_view_scope():
    """Controleer conservatieve overlap tegen alle ongefilterde projecties."""
    views = {"oud": (2, 3), "grens": (9, 10), "nieuw": (11, 12), "buiten": (20, 22)}
    occluders = ((2, 3), (10, 12))

    def source(revision):
        box = occluders[revision]
        return {name: box if start <= box[1] and box[0] <= end else None
                for name, (start, end) in views.items()}

    def projection(view, box):
        if box is None:
            return None
        start, end = max(view[0], box[0]), min(view[1], box[1])
        return (start, end) if start < end else None

    graph = Graph(source)
    for name, view in views.items():
        graph.add(name, [f"bron.{name}"], lambda box, view=view: {"zicht": projection(view, box)})
    before = graph.full(0)
    expected = {f"{name}.zicht": projection(view, occluders[1]) for name, view in views.items()}
    after, executed = graph.replay(before, 1)
    check({ref: after[ref] for ref in expected} == expected, "Zichtscope mist echte occlusie")
    check(set(executed) == {"bron", "oud", "grens", "nieuw"}, "Onverwachte zichtscope")
    check(before["grens.zicht"] == after["grens.zicht"], "Grenscontact werd echte occlusie")
    print("Zichtscope: oude en nieuwe occlusie verwerkt, grens meegenomen, buitengebied overgeslagen")


if __name__ == "__main__":
    verify_replay("Vroeg gat", part(), (18, 14))
    verify_replay("Gedeelde B-rep", assembly(), (10_110, 10))
    verify_replay("Tekeningen", drawings(), (242, 17))
    verify_view_scope()
