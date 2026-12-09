
#!/usr/bin/env python3

import sys
import time
from collections import defaultdict


class UnionFind:
    def __init__(self):
        self.parent = {}
        self.size = {}

    def find(self, x):
        if x not in self.parent:
            self.parent[x] = x
            self.size[x] = 1
            return x

        # Path compression
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]

        return x

    def union(self, a, b):
        a = self.find(a)
        b = self.find(b)

        if a == b:
            return

        # Union by size
        if self.size[a] < self.size[b]:
            a, b = b, a

        self.parent[b] = a
        self.size[a] += self.size[b]


def process_log(lines):
    uf = UnionFind()

    reading_hosts = False
    first_host = None

    for line in lines:
        line = line.strip()

        if line == "Hostnames:":
            reading_hosts = True
            first_host = None
            continue

        if line.startswith("---"):
            reading_hosts = False
            first_host = None
            continue

        if not reading_hosts or not line:
            continue

        # Normalize hostname
        host = line.lower().rstrip(".")

        if first_host is None:
            first_host = host
            uf.find(host)
        else:
            uf.union(first_host, host)

    clusters = defaultdict(list)

    for host in uf.parent:
        clusters[uf.find(host)].append(host)

    return sorted(
        (sorted(hosts) for hosts in clusters.values()),
        key=lambda hosts: (-len(hosts), hosts[0])
    )


def main():
    start = time.monotonic()

    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8") as f:
            clusters = process_log(f)
    else:
        clusters = process_log(sys.stdin)

    total_hosts = sum(len(c) for c in clusters)

    for i, hosts in enumerate(clusters, 1):
        print(f"Cluster {i} | {len(hosts):,} hostnames")
        print()

        for host in hosts:
            print(host)

        print("-" * 80)

    elapsed = time.monotonic() - start

    print(f"Total clusters:   {len(clusters):,}", file=sys.stderr)
    print(f"Unique hostnames: {total_hosts:,}", file=sys.stderr)
    print(
        f"Largest cluster:  {len(clusters[0]) if clusters else 0:,}",
        file=sys.stderr
    )
    print(f"Elapsed:          {elapsed:.3f} seconds", file=sys.stderr)


if __name__ == "__main__":
    main()
