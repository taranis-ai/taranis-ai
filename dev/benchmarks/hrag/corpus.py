"""Generate one numeric fixture row per NewsItem: story number followed by entity numbers."""

import argparse
import hashlib
import random
import subprocess
from collections import defaultdict
from pathlib import Path


def copy_rows(backup, table, columns):
    # pg_restore handles both tar and custom archives. COPY text escapes field newlines and tabs.
    with subprocess.Popen(
        ["pg_restore", "--data-only", "--table", table, "--file=-", str(backup)],
        stdout=subprocess.PIPE,
    ) as proc:
        indexes = None
        found = False
        for line in proc.stdout:
            if line.startswith(f"COPY public.{table} (".encode()):
                header = line.split(b"(", 1)[1].split(b")", 1)[0].decode().split(", ")
                indexes = [header.index(col) for col in columns]
                found = True
            elif line == b"\\.\n":
                indexes = None
            elif indexes is not None:
                fields = line.rstrip(b"\n").split(b"\t")
                yield tuple(fields[i] for i in indexes)
        if proc.wait() or not found:
            raise RuntimeError(f"Could not read COPY data for {table}")


def backup_rows(backup, limit):
    items = defaultdict(list)
    for story, item in copy_rows(backup, "news_item", ["story_id", "id"]):
        if story != b"\\N":
            items[story].append(item)
    selected = sorted(items)[:limit]
    tags = {item: set() for story in selected for item in items[story]}
    for item, kind, name in copy_rows(
        backup, "news_item_tag", ["news_item_id", "tag_type", "name"]
    ):
        if item in tags and name not in (b"", b"\\N"):
            # Opaque keys retain shared entities and their observed frequency.
            tags[item].add(hashlib.sha256(kind + b"\0" + name.lower()).digest())
    entity_ids = {
        tag: i
        for i, tag in enumerate(
            sorted({tag for group in tags.values() for tag in group})
        )
    }
    for story_num, story in enumerate(selected):
        for item in sorted(items[story]):
            yield [story_num, *sorted(entity_ids[tag] for tag in tags[item])[:8]]


def synthetic_rows(limit):
    rng = random.Random(1273)
    vocabulary = max(50, limit // 3)
    for story in range(limit):
        tags = {int(rng.random() ** 2 * vocabulary) for _ in range(4)}
        yield [story, *sorted(tags)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--stories", type=int, default=100_000)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.stories < 1:
        parser.error("--stories must be positive")
    rows = (
        backup_rows(args.backup, args.stories)
        if args.backup
        else synthetic_rows(args.stories)
    )
    with args.output.open("x") as output:
        try:
            for row in rows:
                print(*row, file=output)
        except BaseException:
            args.output.unlink()
            raise
