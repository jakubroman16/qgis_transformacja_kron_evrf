import os
import sys
import tempfile
import unittest

import numpy as np
from osgeo import gdal, osr

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import core  # noqa: E402


def _make_geotiff(
    path: str,
    arr: np.ndarray,
    gt=(100.0, 1.0, 0.0, 200.0, 0.0, -1.0),
    epsg: int | None = 2180,
    nodata: float | None = -9999.0,
):
    driver = gdal.GetDriverByName("GTiff")
    h, w = arr.shape
    dtype = gdal.GDT_Float64 if arr.dtype == np.float64 else gdal.GDT_Float32
    ds = driver.Create(path, w, h, 1, dtype)
    ds.SetGeoTransform(gt)
    if epsg is not None:
        srs = osr.SpatialReference()
        if srs.ImportFromEPSG(epsg) != 0:
            srs.SetWellKnownGeogCS("WGS84")
            if epsg != 4326:
                srs.SetUTM(33 if epsg == 2180 else 34, True)
        ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    if nodata is not None:
        band.SetNoDataValue(float(nodata))
    band.WriteArray(arr)
    band.FlushCache()
    ds = None


class TestCore(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(core.extract_sheet_code("nmt_kron_M-34-12-A-b-1.tif"), "m_34_12_a_b_1")
        self.assertIsNone(core.extract_sheet_code("random_file.tif"))
        self.assertEqual(core.build_evrf_output_filename("/tmp/nmt_kron_ark1.tif"), "evrf_nmt_ark1.tif")
        self.assertEqual(core.build_evrf_output_filename("/tmp/ark1.tif"), "evrf_nmt_ark1.tif")
        files = ["a10.tif", "a2.tif", "a1.tif"]
        self.assertEqual(sorted(files, key=core.natural_stem_key), ["a1.tif", "a2.tif", "a10.tif"])

    def test_get_valid_mask(self):
        arr = np.array([1.0, np.nan, np.inf, -9999.0, 2.5], dtype=np.float32)
        mask = core.get_valid_mask(arr, -9999.0)
        self.assertEqual(mask.tolist(), [True, False, False, False, True])

    def test_spatial_key_includes_crs(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "r1.tif")
            p2 = os.path.join(tmp, "r2.tif")
            arr = np.ones((4, 4), dtype=np.float32)
            _make_geotiff(p1, arr, epsg=2180)
            _make_geotiff(p2, arr, epsg=2177)
            self.assertNotEqual(core.get_spatial_key(p1), core.get_spatial_key(p2))

    def test_verify_pair_ok_and_grid_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            pk = os.path.join(tmp, "k.tif")
            pe = os.path.join(tmp, "e.tif")
            pe_bad = os.path.join(tmp, "e_bad.tif")
            arr_k = np.array([[10.0, 10.0], [10.0, -9999.0]], dtype=np.float32)
            arr_e = np.array([[10.16, 10.18], [10.14, -9999.0]], dtype=np.float32)
            _make_geotiff(pk, arr_k)
            _make_geotiff(pe, arr_e)
            _make_geotiff(pe_bad, np.ones((3, 3), dtype=np.float32))

            res = core.verify_pair(pk, pe, low=0.135, high=0.185)
            self.assertEqual(res["status"], "ok")
            self.assertAlmostEqual(res["mean"], 0.16, places=4)
            self.assertEqual(res["valid_count"], 3)
            self.assertAlmostEqual(res["in_tol_pct"], 100.0, places=2)

            res_bad = core.verify_pair(pk, pe_bad, low=0.14, high=0.18)
            self.assertEqual(res_bad["status"], "grid_error")

    def test_transform_kron_file_bilinear_and_nearest(self):
        with tempfile.TemporaryDirectory() as tmp:
            pk = os.path.join(tmp, "nmt_kron_test.tif")
            pd = os.path.join(tmp, "diff.tif")
            out_nn = os.path.join(tmp, "out_nn.tif")
            out_bl = os.path.join(tmp, "out_bl.tif")

            arr_k = np.array([[100.0, 100.0], [100.0, -9999.0]], dtype=np.float32)
            arr_d = np.array([[0.10, 0.20], [0.10, 0.20]], dtype=np.float32)
            _make_geotiff(pk, arr_k, gt=(100.0, 1.0, 0.0, 200.0, 0.0, -1.0))
            _make_geotiff(pd, arr_d, gt=(100.0, 1.0, 0.0, 200.0, 0.0, -1.0))

            diff_ctx = core.load_diff_raster(pd)
            stats_nn = core.transform_kron_file(pk, out_nn, diff_ctx, "+", "nearest")
            self.assertEqual(stats_nn["valid_count"], 3)

            ds = gdal.Open(out_nn)
            out_arr = ds.GetRasterBand(1).ReadAsArray()
            ds = None
            self.assertAlmostEqual(float(out_arr[0, 0]), 100.10, places=4)
            self.assertAlmostEqual(float(out_arr[0, 1]), 100.20, places=4)
            self.assertAlmostEqual(float(out_arr[1, 1]), -9999.0, places=4)

            stats_bl = core.transform_kron_file(pk, out_bl, diff_ctx, "-", "bilinear")
            self.assertEqual(stats_bl["valid_count"], 3)
            ds = gdal.Open(out_bl)
            out_arr_bl = ds.GetRasterBand(1).ReadAsArray()
            ds = None
            self.assertAlmostEqual(float(out_arr_bl[0, 0]), 99.90, places=4)


if __name__ == "__main__":
    unittest.main()
