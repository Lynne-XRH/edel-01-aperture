"""RFC 9162 tree. Postorder layout is 2*n-1 fixed-width nodes, even for an odd tail."""

import hashlib
from collections.abc import Callable

BLOCK = 1 << 20
WIDTH = 32


def leaf(part):
    h = hashlib.sha256(b"\x00")
    h.update(part)
    return h.digest()


def parent(left, right):
    return hashlib.sha256(b"\x01" + left + right).digest()


def index_size(size):
    leaves = (size + BLOCK - 1) // BLOCK
    return max(0, 2 * leaves - 1) * WIDTH


class Builder:
    def __init__(self, index):
        self.index = index
        self.frontier = []
        self.size = 0
        self.whole = hashlib.sha256()
        self.partial = hashlib.sha256(b"\x00")

    def _append(self, node):
        height = 0
        self.index.write(node)
        while self.frontier and self.frontier[-1][0] == height:
            node = parent(self.frontier.pop()[1], node)
            self.index.write(node)
            height += 1
        self.frontier.append((height, node))

    def update(self, data: memoryview):
        self.whole.update(data)
        while data:
            take = min(len(data), BLOCK - self.size % BLOCK)
            self.partial.update(data[:take])
            self.size += take
            data = data[take:]
            if self.size % BLOCK == 0:
                self._append(self.partial.digest())
                self.partial = hashlib.sha256(b"\x00")

    def finish(self):
        if self.size % BLOCK:
            self._append(self.partial.digest())
        if not self.frontier:
            return hashlib.sha256().hexdigest()
        node = self.frontier.pop()[1]
        while self.frontier:
            node = parent(self.frontier.pop()[1], node)
            self.index.write(node)
        return node.hex()


def inclusion(node: bytes, i: int, n: int, load: Callable[[int], bytes], base=0):
    """Derive sibling offsets from the trusted leaf count, never from the index."""
    if n == 1:
        if load(base) != node:
            raise ValueError("leaf mismatch")
        return node
    k = 1 << ((n - 1).bit_length() - 1)
    right = base + 2 * k - 1
    if i < k:
        left_hash = inclusion(node, i, k, load, base)
        return parent(left_hash, load(base + 2 * n - 3))
    return parent(load(right - 1), inclusion(node, i - k, n - k, load, right))
