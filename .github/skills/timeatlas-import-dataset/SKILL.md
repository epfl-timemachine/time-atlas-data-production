---
name: timeatlas-import-dataset
description: Import a produced TimeAtlas dataset into a backend instance with the official time-atlas-python import workflow. Use when asked to upload, validate, queue, publish, or verify a dataset import; when preparing RDECollection data for backend ingestion; or when diagnosing an incomplete TimeAtlas import. Require a user token and team UUID, run the authenticated import workflow, and confirm the published dataset is served by the target backend.
---

# Import a TimeAtlas Dataset

Use the public `TimeAtlasImportClient` exported by `timeatlas`. Its current implementation is in `timeatlas/importing.py`; do not assume a literal `import.py` module exists.

Treat an import as a write to a backend. Confirm the target versioned API URL, dataset directory, visibility, and permission to import before starting. Obtain these required values from the user if they are not already available:

- API root ending in `/v1`
- personal access token
- team UUID

Never print the token, place it in source code, commit it, or include it in the final report. Prefer environment variables or a local ignored credential file containing `TOKEN=...` and `TEAM_ID=...`.

## 1. Prepare the environment and collection

Run every Python command from the repository environment:

```bash
source data-production-venv/bin/activate
```

Load all produced RDE envelopes from the dataset directory. Use the in-memory collection directly when the production script already exposes one.

```python
from timeatlas import Dataset, Geometry, HistoricalRecord, Layer, Map, Observation, RDECollection

dataset_dir = "rde/datasets/<dataset-slug>"
collection = RDECollection.read_rde_from_files(
    dataset_dir, rde_types=[Dataset, HistoricalRecord, Observation, Geometry, Layer, Map]
)
```

Confirm the collection contains exactly the intended `Dataset` and its associated records. Inspect entity counts and UUID references before mutating or uploading anything.

## 2. Validate locally

The backend derives PoIs from the coordinates of participating observations. Preserve boolean flags, nulls, and legacy UUID references when loading the provider files. Allow legacy PoI references to resolve on the backend during import.

```python
collection.validate_data(allow_unresolved_poi=True)
```

Resolve validation errors and review warnings before upload. Save or inspect the final envelopes when useful; `run_collection_workflow` serializes the validated collection again before upload.

## 3. Run the authenticated workflow

Instantiate the client from environment-provided secrets:

```python
import os
from timeatlas import TimeAtlasImportClient

client = TimeAtlasImportClient(
    "https://<backend>/v1",
    token=os.environ["TIMEATLAS_TOKEN"],
    team_id=os.environ["TIMEATLAS_TEAM_ID"],
)

result = client.run_collection_workflow(
    collection,
    "<temporary-or-dedicated-import-output-dir>",
    visibility="public",
    on_event=lambda event: print(event.get("message", event.get("type", "event"))),
)
```

Alternatively use `TimeAtlasImportClient.from_credentials_file(api_url, path)` for an ignored local credential file.

The workflow performs the required sequence: serialize, upload and checksum files, create the import, wait for packaging, request server validation, require a passed validation report, queue the import, wait for completion, then publish Datasets and Maps present in the collection. Do not manually skip or reorder these stages.

Treat `ImportWorkflowError`, timeout, server validation failures, and failure/cancellation statuses as unsuccessful imports. If the final status is `completed_with_indexing_errors`, inspect events and backend errors and do not claim full success until serving checks pass.

## 4. Verify that the backend serves the data

Do not finish at a successful upload or queue status. Verify all of the following:

1. `result.validation_report["status"] == "passed"` and `failures` is empty.
2. `result.import_data["status"]` is `completed`; investigate `completed_with_indexing_errors`.
3. Publication results show the intended visibility for the Dataset and any Maps.
4. A fresh unauthenticated public client can retrieve the published Dataset by UUID and slug when visibility is `public`:

```python
from timeatlas import TimeAtlas

served = TimeAtlas("https://<backend>/v1")
assert served.get_dataset(dataset.id).id == dataset.id
assert served.get_dataset_by_slug(dataset.slug).id == dataset.id
```

5. Sample an imported HistoricalRecord and Observation when available. For a participating observation, follow its returned PoI link and verify the linked PoI references the observation. For a private import, perform equivalent authenticated reads instead of expecting public access.
6. Confirm the returned Dataset is discoverable through the normal dataset listing/search surface. Retry briefly only for documented asynchronous indexing; record any persistent indexing or retrieval failure.

Report the backend URL, team UUID, dataset slug and UUID, import UUID, terminal status, validation outcome, publication visibility, sampled entity checks, and any warnings. Redact the token and other secrets.
