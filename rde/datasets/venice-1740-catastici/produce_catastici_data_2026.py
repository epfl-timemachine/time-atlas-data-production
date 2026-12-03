"""Produce the 2026-05-12 release of the 1740 Venetian Catastici.

The latest GeoJSON no longer carries image paths. This pipeline restores them
without relying on row order:

* unchanged records join to the checksum-pinned 2025 source by ``uid``;
* six corrected San Cancian/San Cassiano identifiers use documented aliases or
  same-page neighbours;
* the newly transcribed San Martino records use the page boundaries encoded in
  the existing image filenames.

Existing HR and Observation UUIDs are preserved through a legacy UID-to-index
map. New San Martino entities use deterministic UID-based seeds. Points of
Interest remain the responsibility of the post-production merge workflow.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, OrderedDict
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]
for import_path in (REPO_ROOT, REPO_ROOT / "time-atlas-python"):
    if str(import_path) not in sys.path:
        sys.path.insert(0, str(import_path))

from timeatlas import (  # noqa: E402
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
    csv_seed,
    datetime_from_int,
    ordered_dict_to_iiif_toc_structure,
)


CONFIG_PATH = SCRIPT_DIR / "dataproduction_config_2026.json"
LATEST_SOURCE = SCRIPT_DIR / "src" / "1740_Catastici_2026-05-12_crs84.geojson"
LEGACY_SOURCE = SCRIPT_DIR / "src" / "1740_Catastici_2025-09-24.geojson"
IMAGE_TABLE = SCRIPT_DIR / "src" / "imgs_width_height_format.csv"
TIF_TABLE_DIR = SCRIPT_DIR / "src" / "tif_img_wh"
TOC_TABLE = SCRIPT_DIR / "src" / "toc_values.csv"
EXPECTED_LATEST_SHA256 = "34e70d69815f303d7e81296b0f2f5d9f00cfb7d95731cf46b337e8d5abb74b44"
EXPECTED_LEGACY_SHA256 = "20e470c3e9812b7313095dd6389d3c2a6044847d53fee944163a2a208224c815"
EXPECTED_LATEST_ROWS = 32_361
EXPECTED_LEGACY_ROWS = 31_743
IIIF_BASE_URL = "https://image-timemachine.epfl.ch/iiif/3"

VOLUME_NAMES = {
    434: "San Marco",
    435: "Castello",
    436: "Cannaregio",
    437: "San Polo",
    438: "Santa Croce",
    439: "Dorsoduro",
    440: "Ghetto",
}
VOLUME_CITATIONS = {
    volume: (
        "Archivio di Stato di Venezia, Dieci Savi alle Decime di Rialto, "
        "Deputazioni Unite, Commisurazione delle imposte, Catastici di Venezia, "
        f"Catastico di {name}, b. {volume}"
    )
    for volume, name in VOLUME_NAMES.items()
}

# The 2025 source used a/b suffixes to keep colliding CNC identifiers unique.
# The 2026 source corrects one member to CSS and removes both suffixes.
IDENTITY_ALIASES = {
    "CNC-0027": "CNC-0027b",
    "CSS-0027": "CNC-0027a",
    "CNC-0278": "CNC-0278b",
    "CSS-0278": "CNC-0278a",
    "CNC-0562": "CNC-0562b",
    "CSS-0562": "CNC-0562a",
}

KNOWN_JPEG_RENAMES = {
    "434_SMarco/2_SBasso/SBasso_0_1.png": "434_SMarco/2_SBasso/SBasso_0_01.png",
    "434_SMarco/3_SZiminian/SZiminian_0_1.png": "434_SMarco/3_SZiminian/SZiminian_0_01.png",
    "434_SMarco/3_SZiminian/SZiminian_1_9.png": "434_SMarco/3_SZiminian/SZiminian_1_09.png",
    "434_SMarco/7_SBortolomio/SBortolomio_0_1.png": "434_SMarco/7_SBortolomio/SBortolomio_0_01.png",
    "434_SMarco/4_SMoise/SMoise_60_643.png": "434_SMarco/4_SMoise/SMoise_60_693.png",
    "436_Cannaregio/11_SCancian/SCancian_0_1.png": "436_Cannaregio/11_SCancian/SCancian_0_01.png",
    "437_SPolo/1_SPolo/SPolo_12_85.png": "437_SPolo/1_SPolo/SPolo_12_86.png",
    "438_SCroce/2_SCassiano/SCassiano_0_1.png": "438_SCroce/2_SCassiano/SCassiano_0_01.png",
    "439_Dorsoduro/5_SBarnaba/SBarnaba_11_103.png": "439_Dorsoduro/5_SBarnaba/SBarnaba__11_103.png",
    "439_Dorsoduro/9_SBaseggio/SBaseggio_0_1.png": "439_Dorsoduro/9_SBaseggio/SBaseggio_0_01.png",
    "440_Ghetto/1_GhettoVecchio/57_407.png": "440_Ghetto/1_GhettoVecchio/57_407.jpg",
}

MANUAL_TOC_STARTS = {
    "435_Castello/4_SMartin/SMartin_0_1.png": "/catastici/Catastici-435/4/0565.tif",
    "436_Cannaregio/12_SGiovanniGrisostomo/SGiovanniGrisostomo_0_ni.png": "/catastici/Catastici-436/11/1519.tif",
    "438_SCroce/10_SSalvadorMurano/SSalvadorMurano_0.png": "/catastici/Catastici-438/10/1263.tif",
    "438_SCroce/11_SStefanoMurano/SStefanoMurano_0.png": "/catastici/Catastici-438/11/1279.tif",
    "438_SCroce/12_SMartinMurano/SMartinMurano_0.png": "/catastici/Catastici-438/12/1491.tif",
    "438_SCroce/13_SDonatoMurano/SDonatoMurano_0.png": "/catastici/Catastici-438/13/1555.tif",
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def require_snapshot(path: Path, expected: str) -> None:
    if not path.is_file():
        raise FileNotFoundError(path)
    actual = sha256(path)
    if actual != expected:
        raise ValueError(f"Checksum mismatch for {path.name}: expected {expected}, found {actual}")


def normalize_scalar(value):
    if value is None:
        return None
    if isinstance(value, np.generic):
        value = value.item()
    if not isinstance(value, (list, dict)) and pd.isna(value):
        return None
    if isinstance(value, str) and value.lower() == "nan":
        return None
    return value


def normalize_tif_path(path: str) -> str:
    path = str(path).strip()
    if path.startswith("/catastici/"):
        return path
    if path.startswith("Catastici-"):
        return f"/catastici/{path}"
    raise ValueError(f"Unrecognized TIF path: {path}")


def uid_number(uid: str) -> int:
    match = re.fullmatch(r"[A-Z]+-(\d+)[a-z]?", uid)
    if not match:
        raise ValueError(f"Cannot extract numeric component from UID {uid}")
    return int(match.group(1))


def volume_from_paths(tif_path: str | None, jpeg_path: str | None) -> int:
    for path in (tif_path, jpeg_path):
        if path is None or pd.isna(path):
            continue
        match = re.search(r"Catastici-(\d+)", str(path)) or re.match(r"(\d+)_", str(path))
        if match:
            return int(match.group(1))
    raise ValueError(f"Cannot derive volume from TIF={tif_path!r}, JPEG={jpeg_path!r}")


def selected_image_path(tif_path: str | None, jpeg_path: str | None) -> str:
    if tif_path is not None and not pd.isna(tif_path):
        return str(tif_path)
    if jpeg_path is not None and not pd.isna(jpeg_path):
        return str(jpeg_path)
    raise ValueError("Record has neither a TIF nor a JPEG/PNG source path")


def normalize_jpeg_path(path: str | None, known_files: set[str]) -> str | None:
    if path is None or pd.isna(path):
        return None
    path = str(path)
    candidates = [path, KNOWN_JPEG_RENAMES.get(path, path)]
    transformed = (
        path.replace("Beneto", "Benetto")
        .replace("Basegio", "Baseggio")
        .replace("SGiovanniElmosinario", "SGiovanniNovo")
        .replace("SSimeonProfeta", "SSimonProfeta")
        .replace("SSimeonApostolo", "SSimonPiccolo")
        .replace("SGiovanniDecollato", "SGiovannidecollato")
        .replace("SNicolo", "SanNicolo")
        .replace("SRaffael", "AngeloRaffael")
    )
    if transformed.startswith("435_Castello/"):
        transformed = transformed.replace("Nuovo", "Novo").replace("Pietro", "Piero")
    candidates.extend([transformed, KNOWN_JPEG_RENAMES.get(transformed, transformed)])
    for candidate in candidates:
        if candidate in known_files:
            return candidate
    raise ValueError(f"Image-table filename not found for {path}")


def infer_same_page_neighbour(uid: str, legacy: pd.DataFrame) -> tuple[str, str]:
    prefix = uid.split("-", 1)[0]
    number = uid_number(uid)
    candidates = legacy[legacy["uid"].str.startswith(f"{prefix}-")].copy()
    candidates["uid_number"] = candidates["uid"].map(uid_number)
    lower = candidates[candidates["uid_number"] < number].sort_values("uid_number").tail(1)
    upper = candidates[candidates["uid_number"] > number].sort_values("uid_number").head(1)
    if lower.empty or upper.empty:
        raise ValueError(f"Cannot bracket missing image mapping for {uid}")
    lower_paths = (lower.iloc[0]["path_img"], lower.iloc[0]["tif_path_img"])
    upper_paths = (upper.iloc[0]["path_img"], upper.iloc[0]["tif_path_img"])
    if lower_paths != upper_paths:
        raise ValueError(f"Neighbours of {uid} do not agree on a page: {lower_paths} vs {upper_paths}")
    return lower_paths


def martin_page_boundaries(image_table: pd.DataFrame) -> list[tuple[int, int, str]]:
    result = []
    pattern = re.compile(r".*/SMartin_(\d+)_(\d+)\.png$")
    for filename in image_table["filename"]:
        match = pattern.fullmatch(str(filename))
        if match and str(filename).startswith("435_Castello/4_SMartin/"):
            result.append((int(match.group(1)), int(match.group(2)), str(filename)))
    result.sort(key=lambda value: value[1])
    if [page for page, _, _ in sorted(result)] != list(range(44)):
        raise ValueError("San Martino image table must contain page indices 0 through 43")
    return result


def resolve_image_paths(latest: gpd.GeoDataFrame, legacy: gpd.GeoDataFrame, image_table: pd.DataFrame) -> Counter:
    legacy_by_uid = legacy.set_index("uid")[["path_img", "tif_path_img"]].to_dict("index")
    known_jpegs = set(image_table["filename"].astype(str))
    martin_pages = martin_page_boundaries(image_table)
    strategies: Counter = Counter()
    paths: list[tuple[str, str]] = []

    for uid in latest["uid"].astype(str):
        if uid in legacy_by_uid:
            path_img = legacy_by_uid[uid]["path_img"]
            tif_path = legacy_by_uid[uid]["tif_path_img"]
            strategy = "legacy_uid"
        elif uid.startswith("CNC-") and uid in IDENTITY_ALIASES:
            legacy_paths = legacy_by_uid[IDENTITY_ALIASES[uid]]
            path_img = legacy_paths["path_img"]
            tif_path = legacy_paths["tif_path_img"]
            strategy = "documented_alias"
        elif uid.startswith("CSS-") and uid in IDENTITY_ALIASES:
            path_img, tif_path = infer_same_page_neighbour(uid, legacy)
            strategy = "same_page_neighbours"
        elif uid.startswith("MRT-"):
            number = uid_number(uid)
            matching_page = next((entry for entry in martin_pages if number <= entry[1]), None)
            if matching_page is None:
                # The refreshed transcription extends the final image's record
                # numbering from 562 to 573 without adding another page image.
                matching_page = martin_pages[-1]
                strategy = "san_martino_final_page_extension"
            else:
                strategy = "san_martino_page_boundaries"
            page, _, path_img = matching_page
            tif_path = f"/catastici/Catastici-435/4/{565 + page:04d}.tif"
        else:
            raise ValueError(f"No image-path strategy for {uid}")
        path_img = normalize_jpeg_path(path_img, known_jpegs)
        tif_path = normalize_tif_path(tif_path) if tif_path is not None and not pd.isna(tif_path) else None
        if path_img is None and tif_path is None:
            raise ValueError(f"No usable source image for {uid}")
        paths.append((path_img, tif_path))
        strategies[strategy] += 1

    latest[["path_img", "tif_path_img"]] = pd.DataFrame(paths, index=latest.index)
    return strategies


def jpeg_parts(filename: str) -> tuple[int, int, int, str]:
    volume_part, parish_part, file_part = filename.split("/")
    volume = int(volume_part.split("_", 1)[0])
    parish = int(parish_part.split("_", 1)[0])
    page = int(file_part.split("_", 1)[0]) if volume == 440 else int(re.search(r"_(\d+)(?:_|\.)", file_part).group(1))
    parish_name = re.sub(r"(?<!^)([A-Z])", r" \1", parish_part.split("_", 1)[1]).replace("S ", "San ")
    return volume, parish, page, parish_name


def build_page_table(image_table: pd.DataFrame) -> pd.DataFrame:
    tif_parts = []
    for csv_path in sorted(TIF_TABLE_DIR.glob("catastici_1740_4*.csv")):
        volume = int(csv_path.stem.rsplit("_", 1)[1])
        table = pd.read_csv(csv_path)
        for _, row in table.iterrows():
            relative = str(row["filename"])
            filename = f"/catastici/Catastici-{volume}/{relative}"
            parts = Path(relative).parts
            tif_parts.append(
                {
                    "filename": filename,
                    "width": int(row["width"]),
                    "height": int(row["height"]),
                    "media_type": str(row["media_type"]),
                    "volume_number": volume,
                    "physical_parish": int(parts[-2]) if len(parts) == 2 else 0,
                    "page_index": int(Path(parts[-1]).stem),
                }
            )
    tif_df = pd.DataFrame(tif_parts).sort_values(["volume_number", "page_index", "physical_parish"])

    toc = pd.read_csv(TOC_TABLE)
    manual_by_jpeg = dict(MANUAL_TOC_STARTS)
    starts = {}
    for _, row in toc.iterrows():
        raw_path = row.get("path_tif")
        if raw_path is None or pd.isna(raw_path):
            raw_path = manual_by_jpeg.get(str(row["filename"]))
        if raw_path is None:
            continue
        starts[normalize_tif_path(raw_path)] = (
            int(row["parish_number"]),
            "Santa Croce" if str(row["volume"]) == "San Croce" else str(row["volume"]),
            str(row["parish"]),
        )

    labelled = []
    current_volume = None
    current = None
    for _, row in tif_df.iterrows():
        volume = int(row["volume_number"])
        if volume != current_volume:
            current_volume = volume
            current = (0, VOLUME_NAMES[volume], "index")
        if row["filename"] in starts:
            current = starts[row["filename"]]
        labelled.append((*current,))
    tif_df[["parish_number", "volume", "parish"]] = pd.DataFrame(labelled, index=tif_df.index)

    ghetto = image_table[image_table["filename"].str.startswith("440_Ghetto/")].copy()
    parsed = ghetto["filename"].map(jpeg_parts)
    ghetto[["volume_number", "parish_number", "page_index", "parish"]] = pd.DataFrame(parsed.tolist(), index=ghetto.index)
    ghetto["volume"] = "Ghetto"
    first_six = ghetto.sort_values(["parish_number", "page_index"]).head(6).index
    ghetto.loc[first_six, ["parish_number", "parish"]] = [0, "index"]

    pages = pd.concat([tif_df.drop(columns="physical_parish"), ghetto], ignore_index=True)
    pages["parish_number"] = pages["parish_number"].astype(int)
    return pages.sort_values(["volume_number", "parish_number", "page_index"]).reset_index(drop=True).reset_index()


def annotation_text(metadata: dict) -> str:
    values = [metadata.get(key) for key in ("place", "function", "ten_name", "owner_name", "an_rendi")]
    return " | ".join(str(value) for value in values if value is not None and str(value).strip())


def generate(output_dir: Path) -> None:
    require_snapshot(LATEST_SOURCE, EXPECTED_LATEST_SHA256)
    require_snapshot(LEGACY_SOURCE, EXPECTED_LEGACY_SHA256)
    with CONFIG_PATH.open(encoding="utf-8") as stream:
        config = json.load(stream)

    latest = gpd.read_file(LATEST_SOURCE).to_crs("EPSG:4326")
    legacy = gpd.read_file(LEGACY_SOURCE)
    if len(latest) != EXPECTED_LATEST_ROWS or len(legacy) != EXPECTED_LEGACY_ROWS:
        raise ValueError(f"Unexpected source row counts: latest={len(latest)}, legacy={len(legacy)}")
    if not latest["uid"].is_unique or not legacy["uid"].is_unique:
        raise ValueError("Both source snapshots must have unique uid values")
    if set(latest.geometry.geom_type) != {"Point"}:
        raise ValueError("The latest source must contain only Point geometries")

    image_table = pd.read_csv(IMAGE_TABLE)
    strategies = resolve_image_paths(latest, legacy, image_table)
    latest["source_uid"] = latest["uid"].astype(str)
    latest["bibliographic_reference"] = latest.apply(
        lambda row: VOLUME_CITATIONS[volume_from_paths(row.get("tif_path_img"), row.get("path_img"))],
        axis=1,
    )
    legacy_index = pd.Series(legacy.index, index=legacy["uid"]).to_dict()

    uuid_manager = UUIDManager(config["UUID_NAMESPACE"])
    slug = config["DATASET_CONFIGURATION"]["slug"]
    dataset_id = uuid_manager._generate_uuid(slug)
    time_range = RDETimeRange(
        datetime_from_int(config["TIMERANGE_MINIMUM"]),
        datetime_from_int(config["TIMERANGE_MAXIMUM"], match_to_end=True),
    )
    metadata_columns = list(config["DATASET_CONFIGURATION"]["labels"])
    records = []
    observations = []
    annotations_by_filename: dict[str, list[Annotation]] = {}
    identity_strategies: Counter = Counter()

    for _, row in latest.iterrows():
        uid = str(row["uid"])
        legacy_uid = uid if uid in legacy_index else IDENTITY_ALIASES.get(uid)
        if legacy_uid is not None:
            old_index = legacy_index[legacy_uid]
            seed_row = pd.Series({"uidx": old_index, "uid": legacy_uid})
            hr_id = uuid_manager._generate_uuid(csv_seed(seed_row, ["uidx"]))
            obs_id = uuid_manager._generate_uuid(csv_seed(seed_row, ["uidx", "uid"]))
            identity_strategies["preserved_legacy_uuid"] += 1
        else:
            hr_id = uuid_manager._generate_uuid(f"historical_record:source_uid:{uid}")
            obs_id = uuid_manager._generate_uuid(f"observation:source_uid:{uid}")
            identity_strategies["new_uid_based_uuid"] += 1

        volume = volume_from_paths(row.get("tif_path_img"), row.get("path_img"))
        derived = {"source_uid": uid, "bibliographic_reference": VOLUME_CITATIONS[volume]}
        metadata = {
            column: normalize_scalar(derived[column] if column in derived else row.get(column))
            for column in metadata_columns
        }
        record = HistoricalRecord(
            id=hr_id,
            dataset=dataset_id,
            time_range=time_range,
            paradata=ParadataValues.MANUAL,
            has_observations=[obs_id],
            metadata=metadata,
        )
        observation = Observation(
            id=obs_id,
            historical_record=hr_id,
            geometry=row.geometry,
            has_geometries=[],
            part_of_point_of_interest=True,
        )
        records.append(record)
        observations.append(observation)
        filename = selected_image_path(row.get("tif_path_img"), row.get("path_img"))
        annotations_by_filename.setdefault(filename, []).append(
            Annotation(
                id=uuid_manager._generate_uuid(f"annotation:{filename}:{hr_id}"),
                lang="it",
                value=annotation_text(metadata),
                hr_id=hr_id,
            )
        )

    pages_df = build_page_table(image_table)
    page_filenames = set(pages_df["filename"])
    missing_pages = sorted(set(annotations_by_filename) - page_filenames)
    if missing_pages:
        raise ValueError(f"Resolved record paths have no IIIF canvas: {missing_pages[:10]}")

    documents = {}
    for (volume, volume_name), group in pages_df.groupby(["volume_number", "volume"], sort=True):
        manifest_id = uuid_manager._generate_uuid(f"manifest_{slug}_{volume}-{volume_name}")
        pages = []
        parish_canvases: OrderedDict[str, list[str]] = OrderedDict()
        for _, page_row in group.iterrows():
            page_id = uuid_manager._generate_uuid(f'{dataset_id}_{manifest_id}_{page_row["index"]}')
            page = Page(
                id=page_id,
                label=MultiLingualValue({"it": [f'{volume_name}: {int(page_row["page_index"])}']}),
                format=str(page_row["media_type"]),
                range_idx=int(page_row["index"]),
                height=int(page_row["height"]),
                width=int(page_row["width"]),
                object_ref="venice/" + ("" if str(page_row["filename"]).endswith("tif") else "catastici_1740/") + str(page_row["filename"]),
                annotations=annotations_by_filename.get(str(page_row["filename"])),
            )
            pages.append(page)
            parish_key = f'{int(page_row["parish_number"]):02d}-{page_row["parish"]}'
            parish_canvases.setdefault(parish_key, []).append(page_id)
        structure = ordered_dict_to_iiif_toc_structure(
            parish_canvases, "it", "Sommario", f"{manifest_id}/range"
        )
        label = MultiLingualValue({language: [VOLUME_CITATIONS[int(volume)]] for language in ("en", "fr", "it")})
        documents[manifest_id] = Document(id=manifest_id, label=label, items=pages, structures=structure)

    collection_id = uuid_manager._generate_uuid(f"collection_{slug}")
    collection_label = MultiLingualValue(
        {language: ["Archivio di Stato di Venezia, Catastici di Venezia"] for language in ("en", "fr", "it")}
    )
    iiif_collection = Collection(id=collection_id, label=collection_label, items=list(documents.values()))

    previous_cwd = Path.cwd()
    try:
        os.chdir(SCRIPT_DIR)
        dataset = Dataset.constructor_from_dataconfiguration_file_and_dataframe(
            str(CONFIG_PATH), latest[metadata_columns], sources=[collection_id], ds_id=dataset_id
        )
    finally:
        os.chdir(previous_cwd)
    dataset.version = "2.0.0"

    rde_collection = RDECollection(records + observations + [dataset])
    rde_collection.validate_data()
    output_dir.mkdir(parents=True, exist_ok=True)
    rde_collection.save_rde_to_files(
        str(output_dir), overwrite=True,
        rde_types=[HistoricalRecord, Observation, Dataset], dataset_slug=slug,
    )
    dataset_path = output_dir / "dataset.json"
    if dataset_path.exists():
        os.replace(dataset_path, output_dir / "datasets.json")

    manifests_dir = output_dir / "iiif" / "manifests"
    collections_dir = output_dir / "iiif" / "collections"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    collections_dir.mkdir(parents=True, exist_ok=True)
    for manifest_id, document in documents.items():
        with (manifests_dir / f"{manifest_id}.json").open("w", encoding="utf-8") as stream:
            json.dump(document.to_iiif(uuid_manager, IIIF_BASE_URL), stream, indent=2, ensure_ascii=False)
    with (collections_dir / f"{collection_id}.json").open("w", encoding="utf-8") as stream:
        json.dump(iiif_collection.to_iiif(IIIF_BASE_URL), stream, indent=2, ensure_ascii=False)

    audit = {
        "source": LATEST_SOURCE.name,
        "source_sha256": EXPECTED_LATEST_SHA256,
        "record_count": len(records),
        "image_path_strategies": dict(sorted(strategies.items())),
        "identity_strategies": dict(sorted(identity_strategies.items())),
        "unmapped_images": 0,
        "unmapped_canvases": 0,
    }
    with (output_dir / "image_path_audit.json").open("w", encoding="utf-8") as stream:
        json.dump(audit, stream, indent=2, ensure_ascii=False)
    print(json.dumps(audit, indent=2))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", type=Path, required=True,
        help="Output directory. Required so the corrected 2025 release is never overwritten accidentally.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_args()
    generate(arguments.output_dir.resolve())
