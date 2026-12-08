"""Analytical assembly fixtures and narrow-phase geometry from the benchmark plan."""

from dataclasses import replace
from itertools import cycle
from math import isqrt

from .joints import Coupling, Joint, Pose
from .model import Definition, Design, Occurrence


GRID_PITCH = 500.0
INITIAL_SLIDE = 5.0
EDITED_SLIDE = 7.0
FIRST_MODULE = "m00000"
FIRST_SLED = f"{FIRST_MODULE}:sled"
FIRST_SLIDE = f"{FIRST_MODULE}:slide"
COLLISION_PAIR = ("block:a", "block:b")
COLLISION_B_DEFINITION = "test:block-b"

SIZES = {"small": (10, 20), "medium": (500, 500), "large": (5000, 5000),
         "klein": (10, 20), "middelgroot": (500, 500), "groot": (5000, 5000)}

TYPES = (
    ("base", "block", (0.0, 0.0, 0.0, 200.0, 120.0, 12.0)),
    ("rail", "block", (0.0, 0.0, 0.0, 160.0, 10.0, 10.0)),
    ("sled", "block", (0.0, 0.0, 0.0, 40.0, 80.0, 10.0)),
    ("spacer", "block", (0.0, 0.0, 0.0, 8.0, 8.0, 8.0)),
    ("bolt", "cylinder", (-2.5, -2.5, 0.0, 2.5, 2.5, 6.0)),
)

ROLES = (
    ("base", "base", (0.0, 0.0, 0.0)),
    ("rail-1", "rail", (20.0, 20.0, 12.0)),
    ("rail-2", "rail", (20.0, 90.0, 12.0)),
    ("sled", "sled", (40.0, 20.0, 22.0)),
    ("spacer-1", "spacer", (8.0, 40.0, 12.0)),
    ("spacer-2", "spacer", (184.0, 72.0, 12.0)),
    ("bolt-1", "bolt", (8.0, 8.0, 12.0)),
    ("bolt-2", "bolt", (192.0, 8.0, 12.0)),
    ("bolt-3", "bolt", (8.0, 112.0, 12.0)),
    ("bolt-4", "bolt", (192.0, 112.0, 12.0)),
)


def _configuration(size, reused):
    if isinstance(size, str):
        config = SIZES.get(size.lower())
    else:
        config = next((candidate for candidate in SIZES.values() if size == candidate[0]), None)
    if config is None:
        raise ValueError("Use small/medium/large or 10/500/5000 modules")
    modules, unique = config
    return modules, 20 if reused else unique


def _variants(modules, unique):
    capacity = {name: modules * sum(role_type == name for _, role_type, _ in ROLES)
                for name, _, _ in TYPES}
    by_type = {name: [] for name, _, _ in TYPES}
    definitions = []
    for name, kind, bounds in cycle(TYPES):
        variant = len(definitions)
        if variant == unique:
            break
        if len(by_type[name]) == capacity[name]:
            continue
        identifier = f"{name}:{len(by_type[name]):04d}"
        by_type[name].append(identifier)
        definitions.append(Definition(identifier, kind, bounds, 0.4 + 0.5 * variant / unique))
    return tuple(definitions), by_type


def assembly(size="small", *, coupled=False, reused=False):
    """Build an exact-plan assembly without constructing any B-rep bodies."""
    modules, unique = _configuration(size, reused)
    definitions, variants = _variants(modules, unique)
    type_counts = dict.fromkeys(variants, 0)
    occurrences, joints, couplings, grounded = [], [], [], {}
    columns = 1 + isqrt(modules - 1)
    for index in range(modules):
        row, column = divmod(index, columns)
        module = f"m{index:05d}"
        origin_x, origin_y = GRID_PITCH * column, GRID_PITCH * row
        grounded[module] = Pose((origin_x, origin_y, 0.0))
        for role, kind, offset in ROLES:
            variant_ids = variants[kind]
            definition_id = variant_ids[type_counts[kind] % len(variant_ids)]
            type_counts[kind] += 1
            x, y, z = offset
            is_sled = role == "sled"
            occurrence = f"{module}:{role}"
            world = Pose((origin_x + x + (INITIAL_SLIDE if is_sled else 0.0), origin_y + y, z))
            occurrences.append(Occurrence(occurrence, definition_id, module, world))
            parent = module if role == "base" else f"{module}:base"
            if is_sled:
                slider = f"{module}:slide"
                driver = INITIAL_SLIDE if not coupled or index == 0 else None
                joints.append(Joint(slider, parent, occurrence, "slider", offset,
                                    value=driver, limits=(0.0, 100.0)))
                if coupled and index:
                    predecessor = f"m{index - 1:05d}:slide"
                    couplings.append(Coupling(f"{module}:slide-equal", predecessor, slider))
            else:
                joints.append(Joint(f"{occurrence}:fixed", parent, occurrence, offset=offset))

    label = "gekoppeld" if coupled else "onafhankelijk"
    return Design(f"{modules} modules, {unique} definities, {label}", definitions,
                  tuple(occurrences), grounded, tuple(joints), tuple(couplings))


def edit_first_slide(design, value=EDITED_SLIDE):
    joints = tuple(replace(joint, value=value) if joint.id == FIRST_SLIDE else joint
                   for joint in design.joints)
    if not any(joint.id == FIRST_SLIDE for joint in joints):
        raise ValueError("Fixture has no first slide")
    return replace(design, joints=joints)


def collision_case(second_x):
    bounds = (0.0, 0.0, 0.0, 10.0, 10.0, 10.0)
    poses = Pose(), Pose((float(second_x), 0.0, 0.0))
    definitions = (Definition("test:block-a", "block", bounds),
                   Definition(COLLISION_B_DEFINITION, "block", bounds))
    occurrences = tuple(Occurrence(key, definition.id, "collision", pose)
                        for key, definition, pose in zip(COLLISION_PAIR, definitions, poses, strict=True))
    joints = tuple(Joint(f"{identifier}:fixed", "collision", identifier, offset=pose.translation)
                   for identifier, pose in zip(COLLISION_PAIR, poses, strict=True))
    return Design(f"Controlled block x={second_x} mm", definitions, occurrences,
                  {"collision": Pose()}, joints)


def collision_cases():
    return {"clearance": collision_case(10.1), "contact": collision_case(10.0),
            "overlap": collision_case(9.9)}
