"""Write the deterministic WGS84 UInt16 GeoTIFF used by the raster tracks."""

import argparse

import numpy as np

WIDTH, HEIGHT, BLOCK = 7200, 3600, 256
PIXEL = 0.05


def blocks(nodata_stripes=False):
    columns = np.arange(WIDTH, dtype=np.uint16)
    for top in range(0, HEIGHT, BLOCK):
        rows = np.arange(top, min(top + BLOCK, HEIGHT), dtype=np.uint16)
        diagonal = columns + rows[:, None]
        pixels = (diagonal % 2047) + 1
        if nodata_stripes:
            pixels[diagonal % 64 < 8] = 0
        yield top, pixels


def generate(path, nodata_stripes=False):
    try:
        from osgeo import gdal, osr
    except ImportError:
        import rasterio
        from rasterio.transform import from_origin
        from rasterio.windows import Window

        with rasterio.open(path, "w", driver="GTiff", width=WIDTH, height=HEIGHT, count=1,
                           dtype="uint16", crs="EPSG:4326", transform=from_origin(-180, 90, PIXEL, PIXEL),
                           nodata=0, tiled=True, blockxsize=BLOCK, blockysize=BLOCK, compress="deflate") as dst:
            for top, pixels in blocks(nodata_stripes):
                dst.write(pixels, 1, window=Window(0, top, WIDTH, len(pixels)))
        return

    dataset = gdal.GetDriverByName("GTiff").Create(
        path, WIDTH, HEIGHT, 1, gdal.GDT_UInt16,
        options=["TILED=YES", "COMPRESS=DEFLATE", f"BLOCKXSIZE={BLOCK}", f"BLOCKYSIZE={BLOCK}"])
    dataset.SetGeoTransform((-180, PIXEL, 0, 90, 0, -PIXEL))
    crs = osr.SpatialReference()
    crs.ImportFromEPSG(4326)
    dataset.SetProjection(crs.ExportToWkt())
    band = dataset.GetRasterBand(1)
    band.SetNoDataValue(0)
    for top, pixels in blocks(nodata_stripes):
        band.WriteArray(pixels, 0, top)
    dataset.FlushCache()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    parser.add_argument("--nodata-stripes", action="store_true",
                        help="mark eight of every 64 diagonals as NoData for mask validation")
    args = parser.parse_args()
    generate(args.path, args.nodata_stripes)
