"""Create one deterministic, dataset-specific PoI per observation."""
from timeatlas.RDEModel import HeightInfo, PointOfInterest


def create_dedicated_points_of_interest(observations, uuid_manager):
    pois = []
    for observation in observations:
        if observation.geometry is None or observation.geometry.is_empty:
            raise ValueError(f"Observation {observation.id} has no point geometry")
        poi = PointOfInterest(
            id=(uuid_manager, str(observation.id)),
            geometry=observation.geometry,
            height=HeightInfo(terrain=0.0, building=0.0),
        )
        observation.part_of_point_of_interest = poi.id
        pois.append(poi)
    return pois
