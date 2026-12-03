#!/usr/bin/env python3
"""Audit configured HR metadata cardinalities without changing dataset outputs.

Run from the repository root:
    source data-production-venv/bin/activate
    python utils/review_facetable_fields.py

The two candidate files contain only dataset slugs and operational field names.
The companion report records coverage, counts, values, and configuration issues.
"""

import argparse
import json
import math
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
HR_FILENAME = re.compile(r"historical_records(?:_\d+)?\.json\Z")


def is_rde_jsonl(path):
    """Exclude raw source and matching-tool JSONL files from dataset discovery."""
    with path.open(encoding="utf-8") as handle:
        first = next((line for line in handle if line.strip()), None)
    if first is None:
        return False
    envelope = json.loads(first)
    return isinstance(envelope, dict) and "rde_objects" in envelope and "type_in_file" in envelope


def dataset_folders(root):
    """Find outputs in nested dataset groups, excluding sources and archives."""
    found = set()
    for directory, children, files in os.walk(root):
        children[:] = [
            name for name in children
            if not name.startswith(".") and name.lower() not in {
                "src", "archive", "data", "iiif", "__pycache__", "ingest-assistant"
            } and not name.startswith("data_v")
        ]
        if any(name in {"dataset.json", "datasets.json"}
               or HR_FILENAME.fullmatch(name)
               or (name.endswith(".jsonl") and is_rde_jsonl(Path(directory) / name)) for name in files):
            found.add(Path(directory))
    # Keep top-level folders without generated data visible in coverage diagnostics.
    for folder in root.iterdir():
        if folder.is_dir() and not folder.name.startswith("."):
            if not any(path == folder or folder in path.parents for path in found):
                found.add(folder)
    return sorted(found)


def envelopes(path):
    """Read the standard RDE envelope format, including mixed JSONL exports."""
    with path.open(encoding="utf-8") as handle:
        if path.suffix == ".jsonl":
            for number, line in enumerate(handle, 1):
                if line.strip():
                    yield number, json.loads(line)
        else:
            yield None, json.load(handle)


def source_ref(path, line, envelope):
    return {
        "path": str(path),
        "line": line,
        "creation_time": envelope.get("creation_time", ""),
        "record_count": len(envelope["rde_objects"]),
    }


def discover(folder):
    """Choose the newest generated configuration and complete HR snapshot.

    Numbered JSON shards form one snapshot. A monolithic JSON or each JSONL
    export is an alternative snapshot, never an additional batch of records.
    Source/archive subfolders are deliberately excluded.
    """
    configurations = {}
    snapshots = defaultdict(list)
    for path in sorted(folder.iterdir()):
        if not path.is_file():
            continue
        if not (path.name in {"dataset.json", "datasets.json"}
                or HR_FILENAME.fullmatch(path.name)
                or (path.suffix == ".jsonl" and is_rde_jsonl(path))):
            continue
        for line, envelope in envelopes(path):
            records = envelope["rde_objects"]
            for dataset in records if "dataset" in envelope["type_in_file"] else []:
                identifier = dataset["id"]
                ref = source_ref(path, line, envelope)
                previous = configurations.get(identifier)
                if previous is None or ref["creation_time"] > previous[1]["creation_time"]:
                    configurations[identifier] = (dataset, ref)
            if "historical_record" in envelope["type_in_file"]:
                # The current serializers use one RDE type per envelope.
                if any(record["rde_type"] != "historical_record" for record in records):
                    raise ValueError(f"Mixed HR envelope: {path}")
                key = "json_shards" if re.fullmatch(r"historical_records_\d+\.json", path.name) else path.name
                snapshots[key].append(source_ref(path, line, envelope))
    if not snapshots:
        return configurations, [], []
    ordered = sorted(
        snapshots.values(),
        key=lambda refs: max(ref["creation_time"] for ref in refs),
        reverse=True,
    )
    selected = ordered[0]
    if any(re.fullmatch(r"historical_records_\d+\.json", Path(ref["path"]).name) for ref in selected):
        numbers = sorted(int(Path(ref["path"]).stem.rsplit("_", 1)[1]) for ref in selected)
        if numbers != list(range(1, len(numbers) + 1)):
            raise ValueError(f"Missing or duplicated HR shards in {folder}: {numbers}")
    return configurations, selected, [ref for refs in ordered[1:] for ref in refs]


def facet_members(value):
    """Explode one list level; preserve objects and nested arrays as atomic values."""
    for member in value if isinstance(value, list) else [value]:
        if member is None or (isinstance(member, float) and not math.isfinite(member)):
            continue
        yield member


def value_key(value):
    """Keep booleans distinct from numbers and object key order insignificant."""
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, (int, float)):
        return ("number", value)
    return ("json", json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False))


def audit(configurations, sources):
    counts = defaultdict(lambda: defaultdict(Counter))
    values = defaultdict(lambda: defaultdict(dict))
    populated = defaultdict(Counter)
    present = defaultdict(Counter)
    shapes = defaultdict(lambda: defaultdict(Counter))
    record_counts = Counter()
    seen_ids = set()
    for ref in sources:
        for line, envelope in envelopes(Path(ref["path"])):
            if line != ref["line"]:
                continue
            for record in envelope["rde_objects"]:
                identifier = record["dataset"]
                if identifier not in configurations:
                    raise ValueError(f"HR {record['id']} has no dataset configuration: {identifier}")
                if record["id"] in seen_ids:
                    raise ValueError(f"Duplicate HR UUID in selected snapshot: {record['id']}")
                seen_ids.add(record["id"])
                record_counts[identifier] += 1
                metadata = record.get("metadata") or {}
                for field, value in metadata.items():
                    present[identifier][field] += 1
                    shapes[identifier][field][type(value).__name__] += 1
                    members = {value_key(member): member for member in facet_members(value)}
                    if members:
                        populated[identifier][field] += 1
                    for key, member in members.items():
                        counts[identifier][field][key] += 1
                        values[identifier][field].setdefault(key, member)

    results = {}
    for identifier, (dataset, config_source) in configurations.items():
        configs = dataset.get("configuration", {}).get("metadata_field_config", [])
        config_by_id = {field["id"]: field for field in configs}
        if len(config_by_id) != len(configs):
            raise ValueError(f"Duplicate configured metadata field: {dataset['slug']}")
        field_results = {}
        fields = set(config_by_id) | set(present[identifier])
        for field in sorted(fields):
            cardinality = len(counts[identifier][field])
            config = config_by_id.get(field, {})
            distinct_values = values[identifier][field]
            field_results[field] = {
                "configured": field in config_by_id,
                "type": config.get("type"),
                "hidden": config.get("hidden", False),
                "indexable": config.get("indexable", False),
                "distinct_non_null_values": cardinality,
                "records_with_values": populated[identifier][field],
                "records_without_values": record_counts[identifier] - populated[identifier][field],
                "records_missing_field": record_counts[identifier] - present[identifier][field],
                "stored_value_types": dict(sorted(shapes[identifier][field].items())),
                "constant": cardinality == 1,
                "contains_objects": any(isinstance(value, dict) for value in distinct_values.values()),
                "contains_nested_lists": any(isinstance(value, list) for value in distinct_values.values()),
                # Complete value distributions for all fields under review.
                "values": [
                    {"value": distinct_values[key], "record_count": count}
                    for key, count in sorted(
                        counts[identifier][field].items(),
                        key=lambda pair: json.dumps(distinct_values[pair[0]], ensure_ascii=False, sort_keys=True),
                    )
                ] if cardinality <= 40 else None,
            }
        slug = dataset["slug"]
        if slug in results:
            raise ValueError(f"Duplicate dataset slug: {slug}")
        results[slug] = {
            "dataset_id": identifier,
            "historical_record_count": record_counts[identifier],
            "configuration_source": config_source,
            "historical_record_sources": sources,
            "fields": field_results,
        }
    return results


def candidate_maps(datasets):
    under_20, between_20_and_40 = {}, {}
    for slug, dataset in sorted(datasets.items()):
        fields = dataset["fields"]
        under_20[slug] = [
            name for name, field in fields.items()
            if field["configured"] and 1 <= field["distinct_non_null_values"] < 20
        ]
        between_20_and_40[slug] = [
            name for name, field in fields.items()
            if field["configured"] and 20 <= field["distinct_non_null_values"] <= 40
        ]
    return under_20, between_20_and_40


def diagnostics(datasets):
    """Surface fields whose cardinality needs context before enabling facets."""
    predicates = {
        "unconfigured_fields_under_20": lambda f: not f["configured"] and 1 <= f["distinct_non_null_values"] < 20,
        "unconfigured_fields_between_20_and_40": lambda f: not f["configured"] and 20 <= f["distinct_non_null_values"] <= 40,
        "configured_fields_without_values": lambda f: f["configured"] and not f["distinct_non_null_values"],
        "constant_candidates": lambda f: f["configured"] and f["constant"],
        "hidden_candidates": lambda f: f["configured"] and f["hidden"] and 1 <= f["distinct_non_null_values"] <= 40,
        "structured_value_candidates": lambda f: f["configured"] and (f["contains_objects"] or f["contains_nested_lists"]) and 1 <= f["distinct_non_null_values"] <= 40,
    }
    return {
        diagnostic: {
            slug: {name: field["distinct_non_null_values"] for name, field in dataset["fields"].items() if predicate(field)}
            for slug, dataset in sorted(datasets.items())
            if any(predicate(field) for field in dataset["fields"].values())
        }
        for diagnostic, predicate in predicates.items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datasets-root", type=Path, action="append",
                        help="Repeat to audit multiple roots; defaults to rde/datasets and rde/demo-datasets")
    parser.add_argument("--output-dir", type=Path, default=REPO_ROOT / "reports/facetable-fields")
    args = parser.parse_args()
    datasets, skipped, alternatives = {}, {}, {}
    roots = args.datasets_root or [REPO_ROOT / "rde/datasets", REPO_ROOT / "rde/demo-datasets"]
    folders = sorted({folder for root in roots if root.exists() for folder in dataset_folders(root)})
    for folder in folders:
        configurations, sources, ignored = discover(folder)
        if not sources or not configurations:
            skipped[str(folder)] = {
                "reason": "No generated HR snapshot or dataset configuration available",
                "has_configuration": bool(configurations),
                "has_historical_records": bool(sources),
            }
            continue
        result = audit(configurations, sources)
        for slug, data in result.items():
            if slug in datasets:
                raise ValueError(f"Dataset slug appears in multiple folders: {slug}")
            data["folder"] = str(folder)
            datasets[slug] = data
            if ignored:
                alternatives[slug] = ignored
        print(f"{folder.name}: {sum(d['historical_record_count'] for d in result.values()):,} HRs", flush=True)
    first, second = candidate_maps(datasets)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scope": "Current generated local outputs in the selected roots, including nested dataset groups",
        "dataset_roots": [str(root) for root in roots],
        "methodology": {
            "under_20": "1 <= distinct non-null values < 20",
            "between_20_and_40": "20 <= distinct non-null values <= 40 (inclusive)",
            "fields": "Primary maps use configuration.metadata_field_config[].id verbatim; unconfigured HR metadata is reported separately",
            "nulls": "Missing fields, JSON null, non-finite numbers, and empty lists contribute no values; literal strings including empty strings and 'null' remain values",
            "lists": "Count individual list members, deduplicated within each HR; objects/nested lists are atomic, with object key order ignored",
            "normalization": "Preserve case, whitespace, spelling, and scalar types; equal finite numbers are one value; booleans are distinct from numbers",
            "eligibility": "Include constants, hidden fields, non-indexable fields, and all metadata types when they meet the requested numerical rule; omit zero-value fields",
            "snapshots": "Choose the newest configuration and complete HR snapshot by envelope creation_time; include every numbered shard once; exclude alternate exports and archive/source subfolders",
        },
        "summary": {
            "datasets_reviewed": len(datasets),
            "historical_records_reviewed": sum(d["historical_record_count"] for d in datasets.values()),
            "configured_fields_reviewed": sum(f["configured"] for d in datasets.values() for f in d["fields"].values()),
            "fields_under_20": sum(map(len, first.values())),
            "fields_between_20_and_40": sum(map(len, second.values())),
        },
        "skipped_folders": skipped,
        "ignored_alternate_snapshots": alternatives,
        "diagnostics": diagnostics(datasets),
        "datasets": dict(sorted(datasets.items())),
    }
    # Keep provenance portable in the saved report.
    def portable(value):
        if isinstance(value, dict):
            return {portable(key): portable(item) for key, item in value.items()}
        if isinstance(value, list):
            return [portable(item) for item in value]
        if isinstance(value, str) and value.startswith(str(REPO_ROOT) + "/"):
            return str(Path(value).relative_to(REPO_ROOT))
        return value

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, data in {
        "under_20.json": first,
        "between_20_and_40.json": second,
        "review_details.json": portable(report),
    }.items():
        (args.output_dir / name).write_text(
            json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
        )
    print(json.dumps(report["summary"]))


if __name__ == "__main__":
    main()
