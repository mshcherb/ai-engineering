"""Replace the `origin` of every HW1 post in data/texts.jsonl with a deterministic pseudonym (HW4, public repo).

The original origin is <source>:<message id> (a Telegram message number or a Reddit item key): together with the
channel it points at the author's original message. The pseudonym is <source>:p<NN>, NN = the rank of the post
among the posts of its source in id order (t001, t002, ...). It depends only on id and source, so:
- it is deterministic and idempotent (a second run changes nothing);
- it carries nothing of the original message id and cannot be reversed without the original file (no key, no hash
  of the id that could be brute-forced over the small range of message numbers).

Only `origin` changes (names inside `text` stay as they are). Every line is rewritten by replacing the exact
`"origin": "<old>"` fragment, so the rest of the line (id, source, date, text, key order, escaping) stays
byte-for-byte the same; the script checks that before writing.

Usage: python -m scripts.anonymize_texts [--check] [--diff FILE]
  --check   exit 1 if any origin is not yet a pseudonym, write nothing
  --diff    write "was -> pseudonym" lines to FILE (it contains the originals: keep it out of git)
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEXTS = ROOT / "data" / "texts.jsonl"


def pseudonyms(posts: list[dict]) -> dict[str, str]:
    """post id -> <source>:p<NN> (NN from 01, per source, in id order)."""
    by_source: dict[str, list[str]] = defaultdict(list)
    for p in sorted(posts, key=lambda p: p["id"]):
        by_source[p["source"]].append(p["id"])
    out = {}
    for source, ids in by_source.items():
        if len(ids) > 99:
            raise ValueError(f"{source}: {len(ids)} posts do not fit p<NN>")
        for n, pid in enumerate(ids, 1):
            out[pid] = f"{source}:p{n:02d}"
    return out


def rewrite(lines: list[str]) -> tuple[list[str], list[tuple[str, str, str]]]:
    """New lines and the (id, was, pseudonym) changes. Raises ValueError if anything besides origin would change."""
    posts = [json.loads(line) for line in lines]
    ids = [p["id"] for p in posts]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate post ids")
    names = pseudonyms(posts)
    out, changes = [], []
    for line, post in zip(lines, posts):
        old, new = post["origin"], names[post["id"]]
        if old.split(":", 1)[0] != post["source"]:
            raise ValueError(f"{post['id']}: origin {old!r} is not of source {post['source']!r}")
        if old == new:
            out.append(line)
            continue
        frag_old = '"origin": ' + json.dumps(old, ensure_ascii=False)
        frag_new = '"origin": ' + json.dumps(new, ensure_ascii=False)
        if line.count(frag_old) != 1:
            raise ValueError(f"{post['id']}: origin fragment found {line.count(frag_old)} times")
        new_line = line.replace(frag_old, frag_new)
        after = json.loads(new_line)
        if {**after, "origin": old} != post or list(after) != list(post):
            raise ValueError(f"{post['id']}: a field other than origin would change")
        if new_line.replace(frag_new, frag_old) != line:
            raise ValueError(f"{post['id']}: the line is not byte-for-byte the same outside origin")
        out.append(new_line)
        changes.append((post["id"], old, new))
    return out, changes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--texts", type=Path, default=TEXTS)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--diff", type=Path)
    args = ap.parse_args(argv)
    raw = args.texts.read_text(encoding="utf-8")
    if not raw.endswith("\n"):
        raise ValueError(f"{args.texts}: no trailing newline")
    lines = raw[:-1].split("\n")
    new_lines, changes = rewrite(lines)
    print(f"{args.texts.name}: {len(lines)} posts, {len(changes)} origins to pseudonymize")
    if args.check:
        return 1 if changes else 0
    if args.diff and changes:
        args.diff.write_text("".join(f"{pid}\t{old} -> {new}\n" for pid, old, new in changes), encoding="utf-8")
    if changes:
        args.texts.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
