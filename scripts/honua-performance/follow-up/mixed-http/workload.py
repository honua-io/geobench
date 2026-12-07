"""Requests for the fixed mixed HTTP workload. Every timed cycle contains each case once."""

import json
from dataclasses import dataclass
from urllib.parse import quote, urlencode


@dataclass(frozen=True)
class Case:
    name: str
    path: str
    kind: str
    eligible: bool = True


def build(f):
    def make(name, route, args, kind, eligible=True):
        return Case(name, route + "?" + urlencode(args), kind, eligible)

    service = quote(f["service"], safe="")
    geo = f"/rest/services/{service}/FeatureServer"
    poly = geo + f"/{f['polygon_layer']}/query"
    point = geo + f"/{f['point_layer']}/query"
    collections = "/ogc/features/collections/"
    item_suffix = "/items/" + str(f["native_id"])
    item = collections + quote(f["native_collection"], safe="") + item_suffix
    mapped_item = collections + quote(f["point_collection"], safe="") + item_suffix
    page = collections + quote(f["encoded_polygon_collection"], safe="") + "/items"
    name = f["name_field"]
    key = f["id_field"]
    query = {"where": "1=1", "outFields": f"{key},{name}", "orderByFields": key, "resultRecordCount": 16}
    wms = {"SERVICE": "WMS", "REQUEST": "GetMap", "VERSION": "1.3.0", "CRS": "CRS:84", "BBOX": f["wms_bbox"],
               "WIDTH": 128, "HEIGHT": 128, "FORMAT": "image/png", "LAYERS": f["wms_layer"], "STYLES": "", "TRANSPARENT": "TRUE"}
    map_path = f"/ogc/services/{service}/wms"
    wfs = {"service": "WFS", "request": "GetFeature", "version": "2.0.0", "typeNames": f["wfs_type"], "count": 8}
    sr = {"wkid": f["raster_srid"]}
    points = f["sample_points"]
    raster = f["raster_path"]
    samples = json.dumps({"points": points, "spatialReference": sr}, separators=(",", ":"))
    identify = json.dumps({"x": points[0][0], "y": points[0][1], "spatialReference": sr}, separators=(",", ":"))
    timed = [
        make("native_item", item, {"f": "json"}, "geojson"),
        make("native_conditional", item, {"f": "json"}, "conditional"),
        make("complex_page", page, {"f": "json", "limit": 8, "properties": name}, "geojson"),
        make("attributes", poly, dict(query, f="json", returnGeometry="false"), "json"),
        make("point_pbf", point, dict(query, f="pbf", returnGeometry="true", resultRecordCount=128), "pbf"),
        make("raster_samples", raster + "/getSamples",
             {"f": "json", "geometryType": "esriGeometryMultipoint", "geometry": samples}, "json"),
        make("raster_identify", raster + "/identify",
             {"f": "json", "geometryType": "esriGeometryPoint", "geometry": identify, "returnCatalogItems": "false"}, "json"),
        make("estimates", geo + f"/{f['polygon_layer']}/getEstimates", {"f": "json"}, "json"),
        make("wms_nearest", map_path, dict(wms, TIME=f["wms_time"]), "png"),
        make("wfs_attributes", "/wfs", dict(wfs, propertyName=name), "xml"),
        make("control_item_gml", mapped_item, {"f": "gml"}, "xml", False),
        make("control_attributes_geometry", poly, dict(query, f="json", returnGeometry="true"), "json", False),
        make("control_wms_default", map_path, wms, "png", False),
        make("control_wfs_geometry", "/wfs", wfs, "xml", False),
    ]
    exact = make("reference_wms_exact", map_path, dict(wms, TIME=f["wms_nearest"]), "png")
    return timed, exact
