---
name: timeatlas-post-production-steps
description: Validate the provider’s generated RDE files and package them as a dataset stream before import.
---

# TimeAtlas post-production

After producing the dataset files, validate them from the repository root with the project environment active.

```bash
source data-production-venv/bin/activate
(cd validation && python validate_data.py -d <dataset-folder> --error_interrupt)
```

Use the dataset directory name for the filter. The validator checks the provider envelopes against the pinned schemas and reports duplicate identifiers. Fix errors in the producer and regenerate the affected files before packaging.

```bash
python utils/export_dataset_streams.py rde/datasets/<dataset-folder>
```

The exporter writes `rde/streams/<dataset-slug>.jsonl` and reports missing shared references. Observation coordinates and `part_of_point_of_interest` pass through to the backend, which derives PoIs during import.
