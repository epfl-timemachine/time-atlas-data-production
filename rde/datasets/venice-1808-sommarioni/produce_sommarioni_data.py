import uuid
import pandas as pd
import geopandas as gpd
import os
from os.path import join
import sys
from pathlib import Path
from tqdm import tqdm
import json

# to have progress bar in the notebook
tqdm.pandas()
with open('dataproduction_config.json') as f:
    DATA_CONFIG = json.load(f)

# to retrieve the utils function used by all notebooks
parent_dir = os.path.abspath('../../../')
if parent_dir not in sys.path: sys.path.insert(0, parent_dir)
from utils.data_modeling import *
from timeatlas.RDEModel import RDEType, UUIDManager
from src.sommarioni_manifests import write_manifests

DATA_SRC_PATH = Path(join(parent_dir, 'data-venice/1808_Sommarioni/'))

# aribtrary namespace, just to generate reproducible UUIDv5 from the entries of the dataset.
VTM_UUID5_NS = uuid.uuid5(uuid.NAMESPACE_URL, DATA_CONFIG['UUID_NAMESPACE'])
DS_SLUG = DATA_CONFIG['DATASET_CONFIGURATION']['slug']
# MAP_SLUG = f"{DS_SLUG}-map" # used for the map manifest, different from the map slug of the map itself.
DS_UUID = str(uuid.uuid5(VTM_UUID5_NS, DS_SLUG))

MAP_FOLDER = '../../maps/venice-1808-sommarioni/'
cadaster_layer_uuid = get_layer_uuid(get_filepath_like(MAP_FOLDER+'layers', 'json'), 'cadaster')
venice_area_uuids = [get_single_object_uuid(p) for p in DATA_CONFIG['AREA_LOCS']]

DS_OBJ = (DS_UUID, DS_SLUG)
TR_OBJ = (datetime_obj_from_int_time(DATA_CONFIG['TIMERANGE_MINIMUM']), datetime_obj_from_int_time(DATA_CONFIG['TIMERANGE_MAXIMUM'], match_to_end=True))
DATA_FOLDER = ''

# Geometry RDE production
geometries_fp = get_filepath_like(os.path.join(DATA_SRC_PATH, "venice_1808_landregister_geometries_internal_version"), 'geojson')#sorted(list(DATA_SRC_PATH.rglob('sommarioni_geometries_*.geojson')))[-1]
# sample for testing uuid_gen
gdf = gpd.read_file(geometries_fp)
gdf['geometry_id'] = gdf['geometry_id'].fillna(0).astype(int)


txt_data_w_pages_file = get_filepath_like(os.path.join(DATA_SRC_PATH, "venice_1808_landregister_textual_entries_internal_version"), 'json') #sorted(list(DATA_SRC_PATH.rglob('sommarioni_text_data_with_pages_*.json')))[-1]
dfs = pd.read_json(txt_data_w_pages_file)

gdf_star = gdf[gdf.geometry_id.isin(dfs['geometry_id'])].copy()

centre_gdf = gdf_star.dissolve(by='geometry_id').reset_index()[['geometry_id', 'geometry', 'parish_standardised']]
centre_gdf['centroid'] = centre_gdf['geometry'].apply(lambda v: v.centroid)
centre_gdf['coordinate'] = centre_gdf.apply(lambda x: constraint_point_to_center_of_one_polygon(x['centroid'], x['geometry']), axis=1)
centre_gdf.drop(columns=['centroid'], inplace=True)
gdf['start_time'] = pd.Series(data = [TR_OBJ[0]] * len(gdf), name='start_time')
gdf['end_time'] = pd.Series(data = [TR_OBJ[1]] * len(gdf), name='end_time')

tqdm.pandas(desc="Generating uuid from geometry")
gdf.rename(columns={'id': 'geom_id'}, inplace=True)
gdf['uuid'] = gdf.apply(lambda r: make_uuid_from_row_selection(VTM_UUID5_NS, r, ['geom_id']), axis=1)
gdf['layer_uuid'] = cadaster_layer_uuid
gdf['rde_type'] = "geometry"
QA_check_uuid_are_unique(gdf)

if not QA_check_all_geometries_are_valid(gdf, raise_exception=False):
    from shapely.validation import make_valid
    gdf['geometry'] = gdf['geometry'].apply(lambda g: g if g.is_valid else make_valid(g))
    QA_check_all_geometries_are_valid(gdf)

geom_shorthand = 'sommarioni_geometries'
# "parcel_type" was removed for consistency with the other datasets. 
save_data_file_if_different(MAP_FOLDER, 'geometries', gdf[['uuid', 'geometry', 'start_time', 'end_time', 'layer_uuid', 'rde_type']], geom_shorthand, RDEType.GEOM.value)

# storing in a single dataframe all the data that will be needed to add to the Obs objects. 
geomid_uuid_list = gdf.groupby(by="geometry_id")['uuid'].apply(list).reset_index(name='has_geometries').set_index('geometry_id')
centre_gdf = centre_gdf.set_index('geometry_id')
geomid_uuid_list['coordinate'] = centre_gdf['coordinate']
geomid_uuid_list['parish_standardised'] = centre_gdf['parish_standardised']

# so we have obs. of specific subparcels.
dfs['parcel_id'] = dfs[["parcel_number", "sub_parcel_number"]].apply(lambda v:  ", ".join(e for e in v if e and not pd.isna(e)), axis=1) # merci arnaud
df = dfs.join(geomid_uuid_list, on='geometry_id')

df['owner_transcription'] = df['owner_transcription'].fillna('Unknown owner')
# the sorted is important to ensure reproducibility of the UUIDs.
cols_for_hr_uuid_prod = sorted(set(df.columns).difference({'geometry_id', 'has_geometry', 'coordinate', 'parcel_id'}))

tqdm.pandas(desc="Generating uuid for hr")
df['hr_uuid'] = df.apply(lambda v: make_uuid_from_row_selection(VTM_UUID5_NS, v, ['unique_id']), axis=1)

tqdm.pandas(desc="Generating uuid for obs")
df['obs_uuid'] = df.apply(lambda v: make_uuid_from_row_selection(VTM_UUID5_NS, v, ['parcel_id', 'place', 'hr_uuid']), axis=1)

# Obs RDE Procution
obs_df = df[['obs_uuid','hr_uuid', 'coordinate']].groupby(by=['obs_uuid','coordinate']).agg(list).reset_index().set_index('obs_uuid')
tpe = 'parcel ownership'
obs_df['has_geometry'] = df[~df.duplicated('obs_uuid',keep='first')].set_index('obs_uuid')['has_geometries']
obs_from_row = lambda v: produce_obs_obj(v.obs_uuid, TR_OBJ, DS_UUID, v.hr_uuid[0], tpe, v.coordinate, [r for r in v.has_geometry])
obs = [obs_from_row(v) for _, v in obs_df.reset_index().iterrows()]
obs_rows = pd.DataFrame(obs)
QA_check_uuid_are_unique(obs_rows)
obs_shorthand = 'sommarioni_obs'
save_data_file_if_different(DATA_FOLDER, 'observations', obs, obs_shorthand, RDEType.OBS.value)
QA_check_unique_uuid_in_uuid_array(obs_rows, 'has_geometries')

#HR RDE Production
exclude_hr_labels = {
    'id',
    'has_geometries',
    'geometry_id', 
    'has_geometry', 
    'coordinate',
    'obs_uuid',
    'hr_uuid',
    'parcel_id'
}

drop_cols = {
    "llm_guess",
    "is_people",
    "new_transcription",
    "area"
}

bilingual_cols = {
   "old_religious_entity_type",
    "qualities",
    "old_owner_right_of_use_"
    "owner_right_of_use",
    "ownership_types"
}
exlude_cols = exclude_hr_labels.union(drop_cols.union(bilingual_cols))

# for display purposes in the intreface only, we will use the "owner" column, if it's empty, we will use "Unknown owner"
df['owner_transcription'] = df['owner_transcription'].fillna('Unknown owner')
df = df.replace({np.nan:None})
# for some reasone, a NaN cannot be replaced there.
df.at[df[df.unique_id == 23647].index[0], 'parish_standardised'] = None 
hr_metadata_cols = list(set(df.columns).difference(exlude_cols))
tpe = 'cadaster registry'
recs = [produce_hr_obj(r.hr_uuid,\
                       DS_UUID,\
                       [[r['obs_uuid'], 'parcel_number']],\
                       TR_OBJ,\
                       tpe,\
                       r[hr_metadata_cols].to_dict()).to_dict(flatten_metadata=False) \
            for _, r in df.iterrows()
        ]

hr_shorthand = 'sommarioni_historical_records'
save_data_file_if_different(DATA_FOLDER, 'historical_records',recs, hr_shorthand, RDEType.HR.value)

df_of_hr = pd.DataFrame(data = recs)
QA_check_uuid_are_unique(df_of_hr)
QA_check_unique_uuid_in_uuid_array(df_of_hr, 'has_observations')

# Source regions are keyed by the unique_id of the transcription.
collection_manifest_uid, annotated_page_count = write_manifests(
    Path.cwd(), UUIDManager(VTM_UUID5_NS), DS_SLUG,
    ((record['id'], record['metadata']) for record in recs),
)

# Dataset RDE Production
CONF = DATA_CONFIG['DATASET_CONFIGURATION']

filtered_df = df[hr_metadata_cols].copy()
remaining_vals = list(filtered_df.columns)
remaining_vals.remove('unique_id')
order = CONF['labels'].keys()

ds_conf, md = produce_configuration_file_from_metadata_df(
    VTM_UUID5_NS, 
    filtered_df[order], 
    CONF
)

ds = produce_dataset_obj(
    DS_UUID,
    DS_SLUG,
    '1.1',
    CONF['name'],
    [collection_manifest_uid],
    TR_OBJ,
    annotated_page_count,
    ds_conf,
    md,
    venice_area_uuids
)

save_data_file_if_different(DATA_FOLDER,'datasets', [ds], 'sommarioni_dataset', RDEType.DATASET.value, is_dataset_obj=True)
