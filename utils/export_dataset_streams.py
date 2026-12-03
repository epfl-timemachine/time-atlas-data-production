"""Package existing dataset RDE envelopes and their available shared resources as JSONL."""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile


RDE_ROOT = Path(__file__).resolve().parents[1] / "rde"
TYPES = {
    "historical_records": "historical_record", "observations": "observation",
    "points_of_interest": "point_of_interest", "geometries": "geometry",
    "areas": "area", "maps": "map", "layers": "layer",
}
# Legacy writers used both historical_records_1 and historical_records_[1].
BATCH = re.compile(r"(.+?)_(?:([0-9]+)|\[([0-9]+)\])$")
REFERENCES = {
    "dataset": {"has_areas": "area"},
    "historical_record": {"has_observations": "observation"},
    "observation": {"historical_record": "historical_record", "has_geometries": "geometry",
                    "part_of_point_of_interest": "point_of_interest"},
    "geometry": {"part_of_layer": "layer"},
    "layer": {"map": "map"},
    "map": {"areas": "area", "layers": "layer"},
}


def read_envelope(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def batches(folder, stem):
    """Select one complete series, including bracketed legacy shards."""
    numbered = []
    for path in folder.glob(f"{stem}_*.json"):
        match = BATCH.fullmatch(path.stem)
        if match and match[1] == stem:
            numbered.append((int(match[2] or match[3]), path))
    single = folder / f"{stem}.json"
    numbered.sort()
    if numbered:
        if single.exists() or [i for i, _ in numbered] != list(range(1, len(numbered) + 1)):
            raise ValueError(f"Ambiguous or incomplete {stem} series in {folder}")
        return [p for _, p in numbered]
    return [single] if single.exists() else []


def dataset_folders(root):
    for directory, children, files in os.walk(root):
        if {"dataset.json", "datasets.json"}.intersection(files):
            children.clear()
            yield Path(directory)
        else:
            children[:] = sorted(n for n in children if not n.startswith((".", "data_v"))
                                 and n not in {"src", "Archive", "archive", "data", "iiif", "__pycache__"})


def current_dataset(folder):
    versions = [read_envelope(p) for p in (folder / "dataset.json", folder / "datasets.json") if p.is_file()]
    ids = {v["rde_objects"][0]["id"] for v in versions if len(v["rde_objects"]) == 1}
    if len(ids) != 1 or any(len(v["rde_objects"]) != 1 for v in versions):
        raise ValueError(f"Expected one dataset identity in {folder}")
    return max(versions, key=lambda v: v["creation_time"])


def properties(obj):
    return obj.get("properties", obj)


def entity_id(obj):
    return obj.get("id") or properties(obj)["id"]


def shared_index(root):
    """Index IDs to envelope paths. A vector layer can contain unobserved features."""
    index = defaultdict(dict)
    paths = [*(root / "areas/data").glob("*.json"), *(root / "pois").glob("points_of_interest*.json")]
    overlapping_shards = []
    for folder in sorted((root / "maps").glob("*/")):
        for path in sorted(folder.glob("*.json")):
            match = BATCH.fullmatch(path.stem)
            # Some map folders retain obsolete shards beside the current geometry file.
            if match and (folder / f"{match[1]}.json").exists():
                overlapping_shards.append((path, folder / f"{match[1]}.json"))
                continue
            paths.append(path)
    for path in paths:
        envelope = read_envelope(path)
        for obj in envelope.get("rde_objects", []):
            kind = properties(obj)["rde_type"]
            uid = entity_id(obj)
            prior = index[kind].setdefault(uid, path)
            if prior != path:
                raise ValueError(f"Duplicate shared {kind} {uid} in {prior} and {path}")
    for shard, single in overlapping_shards:
        for obj in read_envelope(shard)["rde_objects"]:
            kind = properties(obj)["rde_type"]
            if index[kind].get(entity_id(obj)) != single:
                raise ValueError(f"{shard} contains a {kind} missing from {single}")
    return index


def write_package(folder, output, index, dataset):
    ds = dataset["rde_objects"][0]
    slug = ds["slug"]
    if not slug or Path(slug).name != slug or slug in {".", ".."}:
        raise ValueError(f"Invalid dataset slug in {folder}")
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"{slug}.jsonl"
    present = defaultdict(set)
    wanted = defaultdict(set)
    wanted["map"].update(uid for uid, path in index["map"].items() if path.parent.name == folder.name)
    counts = Counter()

    def emit(stream, envelope, kind, subset=None):
        objects = envelope["rde_objects"]
        if subset is not None:
            objects = [o for o in objects if entity_id(o) in subset]
        if not objects:
            return
        if envelope["type_in_file"] != [kind]:
            raise ValueError(f"Unexpected envelope types {envelope['type_in_file']} for {kind}")
        header = {k: v for k, v in envelope.items() if k != "rde_objects"}
        if kind in {"historical_record", "observation", "dataset", "point_of_interest"}:
            header["related_dataset_slugs"] = [slug]
        stream.write(json.dumps(header, ensure_ascii=False, separators=(",", ":"))[:-1] + ',"rde_objects":[')
        for i, obj in enumerate(objects):
            uid = entity_id(obj)
            fields = properties(obj)
            if uid in present[kind] or fields["rde_type"] != kind:
                raise ValueError(f"Duplicate ID or unexpected type for {kind} {uid} in {slug}")
            if kind == "historical_record" and fields["dataset"] != ds["id"]:
                raise ValueError(f"Historical record {uid} belongs to another dataset")
            if kind == "observation" and isinstance(fields["part_of_point_of_interest"], bool):
                raise ValueError(f"Run PoI post-production for {slug} before exporting (observation {uid})")
            present[kind].add(uid)
            for field, ref_kind in REFERENCES.get(kind, {}).items():
                refs = fields.get(field)
                if isinstance(refs, list):
                    wanted[ref_kind].update(refs)
                elif isinstance(refs, str):
                    wanted[ref_kind].add(refs)
            if i:
                stream.write(",")
            stream.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
        stream.write("]}\n")
        counts[kind] += len(objects)

    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output, delete=False) as stream:
        temp = Path(stream.name)
        try:
            emit(stream, dataset, "dataset")
            for stem, kind in TYPES.items():
                paths = batches(folder, stem)
                # This demo keeps the record shards from the same release in Archive.
                if not paths and slug == "switzerland-qbuildings" and stem == "historical_records":
                    paths = batches(folder / "Archive", stem)
                if not paths and stem == "areas":
                    paths = batches(folder / "data/area", stem)
                for path in paths:
                    emit(stream, read_envelope(path), kind)
            for kind in ("historical_record", "observation"):
                if missing := wanted[kind] - present[kind]:
                    raise ValueError(f"{slug} is missing {len(missing)} referenced {kind} objects")
            # Geometry files describe complete layers. Preserve their unobserved
            # polygons too. Area and PoI files may be shared by unrelated datasets.
            for kind in ("geometry", "layer", "map", "layer", "area", "point_of_interest"):
                by_path = defaultdict(set)
                for uid in wanted[kind] - present[kind]:
                    if path := index[kind].get(uid):
                        by_path[path].add(uid)
                for path, ids in sorted(by_path.items()):
                    env = read_envelope(path)
                    if kind == "geometry":
                        ids = {entity_id(o) for o in env["rde_objects"]} - present[kind]
                    emit(stream, env, kind, ids)
            stream.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    external = {kind: len(ids - present[kind]) for kind, ids in wanted.items() if ids - present[kind]}
    for left, right in combinations(present, 2):
        if overlap := len(present[left] & present[right]):
            print(f"{slug}: {overlap} UUIDs identify both {left} and {right} objects",
                  file=sys.stderr, flush=True)
    return target, counts, external


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", type=Path, nargs="*", help="Dataset directories (default: all production and demo datasets)")
    parser.add_argument("--rde-root", type=Path, default=RDE_ROOT)
    parser.add_argument("--output-dir", type=Path, help="Default: <rde-root>/streams")
    args = parser.parse_args()
    folders = args.folders or [d for group in ("datasets", "demo-datasets") for d in dataset_folders(args.rde_root / group)]
    by_slug = defaultdict(list)
    failed = False
    for folder in folders:
        try:
            dataset = current_dataset(folder)
            by_slug[dataset["rde_objects"][0]["slug"]].append((folder, dataset))
        except (KeyError, ValueError, OSError) as error:
            print(f"{folder}: {error}", file=sys.stderr, flush=True)
            failed = True
    index = shared_index(args.rde_root)
    for slug, sources in by_slug.items():
        if len(sources) > 1:
            print(f"Multiple folders publish dataset slug {slug}", file=sys.stderr, flush=True)
            failed = True
            continue
        folder, dataset = sources[0]
        try:
            path, counts, external = write_package(folder, args.output_dir or args.rde_root / "streams", index, dataset)
        except (KeyError, ValueError, OSError) as error:
            print(f"{folder}: {error}", file=sys.stderr, flush=True)
            failed = True
            continue
        print(f"{path.name}: {dict(counts)}" + (f" | external references: {external}" if external else ""), flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
