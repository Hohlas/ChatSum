"""Pure key-rotation math.

No clients, no I/O, no module-level state: callers pass counters and key
lists, and apply the returned index themselves. Mirrors the long-standing
round-robin rules from main.py exactly.
"""


def current_key(keys, index):
    """Active key at an index; empty list -> '' (caller fails honestly)."""
    if not keys:
        return ''
    return keys[index % len(keys)]


def normalize_index(index, count):
    """Index inside [0, count); count==0 -> 0 (callers guard empty lists)."""
    if count <= 0:
        return 0
    return index % count


def parse_cursor(value):
    """Persisted cursor to a non-negative int; garbage/negative -> None."""
    try:
        cursor = int(value)
    except (TypeError, ValueError):
        return None
    return cursor if cursor >= 0 else None


def select_new_analysis(counter, count):
    """(index for the next analysis, advanced counter).

    First analysis uses key 1, then 2, ...; an empty key list keeps the
    counter unchanged (callers still return early on no keys).
    """
    if count <= 0:
        return 0, counter
    return counter % count, counter + 1


def rotate_index(index, count):
    """Next index in the round-robin circle."""
    return normalize_index(index + 1, count)