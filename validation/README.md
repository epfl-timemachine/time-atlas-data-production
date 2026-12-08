# Data validation

Run commands from the repository root using the existing environment:

```sh
source data-production-venv/bin/activate
python -m pip install -r validation/requirements.txt
```

## RDE schema releases

The shared source is
[time-atlas-json-schema](https://github.com/epfl-timemachine/time-atlas-json-schema).
Data production pins the complete [v2.0.1 release](https://github.com/epfl-timemachine/time-atlas-json-schema/releases/tag/v2.0.1).
`validation/rde-schemas.lock.json` is the published consumer manifest. It pins the source
commit, the archive checksum, and the ID and checksum of each schema. The validator
resolves schema references locally from this bundle.

A PoI may omit either or both height fields. Observations must include
`part_of_point_of_interest`. Set it to `true` to request a backend PoI or to
`false` or `null` to opt out. Legacy string references also validate.

To reproduce the committed bundle, run the sync script from the release tag:

```sh
python scripts/sync_schemas.py \
  --manifest validation/rde-schemas.lock.json \
  --destination validation/schemas
```

For an offline installation, add `--archive /path/to/time-atlas-rde-schemas-2.0.1.tar.gz`.
For future upgrades, download the selected release manifest, archive, and
`SHA256SUMS`. Verify both downloads against the checksums and the manifest source
commit against the tag. Copy the tag's `scripts/sync_schemas.py`, replace the lock
with the published manifest, run sync, and test representative provider files.
Review the lock, tool, and generated schemas together. See the
[upstream consumer deployment instructions](https://github.com/epfl-timemachine/time-atlas-json-schema/blob/v2.0.1/Deployment.md#integrating-a-consumer).

The validator checks the lock automatically before loading the default schemas.
To check integrity without validating a dataset:

```sh
python scripts/sync_schemas.py \
  --manifest validation/rde-schemas.lock.json \
  --destination validation/schemas \
  --check
```

## Running RDE validation

For exactly the current Sommarioni output files, without archived `data_v1`
copies or IIIF validation:

```sh
python validation/validate_data.py \
  --file rde/datasets/venice-1808-sommarioni/dataset.json \
  --file rde/datasets/venice-1808-sommarioni/historical_records.json \
  --file rde/datasets/venice-1808-sommarioni/observations.json \
  --error_interrupt
```

To try a candidate bundle without replacing the default schemas, add:

```sh
  --schema-directory /absolute/path/to/candidate/schemas \
  --schema-manifest /absolute/path/to/candidate/release.manifest.json
```

Both paths must refer to the same bundle. An explicit missing manifest or any
schema drift fails validation setup. A custom schema directory without an
adjacent lock is supported for inspecting legacy schemas or downloaded Pages
files, but it is not a release pin.

The existing dataset traversal remains available:

```sh
python validation/validate_data.py --dataset venice-1808-sommarioni --error_interrupt
```

Dataset mode recursively includes archived RDE files and checks any associated
IIIF files. `--file` selects only the named RDE files. Schema/data paths are
resolved consistently when running from the repository root or `validation/`;
explicit file paths are relative to the current working directory. `--file`
validates complete envelopes, including missing required fields and invalid
`type_in_file` lists. Dataset discovery recognizes only JSON files containing both
`type_in_file` and `rde_objects`; use `--file` when checking malformed envelopes
that may be missing either field.

## Regression checks

```sh
python -m unittest discover -s validation/tests -v
```

These tests cover the actual pinned bundle, offline reference resolution, archive
and manifest integrity, schema replacement and drift detection, explicit file
selection and file-level validation errors. They do not require data submodules,
IIIF dependencies or network access.

[The validation workflow](../.github/workflows/validation.yml) runs the integrity
check and regression suite on Python 3.12 and 3.13 for relevant pull requests and
pushes to `main`. The Docker build also loads and verifies the pinned bundle in its
smoke test. Neither check downloads schemas or advances the pinned release.

## IIIF

IIIF uses the repository's adapted
[IIIF presentation validator](https://github.com/IIIF/presentation-validator).
Run it separately with:

```sh
python validation/validate_data.py --only_iiif
```

The IIIF validator is loaded only when IIIF validation is requested, so checking
RDE schemas does not require importing it.
