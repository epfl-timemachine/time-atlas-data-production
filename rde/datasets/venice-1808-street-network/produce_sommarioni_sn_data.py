import uuid
import pandas as pd
import geopandas as gpd
from datetime import datetime as dt
import os
import sys
import json
import numpy as np 
from tqdm import tqdm
# to have progress bar in the notebook
tqdm.pandas()
# to retrieve the utils function used by all notebooks
parent_dir = os.path.abspath('../../../')
if parent_dir not in sys.path: sys.path.insert(0, parent_dir)
from utils.data_modeling import *
from timeatlas.RDEModel import RDEType
from pathlib import Path
from timeatlas.RDEModel import UUIDManager
from timeatlas.production import get_area_uuids
from src.board_annotations import MANIFEST_ID, write_annotations

gpd.options.io_engine = "pyogrio"

with open('dataproduction_config.json') as f:
    DATA_CONFIG = json.load(f)

# aribtrary namespace, just to generate reproducible UUIDv5 from the data of this dataset.
VTM_SN_UUID5_NS = uuid.uuid5(uuid.NAMESPACE_URL, DATA_CONFIG['UUID_NAMESPACE'] )

DS_SLUG = DATA_CONFIG['DATASET_CONFIGURATION']['slug']
DS_UUID = str(uuid.uuid5(VTM_SN_UUID5_NS, DS_SLUG))

DS_OBJ = (DS_UUID, DS_SLUG)
DATA_FOLDER = ''
TR_OBJ = (datetime_obj_from_int_time(DATA_CONFIG['TIMERANGE_MINIMUM']), datetime_obj_from_int_time(DATA_CONFIG['TIMERANGE_MAXIMUM'], match_to_end=True))

venice_area_uuids = get_area_uuids(DATA_CONFIG['AREA_LOCS'])
MAP_FOLDER = '../../maps/venice-1808-sommarioni/'
sn_layer_uuid = get_layer_uuid(get_filepath_like(MAP_FOLDER+'layers', 'json'), 'street')

# Geometry RDE Production
gdf = gpd.read_file('src/1808_TOPONOMASTICA.shp')
gdf = gdf[~gdf.geometry.isna()] # for now.
gdf['NAME'] = gdf['NAME'].str.replace('_', ' ') 
# fixing the typo in the column
gdf['length'] = gdf['lenght']
gdf['length'] = gdf['length'].apply(lambda s: str(s) + 'm' if not pd.isna(s) else s)

# I have no idea what the id column is for, so dropping it for the moment.
gdf = gdf.drop(columns=['lenght', 'id']).reset_index()
gdf['start_time'] = pd.Series(data = [TR_OBJ[0]] * len(gdf), name='start_time')
gdf['end_time'] = pd.Series(data = [TR_OBJ[1]] * len(gdf), name='end_time')

tqdm.pandas(desc="Generating uuid from geometry")
gdf['uuid'] = gdf.apply(lambda r: make_uuid_from_row_selection(VTM_SN_UUID5_NS, r, ['geometry']), axis=1)
gdf['rde_type'] = "geometry"
gdf['layer_uuid'] = sn_layer_uuid
board_lines = gdf.to_crs(3004).geometry.tolist()
gdf = gdf.set_geometry('geometry').to_crs('EPSG:4326')
QA_check_uuid_are_unique(gdf)
# "NAME" was removed for consistency with the other datasets.
save_data_file_if_different(MAP_FOLDER, 'geometry_street_network', gdf[['uuid', 'geometry', 'start_time', 'end_time', 'layer_uuid', 'rde_type']], '1808_street_network_geometries', RDEType.GEOM.value)
gdf['coordinate'] = gdf['geometry'].apply(lambda v: v.centroid)
tqdm.pandas(desc="Generating obs uuid")
gdf['obs_uuid'] = gdf.apply(lambda r: make_uuid_from_row_selection(VTM_SN_UUID5_NS, r, ['coordinate']), axis=1)
tqdm.pandas(desc="Generating hr uuid")
gdf['hr_uuid'] = gdf.apply(lambda r: make_uuid_from_row_selection(VTM_SN_UUID5_NS, r, ['index']), axis = 1)

# HR RDE Production
tpe = "street toponym"
recs = [produce_hr_obj(r.hr_uuid,\
                       DS_UUID,\
                   [[r.obs_uuid, 'NAME']],\
                   TR_OBJ,\
                   tpe,\
                   r[['NAME', 'length']].to_dict()).to_dict(flatten_metadata=False) \
                   for _, r in gdf.iterrows()]

df_of_hr = pd.DataFrame(data = recs)
QA_check_uuid_are_unique(df_of_hr)
QA_check_unique_uuid_in_uuid_array(df_of_hr, 'has_observations')
save_data_file_if_different(DATA_FOLDER, 'historical_records',  recs, f'1808_street_network_hrs', RDEType.HR.value)

# Obs RDE Production
tpe = "street toponym"
gpd.options.io_engine = "pyogrio"

observations = [produce_obs_obj(v.obs_uuid, TR_OBJ, DS_UUID, v.hr_uuid, tpe, v.coordinate, [v.uuid])
                for _, v in gdf.iterrows()]
df_obs = pd.DataFrame(observations)
QA_check_uuid_are_unique(df_obs)
QA_check_unique_uuid_in_uuid_array(df_obs, 'has_geometries')
save_data_file_if_different(DATA_FOLDER, 'observations', observations, '1808_street_network_obs', RDEType.OBS.value)

# Dataset Object Production
CONF = DATA_CONFIG['DATASET_CONFIGURATION']

# the columns of the df needs to be ordered the way we want them to be ordered then in the configuration file.
labels = CONF['labels']
order = labels.keys()
ds_conf, md = produce_configuration_file_from_metadata_df(
    VTM_SN_UUID5_NS,
    gdf[order], 
    CONF
)

ds = produce_dataset_obj(
    DS_UUID,
    DS_SLUG,
    '1.1.0',
    CONF['name'],
    [MANIFEST_ID],
    TR_OBJ,
    0,
    ds_conf,
    md,
    venice_area_uuids
)
save_data_file_if_different(DATA_FOLDER, 'datasets', [ds], f'1808_street_network_dataset', RDEType.DATASET.value, is_dataset_obj=True)
write_annotations(Path.cwd(), UUIDManager(DATA_CONFIG['UUID_NAMESPACE']), (
    (hr['id'], hr['metadata'].get('NAME'), line) for hr, line in zip(recs, board_lines, strict=True)
))
