"""Produce the 1947 Venice commercial guide dataset from an external input mount.

The source CSV contains one geocoded commercial entry per row and no durable
record identifier. Deterministic UUIDs therefore use the 1-based source-row
number from the checksum-pinned CSV snapshot. Each row produces one Historical
Record and one point Observation. Points of Interest are intentionally deferred
to the repository's post-production aggregation workflow.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
from shapely.geometry import Point

from timeatlas import (
    Annotation,
    Collection,
    Dataset,
    Document,
    HistoricalRecord,
    MultiLingualValue,
    Observation,
    Page,
    ParadataValues,
    RDECollection,
    RDETimeRange,
    UUIDManager,
    datetime_from_int,
)


SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "dataproduction_config.json"
SOURCE_CSV_NAME = "geo_inside_venice_occupation_20260810_151326.csv"
IMAGE_TABLE_NAME = "1947_img_wh.csv"
EXPECTED_SOURCE_SHA256 = "a83854d1ccfb698bb2fdaf11de69957bb930fa102daa64a4617f68452a303699"
EXPECTED_IMAGE_TABLE_SHA256 = "614c6cb014e598aa0fa7ff5c77c36de99f449b45f5c612f6026da6704ba71ace"
EXPECTED_RECORD_COUNT = 16_391
EXPECTED_IMAGE_COUNT = 575
IIIF_BASE_URL = "https://image-timemachine.epfl.ch/iiif/3"
IIIF_OBJECT_PREFIX = "venice/commercial_guides/1947"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def require_source_snapshot(path: Path, expected_sha256: str) -> None:
    if not path.is_file():
        raise FileNotFoundError(path)
    actual = sha256(path)
    if path.name == IMAGE_TABLE_NAME and actual != expected_sha256:
        # The host inventory includes an additional image_url column. Verify
        # every consumed value and its row order against the pinned export.
        columns = ["filename", "width", "height", "media_type"]
        table = pd.read_csv(path, usecols=columns, dtype=str)
        canonical = table[columns].to_csv(index=False, lineterminator="\n")
        actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if actual != expected_sha256:
        raise ValueError(
            f"Source checksum mismatch for {path.name}: expected {expected_sha256}, found {actual}"
        )


def text_or_none(value) -> str | None:
    if value is None or (not isinstance(value, (list, dict)) and pd.isna(value)):
        return None
    text = str(value).strip()
    return text or None


def first_text(row: pd.Series, fields: list[str]) -> str | None:
    for field in fields:
        value = text_or_none(row.get(field))
        if value:
            return value
    return None


def parse_candidate_doors(value) -> list[dict] | None:
    raw = text_or_none(value)
    if raw is None:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("all_doors must decode to a JSON list")
    return parsed


def normalize_scalar(value):
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return value
    if pd.isna(value):
        return None
    if isinstance(value, np.generic):
        return value.item()
    return value


def prepare_records(source_csv: Path) -> pd.DataFrame:
    df = pd.read_csv(source_csv, low_memory=False)
    if len(df) != EXPECTED_RECORD_COUNT:
        raise ValueError(f"Expected {EXPECTED_RECORD_COUNT:,} rows, found {len(df):,}")

    required = {
        "Name",
        "Address",
        "occupation",
        "matched_lat",
        "matched_lon",
        "page_num",
        "section",
    }
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Source CSV is missing required columns: {sorted(missing)}")
    if df[["matched_lat", "matched_lon"]].isna().any(axis=None):
        raise ValueError("Every source row must have matched coordinates")
    if ((df["matched_lat"].abs() > 90) | (df["matched_lon"].abs() > 180)).any():
        raise ValueError("Source coordinates fall outside WGS84 bounds")

    df.insert(0, "source_row_number", np.arange(1, len(df) + 1, dtype=int))
    df["display_name"] = df.apply(
        lambda row: first_text(row, ["Name"])
        or f"Commercial entry — {first_text(row, ['Address']) or 'address not recorded'}",
        axis=1,
    )
    df["display_occupation"] = df.apply(
        lambda row: first_text(row, ["occupation", "Profession", "Category", "Role"])
        or str(row["section"]).replace("_", " ").title(),
        axis=1,
    )
    df["all_doors"] = df["all_doors"].apply(parse_candidate_doors)
    df["sestiere_implied"] = df["sestiere_implied"].map({True: "true", False: "false"})
    return df


def prepare_pages(image_table: Path, input_dir: Path) -> pd.DataFrame:
    pages = pd.read_csv(image_table)
    if len(pages) != EXPECTED_IMAGE_COUNT:
        raise ValueError(f"Expected {EXPECTED_IMAGE_COUNT} page images, found {len(pages)}")
    if not pages["filename"].is_unique:
        raise ValueError("Image table filenames must be unique")
    if pages[["width", "height"]].le(0).any(axis=None):
        raise ValueError("Every page image must have positive dimensions")

    pages["page_num"] = pages["filename"].str.extract(r"(\d+)")[0].astype(int)
    if set(pages["page_num"]) != set(range(1, EXPECTED_IMAGE_COUNT + 1)):
        raise ValueError("Image table must cover pages 1 through 575 exactly once")
    missing_files = [
        filename
        for filename in pages["filename"]
        if not (input_dir / "pages" / Path(filename).name).is_file()
    ]
    if missing_files:
        raise FileNotFoundError(f"Missing page images: {missing_files[:10]}")
    return pages.sort_values("page_num").reset_index(drop=True)


def annotation_text(row: pd.Series) -> str:
    parts = [row["display_name"], row["display_occupation"], text_or_none(row["Address"])]
    return "<br>".join(html.escape(part) for part in parts if part)


def build_dataset(input_dir: Path, output_dir: Path) -> None:
    source_csv = input_dir / SOURCE_CSV_NAME
    image_table = input_dir / IMAGE_TABLE_NAME
    require_source_snapshot(source_csv, EXPECTED_SOURCE_SHA256)
    require_source_snapshot(image_table, EXPECTED_IMAGE_TABLE_SHA256)

    with CONFIG_PATH.open(encoding="utf-8") as stream:
        config = json.load(stream)
    uuid_manager = UUIDManager(config["UUID_NAMESPACE"])
    slug = config["DATASET_CONFIGURATION"]["slug"]
    dataset_id = uuid_manager._generate_uuid(slug)
    time_range = RDETimeRange(
        datetime_from_int(config["TIMERANGE_MINIMUM"]),
        datetime_from_int(config["TIMERANGE_MAXIMUM"], match_to_end=True),
    )

    df = prepare_records(source_csv)
    pages_df = prepare_pages(image_table, input_dir)
    missing_page_images = sorted(set(df["page_num"].astype(int)) - set(pages_df["page_num"]))
    if missing_page_images:
        raise ValueError(f"Record pages have no corresponding image: {missing_page_images}")

    metadata_columns = list(config["DATASET_CONFIGURATION"]["labels"])
    records: list[HistoricalRecord] = []
    observations: list[Observation] = []
    annotations_by_page: dict[int, list[Annotation]] = {}

    for _, row in df.iterrows():
        source_seed = f"source-row-{int(row['source_row_number'])}"
        historical_record = HistoricalRecord(
            id=(uuid_manager, source_seed),
            dataset=dataset_id,
            time_range=time_range,
            paradata=ParadataValues.AI,
            has_observations=[],
            metadata={column: normalize_scalar(row[column]) for column in metadata_columns},
        )
        observation = Observation(
            id=(uuid_manager, source_seed),
            historical_record=historical_record.id,
            geometry=Point(float(row["matched_lon"]), float(row["matched_lat"])),
            has_geometries=[],
            part_of_point_of_interest=True,
        )
        historical_record.has_observations = [observation.id]
        records.append(historical_record)
        observations.append(observation)

        page_number = int(row["page_num"])
        annotations_by_page.setdefault(page_number, []).append(
            Annotation(
                id=(uuid_manager, f"page-{page_number}-hr-{historical_record.id}"),
                lang="it",
                value=annotation_text(row),
                hr_id=historical_record.id,
            )
        )

    manifest_id = uuid_manager._generate_uuid(f"manifest_{slug}")
    pages: list[Page] = []
    for _, row in pages_df.iterrows():
        page_number = int(row["page_num"])
        filename = Path(row["filename"]).name
        pages.append(
            Page(
                id=(uuid_manager, f"manifest-{manifest_id}-page-{page_number}"),
                label=MultiLingualValue({"it": [f"p. {page_number}"]}),
                format=str(row["media_type"]),
                range_idx=page_number,
                height=int(row["height"]),
                width=int(row["width"]),
                object_ref=f"{IIIF_OBJECT_PREFIX}/{filename}",
                annotations=annotations_by_page.get(page_number),
            )
        )

    manifest_label = MultiLingualValue(
        {
            "en": ["1947 Commercial Guide of Venice and its Province"],
            "it": ["Guida commerciale di Venezia e provincia, 1947"],
        }
    )
    document = Document(id=manifest_id, label=manifest_label, items=pages)
    collection_id = uuid_manager._generate_uuid(f"collection_{slug}")
    iiif_collection = Collection(
        id=collection_id,
        label=manifest_label,
        items=[document],
    )

    previous_cwd = Path.cwd()
    try:
        os.chdir(SCRIPT_DIR)
        dataset = Dataset.constructor_from_dataconfiguration_file_and_dataframe(
            str(CONFIG_PATH),
            df[metadata_columns],
            sources=[collection_id],
            ds_id=dataset_id,
        )
    finally:
        os.chdir(previous_cwd)
    dataset.version = "1.0.0"

    rde_collection = RDECollection(records + observations + [dataset])
    rde_collection.validate_data()

    output_dir.mkdir(parents=True, exist_ok=True)
    rde_collection.save_rde_to_files(
        str(output_dir),
        overwrite=True,
        rde_types=[HistoricalRecord, Observation, Dataset],
        dataset_slug=slug,
    )
    dataset_path = output_dir / "dataset.json"
    if dataset_path.exists():
        os.replace(dataset_path, output_dir / "datasets.json")

    manifests_dir = output_dir / "iiif" / "manifests"
    collections_dir = output_dir / "iiif" / "collections"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    collections_dir.mkdir(parents=True, exist_ok=True)
    with (manifests_dir / f"{manifest_id}.json").open("w", encoding="utf-8") as stream:
        json.dump(document.to_iiif(uuid_manager, IIIF_BASE_URL), stream, indent=2, ensure_ascii=False)
    with (collections_dir / f"{collection_id}.json").open("w", encoding="utf-8") as stream:
        json.dump(iiif_collection.to_iiif(IIIF_BASE_URL), stream, indent=2, ensure_ascii=False)

    stale_dataset_path = output_dir / "dataset.json"
    if stale_dataset_path.exists():
        stale_dataset_path.unlink()
    print(
        f"Produced {len(records):,} Historical Records, {len(observations):,} observations, "
        f"{len(pages):,} IIIF canvases, one manifest, one collection, and one dataset."
    )
    print(f"Dataset UUID: {dataset.id}")
    print(f"IIIF collection UUID: {collection_id}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=Path("/inputs"),
        help="Read-only source directory mounted into the container (default: /inputs).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=SCRIPT_DIR,
        help="Directory for generated RDE and IIIF files (default: dataset script directory).",
    )
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_args()
    build_dataset(arguments.input_dir.resolve(), arguments.output_dir.resolve())
