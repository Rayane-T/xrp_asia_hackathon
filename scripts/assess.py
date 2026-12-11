"""Check the registry: agents compare each household's recorded conditions with its paragraph.

    python scripts/assess.py                 every household whose record has no check yet
    python scripts/assess.py --all           every household again
    python scripts/assess.py --household 6   one household, and print the check
    python scripts/assess.py --voice scripted | model      (default: NEEDS_VOICE, see .env.example)

A check never changes a score or an amount: the score is arithmetic on the record
(rules.yaml, needs.conditions). It flags a record the paragraph does not support. Each check is
stored in the database and its hash is anchored on the ledger in one transaction (--no-ledger
skips that). The paragraphs never leave the database, except to the model's API when the model
voice is used.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
from app.needs import assess  # noqa: E402


def show(household_id: int) -> None:
    row = assess.latest(household_id)
    if row is None:
        return
    for m in row["transcript"]:
        c = m["content"]
        if c["kind"] == "brief":
            print(c["text"], "\n")
        elif c["kind"] == "sighting":
            print(f"[1] {m['sender']}: {c['code']} {'shown' if c['shown'] else 'not shown'}"
                  + (" (on record)" if c["recorded"] else "") + (f'  "{c["quote"]}"' if c["quote"] else "")
                  + (f"  [{c['corrected']}]" if c.get("corrected") else ""))
        elif c["kind"] == "objection":
            print(f"[2] {m['sender']} on {c['code']}: {'agrees' if c['agrees'] else 'contests'}  {c['note']}")
        else:
            for f in c["findings"]:
                print(f"    {f['status']:<12} {f['label']}  {f['why']}")
            print(f"\n{c['summary']}")
    print(f"\nvoice: {row['voice']}   check sha256: {row['transcript_hash']}   anchored in: {row['anchor_hash']}")
    for p in row["problems"]:
        print("PROBLEM:", p)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true", help="check every household again")
    parser.add_argument("--household", type=int, help="one household, by its number")
    parser.add_argument("--voice", choices=["scripted", "model", "auto"])
    parser.add_argument("--no-ledger", action="store_true", help="store the checks, anchor nothing")
    args = parser.parse_args()
    if args.voice:
        os.environ["NEEDS_VOICE"] = args.voice
    db.require()
    out = assess.run([args.household] if args.household else None,
                     only_stale=not (args.all or args.household), on_ledger=not args.no_ledger)
    print(f"{out['checked']} records checked ({out['flagged']} with something to look at), "
          f"{out['skipped']} already up to date"
          + (f", anchored in {out['anchor']}" if out["anchor"] else ", nothing anchored"))
    if args.household:
        show(args.household)
    return 0


if __name__ == "__main__":
    sys.exit(main())
