"""Import and verify the produced Venice 1947 commercial-guide dataset.

This script expects a versioned TimeAtlas API URL and a credential file with
``TOKEN=`` and ``TEAM_ID=`` lines. It deliberately defaults to team-only
visibility and never prints the token.
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path

from timeatlas import (
    Dataset,
    HistoricalRecord,
    Observation,
    PointOfInterest,
    RDECollection,
    TimeAtlasImportClient,
)


SCRIPT_DIR = Path(__file__).resolve().parent
DATASET_SLUG = "venice-1947-commercial-guide"
EXPECTED_COUNTS = {
    Dataset: 1,
    HistoricalRecord: 16_391,
    Observation: 16_391,
    PointOfInterest: 6_457,
}


def ref_id(value) -> str:
    if hasattr(value, "get_ref"):
        return str(value.get_ref())
    return str(value)


def unwrap(payload: dict) -> dict:
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        raise AssertionError("Expected a single-resource response")
    return data


def response_uuid(payload: dict) -> str | None:
    data = unwrap(payload)
    if data.get("type") == "Feature":
        data = data.get("properties", {})
    return data.get("uuid")


def contains_reference(values, expected_uuid: str) -> bool:
    return any(str(value).rstrip("/").endswith(expected_uuid) for value in values or [])


def authenticated_global_get(client: TimeAtlasImportClient, path: str) -> dict:
    return client._request_url(
        "get",
        f"{client.api_url}/{path.lstrip('/')}",
        {200},
        request_label=path,
    )


def load_and_audit_collection(dataset_dir: Path):
    collection = RDECollection.read_rde_from_files(str(dataset_dir))
    counts = Counter(type(item) for item in collection.rdes)
    for rde_class, expected_count in EXPECTED_COUNTS.items():
        actual_count = counts[rde_class]
        if actual_count != expected_count:
            raise AssertionError(
                f"Expected {expected_count:,} {rde_class.__name__} objects, "
                f"found {actual_count:,}"
            )

    dataset = next(item for item in collection.rdes if isinstance(item, Dataset))
    if dataset.slug != DATASET_SLUG:
        raise AssertionError(f"Unexpected dataset slug: {dataset.slug}")

    records = {item.id: item for item in collection.rdes if isinstance(item, HistoricalRecord)}
    observations = {item.id: item for item in collection.rdes if isinstance(item, Observation)}
    points = {item.id: item for item in collection.rdes if isinstance(item, PointOfInterest)}

    sample_record = records[sorted(records)[0]]
    sample_observation_id = ref_id(sample_record.has_observations[0])
    sample_observation = observations[sample_observation_id]
    sample_point_id = ref_id(sample_observation.part_of_point_of_interest)
    if sample_point_id not in points:
        raise AssertionError("Sample Observation does not resolve to a serialized PoI")

    collection.validate_data()
    return collection, dataset, sample_record, sample_observation, points[sample_point_id]


def iiif_companions(dataset_dir: Path) -> tuple[list[tuple[Path, str]], str, str]:
    manifests = sorted((dataset_dir / "iiif" / "manifests").glob("*.json"))
    collections = sorted((dataset_dir / "iiif" / "collections").glob("*.json"))
    if len(manifests) != 1 or len(collections) != 1:
        raise AssertionError("Expected exactly one IIIF manifest and one IIIF collection")

    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    first_service_id = manifest["items"][0]["items"][0]["items"][0]["body"]["service"][0]["id"]
    expected_identifier = "venice%2Fcommercial_guides%2F1947%2F001.jpg"
    if expected_identifier not in first_service_id:
        raise AssertionError(f"Unexpected first IIIF image service: {first_service_id}")

    companions = [
        (manifests[0], f"datasets/{DATASET_SLUG}/iiif/manifests"),
        (collections[0], f"datasets/{DATASET_SLUG}/iiif/collections"),
    ]
    return companions, manifests[0].stem, collections[0].stem


def verify_served_resources(
    client: TimeAtlasImportClient,
    dataset: Dataset,
    sample_record: HistoricalRecord,
    sample_observation: Observation,
    sample_point: PointOfInterest,
    manifest_id: str,
    collection_id: str,
    visibility: str,
) -> dict:
    team_dataset = client._request("get", f"datasets/{dataset.id}", {200})
    team_dataset_data = unwrap(team_dataset)
    if team_dataset_data.get("uuid") != dataset.id:
        raise AssertionError("Authenticated Dataset read-back returned the wrong UUID")
    if team_dataset_data.get("slug") != dataset.slug:
        raise AssertionError("Authenticated Dataset read-back returned the wrong slug")
    if team_dataset_data.get("visibility") != visibility:
        raise AssertionError(
            f"Dataset visibility is {team_dataset_data.get('visibility')!r}, "
            f"expected {visibility!r}"
        )

    listing = client._request(
        "get",
        "datasets",
        {200},
        params={"query": dataset.slug, "per_page": 100},
    )
    if not any(item.get("uuid") == dataset.id for item in listing.get("data", [])):
        raise AssertionError("Dataset is absent from the authenticated team listing/search")

    served_record = authenticated_global_get(
        client, f"historical-records/{sample_record.id}"
    )
    served_observation = authenticated_global_get(
        client, f"observations/{sample_observation.id}"
    )
    served_point = client._request(
        "get", f"points-of-interest/{sample_point.id}", {200}
    )

    if response_uuid(served_record) != sample_record.id:
        raise AssertionError("HistoricalRecord read-back returned the wrong UUID")
    if response_uuid(served_observation) != sample_observation.id:
        raise AssertionError("Observation read-back returned the wrong UUID")
    if response_uuid(served_point) != sample_point.id:
        raise AssertionError("PoI read-back returned the wrong UUID")

    record_data = unwrap(served_record)
    observation_data = unwrap(served_observation)["properties"]
    point_data = unwrap(served_point)["properties"]
    if not contains_reference(record_data.get("has_observations"), sample_observation.id):
        raise AssertionError("HistoricalRecord read-back lost its Observation reference")
    if not str(observation_data.get("historical_record", "")).endswith(sample_record.id):
        raise AssertionError("Observation read-back lost its HistoricalRecord reference")
    if not str(observation_data.get("part_of_point_of_interest", "")).endswith(
        sample_point.id
    ):
        raise AssertionError("Observation read-back lost its PoI reference")
    if not contains_reference(point_data.get("observations"), sample_observation.id):
        raise AssertionError("PoI read-back lost its Observation reference")

    area_ids = [ref_id(reference) for reference in dataset.has_areas or []]
    if not area_ids or not all(client.area_exists_online(area_id) for area_id in area_ids):
        raise AssertionError("One or more Dataset Area references do not resolve")

    served_manifest = authenticated_global_get(client, f"iiif/3/manifest/{manifest_id}")
    served_collection = authenticated_global_get(client, f"iiif/3/collection/{collection_id}")
    if served_manifest.get("type") != "Manifest":
        raise AssertionError("Imported IIIF manifest is not served as a Manifest")
    if served_collection.get("type") != "Collection":
        raise AssertionError("Imported IIIF collection is not served as a Collection")

    return {
        "dataset": dataset.id,
        "historical_record": sample_record.id,
        "observation": sample_observation.id,
        "point_of_interest": sample_point.id,
        "areas": area_ids,
        "iiif_manifest": manifest_id,
        "iiif_collection": collection_id,
        "dataset_listing": True,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--api-url",
        default=os.environ.get("TIMEATLAS_API_URL"),
        help="Versioned TimeAtlas API root ending in /v1 (or TIMEATLAS_API_URL).",
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=Path("/run/secrets/timeatlas_credentials"),
        help="Ignored file containing TOKEN= and TEAM_ID= lines.",
    )
    parser.add_argument("--dataset-dir", type=Path, default=SCRIPT_DIR)
    parser.add_argument("--output-dir", type=Path, default=Path("/tmp/timeatlas-import"))
    parser.add_argument(
        "--visibility",
        choices=("team", "authenticated", "public"),
        default="team",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if not args.api_url:
        raise ValueError("--api-url or TIMEATLAS_API_URL is required")

    collection, dataset, record, observation, point = load_and_audit_collection(
        args.dataset_dir.resolve()
    )
    companions, manifest_id, collection_id = iiif_companions(args.dataset_dir.resolve())
    client = TimeAtlasImportClient.from_credentials_file(
        args.api_url,
        args.credentials,
        timeout=600,
    )

    def report_event(event: dict) -> None:
        event_type = event.get("type") or event.get("event_type") or "event"
        status = event.get("status")
        print(f"IMPORT_EVENT type={event_type}" + (f" status={status}" if status else ""), flush=True)

    result = client.run_collection_workflow(
        collection,
        args.output_dir,
        upload_folder=f"datasets/{DATASET_SLUG}",
        additional_files=companions,
        visibility=args.visibility,
        workflow_timeout=3_600,
        poll_interval=2,
        publication_workers=8,
        on_event=report_event,
    )
    if result.validation_report.get("status") != "passed":
        raise AssertionError("Backend validation did not pass")
    if result.validation_report.get("failures"):
        raise AssertionError("Backend validation reported failures")
    if result.import_data.get("status") != "completed":
        raise AssertionError(f"Unexpected terminal import status: {result.import_data.get('status')}")

    checks = verify_served_resources(
        client,
        dataset,
        record,
        observation,
        point,
        manifest_id,
        collection_id,
        args.visibility,
    )
    summary = {
        "backend": args.api_url,
        "team_id": client.team_id,
        "dataset_slug": dataset.slug,
        "dataset_uuid": dataset.id,
        "import_uuid": result.import_data.get("uuid"),
        "status": result.import_data.get("status"),
        "validation": result.validation_report.get("status"),
        "validation_failures": len(result.validation_report.get("failures", [])),
        "visibility": args.visibility,
        "uploaded_files": len(result.uploaded_files),
        "served_checks": checks,
    }
    print("IMPORT_RESULT=" + json.dumps(summary, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
