"""
produce_sommarioni_data_v2.py

Rewrite of produce_sommarioni_data.py using the timeatlas library classes
directly, without procedural wrappers from utils/data_modeling or utils/iiif.

UUID seeds for Geometry / HR / Observation replicate the CSV-serialisation
strategy of the legacy script so all RDE object UUIDs are byte-for-byte
identical between the two versions. Both producers use the same IIIF manifests.
"""

import io, json, os, sys
import argparse
import numpy as np
import pandas as pd
import geopandas as gpd
from pathlib import Path

# ── Library path bootstrap ─────────────────────────────────────────────────────
parent_dir = os.path.abspath('../../../')
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)
timeatlas_dir = os.path.join(parent_dir, 'time-atlas-python')
if timeatlas_dir not in sys.path:
    sys.path.insert(0, timeatlas_dir)

from timeatlas.RDEModel import (
    UUIDManager, RDETimeRange,
    HistoricalRecord, Observation, Geometry, Dataset,
)
from timeatlas.production import datetime_from_int, find_layer_uuid, find_latest_file, csv_seed
from timeatlas.TimeAtlas import RDECollection
from src.sommarioni_manifests import write_manifests

# ── Configuration ──────────────────────────────────────────────────────────────
with open('dataproduction_config.json') as f:
    DATA_CONFIG = json.load(f)

uuid_mgr = UUIDManager(DATA_CONFIG['UUID_NAMESPACE'])
DS_SLUG  = DATA_CONFIG['DATASET_CONFIGURATION']['slug']
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--iiif-only', action='store_true',
                    help='Rebuild the book images and manifests using the existing historical records.')
if parser.parse_args().iiif_only:
    records = json.loads(Path('historical_records.json').read_bytes())['rde_objects']
    collection, _ = write_manifests(Path.cwd(), uuid_mgr, DS_SLUG,
                                    ((row['id'], row['metadata']) for row in records))
    print(f'Wrote IIIF collection {collection}.')
    sys.exit(0)
DS_UUID  = uuid_mgr._generate_uuid(DS_SLUG)
TR       = RDETimeRange(
    datetime_from_int(DATA_CONFIG['TIMERANGE_MINIMUM']),
    datetime_from_int(DATA_CONFIG['TIMERANGE_MAXIMUM'], match_to_end=True),
)

DATA_SRC_PATH = Path(os.path.join(parent_dir, 'data-venice/1808_Sommarioni/'))
MAP_FOLDER    = '../../maps/venice-1808-sommarioni/'
cadaster_layer_uuid = find_layer_uuid(
    find_latest_file(MAP_FOLDER + 'layers', 'json'), 'cadaster'
)

# ── 2. Geometries ──────────────────────────────────────────────────────────────
geom_fp = find_latest_file(
    str(DATA_SRC_PATH / 'venice_1808_landregister_geometries_internal_version'), 'geojson'
)
gdf = gpd.read_file(geom_fp)
gdf['geometry_id'] = gdf['geometry_id'].fillna(0).astype(int)

txt_fp = find_latest_file(
    str(DATA_SRC_PATH / 'venice_1808_landregister_textual_entries_internal_version'), 'json'
)
dfs = pd.read_json(txt_fp)

gdf_star = gdf[gdf.geometry_id.isin(dfs['geometry_id'])].copy()
centre   = (
    gdf_star.dissolve(by='geometry_id')
            .reset_index()[['geometry_id', 'geometry', 'parish_standardised']]
)
centre['coordinate'] = centre['geometry'].apply(Geometry.representative_point_inside)
centre = centre.set_index('geometry_id')

gdf.rename(columns={'id': 'geom_id'}, inplace=True)

geometries = Geometry.geometries_from_gdf(
    gdf,
    ['geom_id'],
    cadaster_layer_uuid,
    uuid_manager=uuid_mgr,
    force_valid=True,
)

geom_uuids_by_geom_id = (
    gdf.assign(uuid=[g.id for g in geometries])
       .groupby('geometry_id')['uuid'].apply(list)
)

# ── 3. Historical Records and Observations ─────────────────────────────────────
EXCLUDE = {
    # structural / derived columns
    'id', 'has_geometries', 'geometry_id', 'has_geometry', 'coordinate',
    'obs_uuid', 'hr_uuid', 'parcel_id',
    # dropped columns
    'llm_guess', 'is_people', 'new_transcription', 'area',
    # bilingual / redundant columns
    'old_religious_entity_type', 'qualities',
    'old_owner_right_of_use_owner_right_of_use',  # note: Python string-literal concat in legacy
    'ownership_types',
}

dfs['parcel_id'] = dfs[['parcel_number', 'sub_parcel_number']].apply(
    lambda v: ', '.join(e for e in v if e and not pd.isna(e)), axis=1
)
dfs = dfs.join(geom_uuids_by_geom_id.rename('has_geometries'), on='geometry_id')
dfs = dfs.join(centre[['coordinate', 'parish_standardised']], on='geometry_id')
dfs['owner_transcription'] = dfs['owner_transcription'].fillna('Unknown owner')
dfs = dfs.replace({np.nan: None})
dfs.at[dfs[dfs.unique_id == 23647].index[0], 'parish_standardised'] = None

hr_metadata_cols = [c for c in dfs.columns if c not in EXCLUDE]

dfs['hr_uuid'] = [uuid_mgr._generate_uuid(csv_seed(row, ['unique_id'])) for _, row in dfs.iterrows()]


def _observation_uuid_from_row(row: pd.Series) -> str:
    _buf = io.StringIO()
    pd.Series([row['parcel_id'], row['place'], row['hr_uuid']]).to_csv(_buf, index=False, header=False)
    return uuid_mgr._generate_uuid(_buf.getvalue())


dfs['obs_uuid'] = dfs.apply(_observation_uuid_from_row, axis=1)

hrs = HistoricalRecord.historical_records_from_df(
    dfs,
    id_col='hr_uuid',
    obs_col='obs_uuid',
    dataset_id=DS_UUID,
    time_range=TR,
    metadata_cols=hr_metadata_cols,
)
obs_list = Observation.observations_from_df(
    dfs,
    id_col='obs_uuid',
    hr_col='hr_uuid',
    geometry_col='coordinate',
    has_geometries_col='has_geometries',
)

# ── 4. Register and map IIIF annotations in manuscript order ───────────────────
collection_uid, _ = write_manifests(
    Path.cwd(), uuid_mgr, DS_SLUG, ((hr.id, hr.metadata) for hr in hrs)
)

# ── 6. Dataset ─────────────────────────────────────────────────────────────────
dataset = Dataset.constructor_from_dataconfiguration_file_and_dataframe(
    'dataproduction_config.json',
    dfs[hr_metadata_cols],
    sources=[collection_uid],
    ds_id=DS_UUID,
)
dataset.version = '1.1'

# ── 7. Validate and save ───────────────────────────────────────────────────────
full_collection = RDECollection(hrs + obs_list + [dataset] + geometries)
full_collection.validate_data()
print('Validation passed.')

full_collection.save_rde_to_files(MAP_FOLDER, overwrite=False, rde_types=[Geometry])
print(f'Saved {len(geometries)} geometries → {MAP_FOLDER}')

full_collection.save_rde_to_files('.', overwrite=False, rde_types=[HistoricalRecord, Observation, Dataset])
print(f'Saved {len(hrs)} HRs, {len(obs_list)} observations, 1 dataset → current dir')
