"""Independent bag/walk arithmetic for the BI15 online-weight fixture."""
import heapq


class InteractionGraph:
    def __init__(self):
        self.labels = {10: 'POST', 11: 'POST', 20: 'COMMENT', 21: 'COMMENT', 22: 'COMMENT'}
        self.authors = [(20, 1), (20, 1), (10, 2), (21, 1), (22, 2), (11, 3)]
        self.replies = [(20, 10), (20, 10), (21, 22), (22, 10), (20, 21)]
        self.containers = [(100, 10), (100, 10), (101, 10), (102, 11)]
        self.dates = {100: '2020-01-01', 101: '2020-01-31', 102: '2020-02-01'}
        self.carriers = [(1, 2), (2, 1), (1, 3), (3, 4)]

    def roots(self, start, max_hops=8):
        # A bounded WALK enumerates each edge sequence, retaining parallel
        # edges and zero-hop POST roots. No global visited-node deduplication.
        stack = [(start, 0)]
        while stack:
            node, depth = stack.pop()
            if self.labels[node] == 'POST':
                yield node
            if depth < max_hops:
                stack.extend((right, depth + 1) for left, right in self.replies if left == node)

    def interaction(self, src, dst, lower, upper, max_hops=8):
        total = 0.0
        for m1, author1 in self.authors:
            if author1 != src:
                continue
            for m2, author2 in self.authors:
                if author2 != dst:
                    continue
                # Each physical undirected main reply witness contributes;
                # its identity is not excluded from the separate root MATCH.
                witnesses = sum((a == m1 and b == m2) or (a == m2 and b == m1)
                                for a, b in self.replies)
                factor = 1.0 if 'POST' in (self.labels[m1], self.labels[m2]) else 0.5
                for root in self.roots(m1, max_hops):
                    tails = sum(post == root and lower <= self.dates[forum] <= upper
                                for forum, post in self.containers)
                    total += witnesses * factor * tails
        return total

    def weight(self, src, dst, lower, upper, max_hops=8):
        return 1.0 / (1.0 + self.interaction(src, dst, lower, upper, max_hops))

    def shortest(self, src, dst, lower, upper):
        queue = [(0.0, src)]
        best = {src: 0.0}
        while queue:
            cost, node = heapq.heappop(queue)
            if node == dst:
                return cost
            if cost != best[node]:
                continue
            for a, b in self.carriers:
                if node not in (a, b):
                    continue
                other = b if node == a else a
                candidate = cost + self.weight(a, b, lower, upper)
                if candidate < best.get(other, float('inf')):
                    best[other] = candidate
                    heapq.heappush(queue, (candidate, other))
        return -1.0
