"""Read bound OCCT lists without triggering the terminal C++ exception."""


def shape_list_members(values):
    count = values.Size()
    if not count:
        return ()
    iterator = iter(values)
    return tuple(next(iterator) for _ in range(count))
