---
name: timeatlas-post-production-steps
description: 'Pipeline steps to run after generating TimeAtlas dataset output files. Use after datasets.json, historical_records.json, and observations.json have been produced for a dataset. Runs observation-to-POI aggregation (merge_obs.py) and JSON schema validation (validate_data.py). Always run both steps before considering data production complete.'
---

# TimeAtlas Post-Production Pipeline

## When to Use

Run these steps **after** all dataset output JSON files have been generated and saved. They must be executed in order:
1. Aggregate observations into Points of Interest
2. Validate the produced data against JSON schemas

---

## Step 1 — Aggregate Observations into Points of Interest

Run `merge_obs.py` from the `rde/pois/` directory and select the dataset's output folder.

```bash
cd rde/pois
source ../../data-production-venv/bin/activate
python merge_obs.py --dataset-dir ../datasets/<dataset-folder> --output-dir ../datasets/<dataset-folder> --only-boolean-candidates
```

Replace `<dataset-folder>` with the dataset directory name. Current producers mark eligible observations with boolean `true`. This command preserves resolved PoI identities and normalizes spatial-only observations. For historical producers that used null to request aggregation, check the producer's conventions first.

What this does:
- Reads all `observations.json` files from dataset folders matching the filter
- Groups co-located observations (rounded to 5 decimal degrees) into shared Points of Interest
- Writes resolved observation links and the aggregated PoIs to the selected dataset folder

**Important:** The script uses relative paths (`../datasets/`) and **must be run from the `rde/pois/` directory**.

---

## Step 2 — Validate the Produced Data

Run `validate_data.py` from the `validation/` directory, targeting the specific dataset:

```bash
cd validation
source ../data-production-venv/bin/activate
python validate_data.py -d <dataset-slug>
```

Replace `<dataset-slug>` with the dataset slug (substring match is supported).

What this does:
- Validates all `.json` files in the dataset folder against the JSON schemas in `validation/schemas/`
- Checks that every RDE object conforms to its type schema
- Checks UUID uniqueness across all validated files

Optional flags:
- `--error_interrupt` — stop on the first validation error (useful for debugging)

**Important:** The script uses relative paths (`../rde/datasets/`) and **must be run from the `validation/` directory**.

After validation, build the unified RDE JSONL package from the repository root with the project environment active.

```bash
python utils/export_dataset_streams.py rde/datasets/<dataset-folder>
```

The exporter writes `rde/streams/<dataset-slug>.jsonl` and reports shared references whose entities are absent from the local checkout.

---

## Expected Outcome

- Step 1 completes without errors and reports the count of observations processed.
- Step 2 prints `Validating <filepath>` for each file and reports any schema errors.
- If Step 2 reports validation errors, fix them in the production script and regenerate the affected files before considering the dataset production complete.
