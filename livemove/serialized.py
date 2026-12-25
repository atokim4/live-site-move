"""Replace addresses and paths inside stored values, PHP-serialized ones included.

A serialized string carries its length, so a plain search and replace breaks it: PHP then refuses the whole value.
"""
import re


class NotSerialized(ValueError):
    pass


class TooDeep(Exception):
    """Serialized text in serialized text, more often than any real value."""


def compile_pairs(pairs):
    """[(old, new)] -> replacer. "/srv/shop" must not match inside "/srv/shop2" or "/x/srv/shop"."""
    table = {}
    for old, new in pairs:
        table[old.encode()] = new.encode()
        table[old.replace("/", "\\/").encode()] = new.replace("/", "\\/").encode()     # as written inside JSON
    if not table:
        return lambda b: b
    words = b"|".join(re.escape(k) for k in sorted(table, key=len, reverse=True))
    rx = re.compile(rb"(?<![A-Za-z0-9_.-])(?:" + words + rb")(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")
    return lambda b: rx.sub(lambda m: table[m.group(0)], b)


def rewrite(value, replace, nested=0):
    """value: bytes as stored. Returns the new bytes."""
    if replace(value) == value:
        return value
    if nested > 20:
        raise TooDeep
    try:
        out, end = _node(value, 0, replace, 0, nested)
        if end == len(value):
            return out
    except (NotSerialized, IndexError, ValueError):
        pass
    except (TooDeep, RecursionError):
        if nested:
            raise
    return replace(value)


def _until(b, i, ch):
    j = b.find(ch, i)
    if j < 0 or j - i > 40:
        raise NotSerialized
    return b[i:j], j + 1


def _string(b, i, replace, nested):
    """At the length digits of <len>:"<bytes>". Returns (new raw bytes, position after the closing quote)."""
    n, i = _until(b, i, b":")
    n = int(n)
    if n < 0 or b[i:i + 1] != b'"' or b[i + 1 + n:i + 2 + n] != b'"':
        raise NotSerialized
    raw = b[i + 1:i + 1 + n]
    return (raw if nested is None else rewrite(raw, replace, nested + 1)), i + 2 + n


def _node(b, i, replace, depth, nested):
    if depth > 200:
        raise NotSerialized
    t = b[i:i + 2]
    if t == b"N;":
        return b"N;", i + 2
    if t in (b"i:", b"b:", b"d:", b"r:", b"R:"):
        v, end = _until(b, i + 2, b";")
        return t + v + b";", end
    if t == b"s:":
        s, end = _string(b, i + 2, replace, nested)
        if b[end:end + 1] != b";":
            raise NotSerialized
        return b's:%d:"%s";' % (len(s), s), end + 1
    if t in (b"E:", b"C:"):          # enum case, or a class with its own format: copied untouched
        s, end = _string(b, i + 2, replace, None)
        if t == b"E:":
            if b[end:end + 1] != b";":
                raise NotSerialized
            return b[i:end + 1], end + 1
        n, j = _until(b, end + 1, b":")
        n = int(n)
        stop = j + 1 + n + 1
        if n < 0 or b[end:end + 1] != b":" or b[j:j + 1] != b"{" or b[stop - 1:stop] != b"}":
            raise NotSerialized
        return b[i:stop], stop
    if t in (b"a:", b"O:"):
        head = t
        i += 2
        if t == b"O:":
            name, end = _string(b, i, replace, None)
            if b[end:end + 1] != b":":
                raise NotSerialized
            head += b'%d:"%s":' % (len(name), name)
            i = end + 1
        n, i = _until(b, i, b":")
        count = int(n)
        if count < 0 or b[i:i + 1] != b"{":
            raise NotSerialized
        i += 1
        parts = [head, b"%d:{" % count]
        for _ in range(count * 2):
            v, i = _node(b, i, replace, depth + 1, nested)
            parts.append(v)
        if b[i:i + 1] != b"}":
            raise NotSerialized
        return b"".join(parts) + b"}", i + 1
    raise NotSerialized
