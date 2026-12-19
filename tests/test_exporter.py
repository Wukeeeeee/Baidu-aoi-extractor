import geopandas as gpd
import pytest
from shapely.geometry import Polygon, shape

from core.exporter import export_aoi_geojson, export_aoi_shp


@pytest.mark.parametrize("fmt", ["geojson", "shp"])
def test_self_crossing_aoi_retains_both_lobes(fmt, tmp_path):
    points = [(0, 0), (2, 2), (0, 2), (2, 0)]
    if fmt == "geojson":
        feature, = export_aoi_geojson(points, "test")["features"]
        geom = shape(feature["geometry"])
    else:
        path = str(tmp_path / "test.shp")
        assert export_aoi_shp(points, "test", path)
        geom, = gpd.read_file(path).geometry

    top = Polygon([(0, 2), (2, 2), (1, 1)])
    bottom = Polygon([(0, 0), (2, 0), (1, 1)])
    assert geom.is_valid and geom.equals(top.union(bottom))


def test_collapsed_aoi_is_not_exported():
    assert export_aoi_geojson([(0, 0), (1, 1), (2, 2)], "line") is None
