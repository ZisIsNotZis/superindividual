"""Freeze the next district benchmark without replacing the prior run artifacts."""

import argparse
from collections import Counter
from pathlib import Path
from shutil import copytree

from .benchmark import dump, load
from .district import START
from .district_v2_long import context_series
from .district_v2_profiles import profile_probes, profiles
from .district_v2_series import series
from .node import encoded


def save(path, records):
    with path.open("wb") as file:
        for record in records:
            file.write(encoded(record))


def fixed_events(source, prefix, related_only=False):
    schedule = load(source / "schedule.jsonl")
    rubrics = load(source / "rubrics.jsonl")
    cards = {r["trace"]: r for r in rubrics}
    labels = {r["trace"]: f'{prefix}-{r["trace"]}' for r in schedule if r["type"] == "say"}
    permitted = {r["trace"] for r in rubrics if r["group"] == "ordinary"}
    if related_only:
        permitted = {source for r in rubrics if r["group"] != "ordinary" for source in {r["trace"], *r["sources"]}}
    records = []
    for row in schedule:
        if row["type"] != "say" or row["trace"] not in permitted and related_only:
            continue
        trace = row["trace"]
        record = {k: v for k, v in row.items() if k not in {"type", "trace"}}
        record["label"] = labels[trace]
        if trace in cards:
            card = cards[trace]
            record["check"] = {k: v for k, v in card.items()
                               if k in {"group", "family", "rubric", "exact", "numeric", "difficulty"}}
            record["check"]["window"] = card["by"] - card["from"]
            record["check"]["sources"] = [labels[t] for t in card["sources"]]
        records.append(record)
    return records


def build(source, out, pressure, start=START, seed=924, *, overload=None):
    out.mkdir(parents=True, exist_ok=False)
    copytree(source / "assets", out / "assets")
    people = [p for p in load(source / "world.jsonl") if "occupation" in p]
    registered = profiles(people, start)
    probes = profile_probes(people, start, corrected=False)
    corrected_probes = profile_probes(people, start)
    everyday = list(series(people, start, seed))
    # Spaced long inputs keep the role of working memory observable between compactions.
    long = context_series(people[:16], start + 86400, seed + 1, documents=24, length=12000)
    smoke = context_series(people[:8], start + 86400, seed + 1, documents=3, length=1400)
    for suite in (long, smoke):
        for i, conversation in enumerate(suite):
            conversation["at"] += i * 6 * 3600
    background = fixed_events(source, "district")
    related = fixed_events(source, "district", related_only=True)
    waves = fixed_events(pressure, "pressure")
    overloaded = fixed_events(overload or pressure.with_name("district-overload"), "overload")
    for name, rows in {
        "world": people, "profiles": registered, "series": everyday, "district": background,
        "related": related, "pressure": waves, "long": long, "long-smoke": smoke,
        "profile-probes": probes, "profile-corrected": corrected_probes, "overload": overloaded,
    }.items():
        save(out / f"{name}.jsonl", rows)
    counts = {
        "version": 2, "seed": seed, "start": start, "days": 84, "people": len(people),
        "profiles": len(registered), "series": len(everyday), "series_turns": sum(len(r["turns"]) for r in everyday),
        "fixed_utterances": len(background), "related_utterances": len(related), "pressure_utterances": len(waves),
        "long_context_chars": sum(len(r["turns"][0]["content"]) for r in long), "overload_utterances": len(overloaded),
        "profile_probes": len(corrected_probes),
        "families": dict(Counter(t["family"] for r in everyday for t in r["turns"] if "family" in t)),
    }
    dump(out / "manifest.json", counts)
    return counts


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, default=Path("research/district-data"))
    cli.add_argument("--pressure", type=Path, default=Path("research/district-double"))
    cli.add_argument("--overload", type=Path, default=Path("research/district-overload"))
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    print(build(args.source, args.out, args.pressure, overload=args.overload))


if __name__ == "__main__":
    main()
