import math
import os
import re
import numpy as np
from osgeo import gdal, osr

TRANSFORM_STRIP_ROWS = 512
SHEET_CODE_RE = re.compile(
    r"(?:^|[-_])([mn][-_]\d{2}[-_]\d{1,3}(?:[-_][a-d]){0,2}(?:[-_][1-4])*)(?=[-_]|$)",
    re.IGNORECASE,
)


class CancelledError(Exception):
    pass


def extract_sheet_code(path: str) -> str | None:
    stem = os.path.splitext(os.path.basename(path))[0]
    match = SHEET_CODE_RE.search(stem)
    if not match:
        return None
    return match.group(1).lower().replace("-", "_")


def natural_stem_key(path: str):
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", stem)]


def build_evrf_output_filename(kron_path: str) -> str:
    stem = os.path.splitext(os.path.basename(kron_path))[0]
    clean_stem = re.sub(r"^nmt_kron_", "", stem, flags=re.IGNORECASE) or stem
    return f"evrf_nmt_{clean_stem}.tif"


def get_valid_mask(arr: np.ndarray, nodata) -> np.ndarray:
    mask = np.isfinite(arr)
    if nodata is not None and not np.isnan(nodata):
        atol = 1e-6 if abs(nodata) > 1e-6 else 1e-9
        mask &= ~np.isclose(arr, nodata, rtol=1e-6, atol=atol)
    return mask


def open_gdal_raster(path: str) -> gdal.Dataset:
    ds = gdal.Open(path, gdal.GA_ReadOnly)
    if ds is None:
        err = gdal.GetLastErrorMsg() or "nieznany błąd GDAL"
        raise ValueError(f"Nie można otworzyć pliku '{os.path.basename(path)}': {err}")
    return ds


def get_geotransform(ds: gdal.Dataset) -> tuple[float, ...] | None:
    try:
        gt = ds.GetGeoTransform(can_return_null=True)
    except TypeError:
        gt = ds.GetGeoTransform()
        proj = ds.GetProjectionRef() or ds.GetProjection()
        if gt == (0.0, 1.0, 0.0, 0.0, 0.0, 1.0) and not proj:
            gt = None
    if gt is None:
        return None
    return tuple(float(v) for v in gt)


def geotransform_to_affine(gt: tuple[float, ...]) -> np.ndarray:
    return np.array([[gt[1], gt[2], gt[0]], [gt[4], gt[5], gt[3]]], dtype=np.float64)


def get_srs(ds: gdal.Dataset) -> osr.SpatialReference | None:
    wkt = ds.GetProjectionRef() or ds.GetProjection()
    if not wkt:
        return None
    srs = osr.SpatialReference()
    if srs.ImportFromWkt(wkt) != 0:
        return None
    return srs


def format_crs(srs: osr.SpatialReference | None) -> str:
    if srs is None:
        return "brak CRS"
    name = srs.GetName()
    auth_name = srs.GetAuthorityName(None)
    auth_code = srs.GetAuthorityCode(None)
    if auth_name and auth_code:
        return f"{auth_name}:{auth_code} ({name})" if name else f"{auth_name}:{auth_code}"
    return name or "nieznany CRS"


def is_geographic_crs(srs: osr.SpatialReference | None) -> bool:
    return bool(srs is not None and srs.IsGeographic())


def check_crs_compatibility(
    srs_a: osr.SpatialReference | None,
    srs_b: osr.SpatialReference | None,
    label_a: str = "KRON",
    label_b: str = "EVRF",
) -> tuple[bool, str]:
    if srs_a is None and srs_b is None:
        return True, ""
    if srs_a is None or srs_b is None:
        return (
            True,
            f"UWAGA: niepełna informacja o CRS ({label_a}={format_crs(srs_a)} | {label_b}={format_crs(srs_b)}).",
        )

    if bool(srs_a.IsSame(srs_b)):
        return True, ""

    auth_a = (srs_a.GetAuthorityName(None), srs_a.GetAuthorityCode(None))
    auth_b = (srs_b.GetAuthorityName(None), srs_b.GetAuthorityCode(None))
    if all(auth_a) and auth_a == auth_b:
        return True, ""

    return (
        False,
        f"Niezgodny poziomy CRS: {label_a}={format_crs(srs_a)} | {label_b}={format_crs(srs_b)}",
    )


def get_spatial_key(path: str):
    ds = None
    try:
        ds = gdal.Open(path, gdal.GA_ReadOnly)
        if ds is None or ds.RasterCount != 1:
            return None
        gt = get_geotransform(ds)
        if gt is None:
            return None
        srs = get_srs(ds)
        crs_key = None
        if srs is not None:
            auth_name = srs.GetAuthorityName(None)
            auth_code = srs.GetAuthorityCode(None)
            crs_key = f"{auth_name}:{auth_code}" if (auth_name and auth_code) else srs.ExportToWkt()
        is_geo = is_geographic_crs(srs)
        pos_dec = 7 if is_geo else 2
        scale_dec = 9 if is_geo else 6
        return (
            crs_key,
            ds.RasterYSize,
            ds.RasterXSize,
            round(gt[0], pos_dec),
            round(gt[3], pos_dec),
            round(gt[1], scale_dec),
            round(gt[5], scale_dec),
            round(gt[2], scale_dec),
            round(gt[4], scale_dec),
        )
    except Exception:
        return None
    finally:
        ds = None


def _pair_by_keys(
    kron_files: list[str],
    evrf_files: list[str],
    kron_keys: list,
    evrf_keys: list,
    label: str,
) -> tuple[list[tuple[str, str]], str] | None:
    if (
        all(k is not None for k in kron_keys)
        and all(k is not None for k in evrf_keys)
        and len(set(kron_keys)) == len(kron_files)
        and len(set(evrf_keys)) == len(evrf_files)
    ):
        evrf_by_key = dict(zip(evrf_keys, evrf_files))
        matched_pairs = []
        unmatched_kron = []
        used_evrf = set()

        for k_path, k_key in zip(kron_files, kron_keys):
            e_path = evrf_by_key.get(k_key)
            if e_path is not None:
                matched_pairs.append((k_path, e_path))
                used_evrf.add(e_path)
            else:
                unmatched_kron.append(k_path)

        unmatched_evrf = [p for p in evrf_files if p not in used_evrf]
        if not unmatched_kron and not unmatched_evrf:
            return matched_pairs, label

        if matched_pairs:
            unmatched_kron.sort(key=natural_stem_key)
            unmatched_evrf.sort(key=natural_stem_key)
            matched_pairs.extend(zip(unmatched_kron, unmatched_evrf))
            return matched_pairs, f"częściowo {label} + po nazwie ({len(unmatched_kron)} niedopasowanych)"
    return None


def pair_file_lists(kron_files: list[str], evrf_files: list[str]) -> tuple[list[tuple[str, str]], str]:
    if len(kron_files) <= 1:
        return list(zip(kron_files, evrf_files)), "1:1"

    spatial_res = _pair_by_keys(
        kron_files,
        evrf_files,
        [get_spatial_key(p) for p in kron_files],
        [get_spatial_key(p) for p in evrf_files],
        "przestrzennie (georeferencja)",
    )
    if spatial_res is not None:
        return spatial_res

    sheet_res = _pair_by_keys(
        kron_files,
        evrf_files,
        [extract_sheet_code(p) for p in kron_files],
        [extract_sheet_code(p) for p in evrf_files],
        "po godle arkusza",
    )
    if sheet_res is not None:
        return sheet_res

    return (
        list(zip(sorted(kron_files, key=natural_stem_key), sorted(evrf_files, key=natural_stem_key))),
        "po nazwie (naturalnie)",
    )


def check_geotiff_grid(
    ds_k: gdal.Dataset,
    ds_e: gdal.Dataset,
    allow_no_georef: bool = False,
) -> tuple[bool, str]:
    if ds_k.RasterCount != 1 or ds_e.RasterCount != 1:
        return (
            False,
            f"Raster wielokanałowy (wymagany 1 kanał): KRON={ds_k.RasterCount}, EVRF={ds_e.RasterCount}",
        )

    shape_k = (ds_k.RasterYSize, ds_k.RasterXSize)
    shape_e = (ds_e.RasterYSize, ds_e.RasterXSize)
    if shape_k != shape_e:
        return False, f"Różne wymiary: KRON={shape_k}, EVRF={shape_e}"

    srs_k = get_srs(ds_k)
    srs_e = get_srs(ds_e)
    crs_ok, crs_msg = check_crs_compatibility(srs_k, srs_e, "KRON", "EVRF")
    if not crs_ok:
        return False, crs_msg

    atol = 1e-9 if (is_geographic_crs(srs_k) or is_geographic_crs(srs_e)) else 1e-6
    gt_k = get_geotransform(ds_k)
    gt_e = get_geotransform(ds_e)

    if gt_k is not None and gt_e is not None:
        if not np.allclose(gt_k, gt_e, rtol=0.0, atol=atol):
            return False, "Niezgodne parametry georeferencji (rozdzielczość / początek siatki / rotacja)"
        return True, crs_msg or "OK (GDAL)"

    if gt_k is None and gt_e is None:
        if allow_no_georef:
            return True, crs_msg or "UWAGA: brak georeferencji (sprawdzono tylko wymiary rastra)"
        return (
            False,
            "Brak georeferencji (brak tagów GeoTIFF oraz plików .tfw/.aux.xml). "
            "Jeśli to zwykły TIFF bez georeferencji, zaznacz opcję 'Dopuszczaj brak georeferencji'.",
        )

    return (
        False,
        f"Niezgodna obecność georeferencji: KRON={'OK' if gt_k else 'brak'} | EVRF={'OK' if gt_e else 'brak'}",
    )


def verify_pair(
    kron_path: str,
    evrf_path: str,
    low: float,
    high: float,
    allow_no_georef: bool = False,
    cancel_check=None,
) -> dict:
    ds_k = open_gdal_raster(kron_path)
    ds_e = None
    try:
        ds_e = open_gdal_raster(evrf_path)
        grid_ok, grid_msg = check_geotiff_grid(ds_k, ds_e, allow_no_georef=allow_no_georef)
        if not grid_ok:
            return {"status": "grid_error", "grid_msg": grid_msg}

        band_k = ds_k.GetRasterBand(1)
        band_e = ds_e.GetRasterBand(1)
        nodata_k = band_k.GetNoDataValue()
        nodata_e = band_e.GetNoDataValue()
        crs_k = format_crs(get_srs(ds_k))
        crs_e = format_crs(get_srs(ds_e))

        height = ds_k.RasterYSize
        width = ds_k.RasterXSize
        total_count = height * width

        valid_count = 0
        nodata_mismatch = 0
        mean_v = 0.0
        m2 = 0.0
        in_tol_count = 0

        for r_start in range(0, height, TRANSFORM_STRIP_ROWS):
            if cancel_check and cancel_check():
                raise CancelledError("Weryfikacja przerwana przez użytkownika.")
            n_rows = min(TRANSFORM_STRIP_ROWS, height - r_start)
            arr_k = band_k.ReadAsArray(0, r_start, width, n_rows)
            arr_e = band_e.ReadAsArray(0, r_start, width, n_rows)
            if arr_k is None or arr_e is None:
                raise ValueError("Błąd odczytu danych rastrowych z pliku.")

            valid_k = get_valid_mask(arr_k, nodata_k)
            valid_e = get_valid_mask(arr_e, nodata_e)
            valid_both = valid_k & valid_e
            nodata_mismatch += int(np.count_nonzero(valid_k ^ valid_e))

            strip_valid_count = int(np.count_nonzero(valid_both))
            if strip_valid_count == 0:
                continue

            diffs = arr_e[valid_both].astype(np.float64) - arr_k[valid_both].astype(np.float64)
            s_mean = float(np.mean(diffs))
            s_m2 = float(np.sum((diffs - s_mean) ** 2))
            s_in_tol = int(np.count_nonzero((diffs >= low) & (diffs <= high)))

            if valid_count == 0:
                mean_v = s_mean
                m2 = s_m2
                valid_count = strip_valid_count
            else:
                delta = s_mean - mean_v
                new_count = valid_count + strip_valid_count
                mean_v = mean_v + delta * (strip_valid_count / new_count)
                m2 = m2 + s_m2 + (delta ** 2) * (valid_count * strip_valid_count / new_count)
                valid_count = new_count

            in_tol_count += s_in_tol

        if valid_count == 0:
            return {"status": "no_data"}

        std_v = math.sqrt(m2 / valid_count)
        in_tol_pct = (in_tol_count / valid_count) * 100.0
        return {
            "status": "ok",
            "mean": mean_v,
            "std": std_v,
            "m2": m2,
            "in_tol_count": in_tol_count,
            "in_tol_pct": in_tol_pct,
            "valid_count": valid_count,
            "total_count": total_count,
            "nodata_mismatch": nodata_mismatch,
            "crs_k": crs_k,
            "crs_e": crs_e,
            "grid_msg": grid_msg,
        }
    finally:
        ds_e = None
        ds_k = None


def _require_affine_georef(ds: gdal.Dataset, path: str, label: str) -> tuple[tuple[float, ...], np.ndarray]:
    gt = get_geotransform(ds)
    if gt is None:
        raise ValueError(
            f"{label} ({os.path.basename(path)}): brak georeferencji "
            "(wymagane tagi GeoTIFF lub plik .tfw/.aux.xml)."
        )
    affine = geotransform_to_affine(gt)
    det = float(affine[0, 0] * affine[1, 1] - affine[0, 1] * affine[1, 0])
    if abs(det) < 1e-18:
        raise ValueError(f"{label} ({os.path.basename(path)}): osobliwa macierz georeferencji (det=0).")
    return gt, affine


def load_diff_raster(diff_path: str) -> dict:
    ds_d = open_gdal_raster(diff_path)
    try:
        if ds_d.RasterCount != 1:
            raise ValueError(f"Plik różnic musi być 1-pasmowy (otrzymano kanałów: {ds_d.RasterCount}).")

        srs_d = get_srs(ds_d)
        _, affine_d = _require_affine_georef(ds_d, diff_path, "Plik różnic")
        band_d = ds_d.GetRasterBand(1)
        nodata_d = band_d.GetNoDataValue()
        arr_d = band_d.ReadAsArray()
        if arr_d is None:
            raise ValueError("Nie udało się odczytać danych z pliku różnic.")
    finally:
        ds_d = None

    valid_d = get_valid_mask(arr_d, nodata_d)
    if not np.any(valid_d):
        raise ValueError("Plik różnic nie zawiera żadnych prawidłowych pikseli (same wartości NoData).")

    arr_d_safe = np.where(valid_d, arr_d.astype(np.float64), 0.0)
    return {
        "path": diff_path,
        "shape": arr_d.shape,
        "srs": srs_d,
        "affine": affine_d,
        "L_inv": np.linalg.inv(affine_d[:, :2]),
        "nodata": nodata_d,
        "valid": valid_d,
        "arr_safe": arr_d_safe,
    }


def _sample_diff_values(
    col_v: np.ndarray,
    row_v: np.ndarray,
    diff_ctx: dict,
    method: str,
    r_valid_abs: np.ndarray,
    c_valid: np.ndarray,
    x_v: np.ndarray,
    y_v: np.ndarray,
) -> np.ndarray:
    h_d, w_d = diff_ctx["shape"]
    valid_d = diff_ctx["valid"]
    arr_d_safe = diff_ctx["arr_safe"]

    if method == "nearest":
        c_nn = np.clip(np.rint(col_v).astype(np.intp), 0, w_d - 1)
        r_nn = np.clip(np.rint(row_v).astype(np.intp), 0, h_d - 1)
        ok = valid_d[r_nn, c_nn]
        if not np.all(ok):
            bad = int(np.flatnonzero(~ok)[0])
            raise ValueError(
                f"Piksel KRON ({int(r_valid_abs[bad])}, {int(c_valid[bad])}) o współrzędnych "
                f"({float(x_v[bad]):.3f}, {float(y_v[bad]):.3f}) trafia na NoData w pliku różnic."
            )
        return arr_d_safe[r_nn, c_nn]

    if method == "bilinear":
        col_c = np.clip(col_v, 0.0, float(w_d - 1))
        row_c = np.clip(row_v, 0.0, float(h_d - 1))
        c0 = np.floor(col_c).astype(np.intp)
        r0 = np.floor(row_c).astype(np.intp)
        c1 = np.minimum(c0 + 1, w_d - 1)
        r1 = np.minimum(r0 + 1, h_d - 1)
        wx = col_c - c0
        wy = row_c - r0
        w00 = (1.0 - wx) * (1.0 - wy)
        w10 = wx * (1.0 - wy)
        w01 = (1.0 - wx) * wy
        w11 = wx * wy

        eps_w = 1e-12
        ok = (
            ((w00 <= eps_w) | valid_d[r0, c0])
            & ((w10 <= eps_w) | valid_d[r0, c1])
            & ((w01 <= eps_w) | valid_d[r1, c0])
            & ((w11 <= eps_w) | valid_d[r1, c1])
        )
        if not np.all(ok):
            bad = int(np.flatnonzero(~ok)[0])
            raise ValueError(
                f"Piksel KRON ({int(r_valid_abs[bad])}, {int(c_valid[bad])}) o współrzędnych "
                f"({float(x_v[bad]):.3f}, {float(y_v[bad]):.3f}) trafia na obszar NoData w pliku różnic."
            )
        return (
            w00 * arr_d_safe[r0, c0]
            + w10 * arr_d_safe[r0, c1]
            + w01 * arr_d_safe[r1, c0]
            + w11 * arr_d_safe[r1, c1]
        )

    raise ValueError(f"Nieznana metoda próbkowania: {method}")


def transform_kron_file(
    kron_path: str,
    out_path: str,
    diff_ctx: dict,
    operation: str,
    method: str,
    cancel_check=None,
) -> dict:
    if operation not in ("+", "-"):
        raise ValueError(f"Nieobsługiwana operacja: {operation}")

    ds_k = open_gdal_raster(kron_path)
    out_ds = None
    tmp_path = ""
    tmp_created = False

    try:
        if ds_k.RasterCount != 1:
            raise ValueError(f"Plik KRON musi być 1-pasmowy (otrzymano kanałów: {ds_k.RasterCount}).")

        srs_k = get_srs(ds_k)
        crs_ok, crs_msg = check_crs_compatibility(srs_k, diff_ctx["srs"], "KRON", "Różnice")
        if not crs_ok:
            raise ValueError(crs_msg)

        gt_k, affine_k = _require_affine_georef(ds_k, kron_path, "Plik KRON")
        proj_k = ds_k.GetProjectionRef() or ds_k.GetProjection()
        area_or_point = ds_k.GetMetadataItem("AREA_OR_POINT")

        band_k = ds_k.GetRasterBand(1)
        nodata_k = band_k.GetNoDataValue()
        in_gdal_type = band_k.DataType
        if in_gdal_type == gdal.GDT_Float64:
            out_gdal_type = gdal.GDT_Float64
            out_dtype = np.dtype(np.float64)
        else:
            out_gdal_type = gdal.GDT_Float32
            out_dtype = np.dtype(np.float32)

        h_k = ds_k.RasterYSize
        w_k = ds_k.RasterXSize
        h_d, w_d = diff_ctx["shape"]
        affine_d = diff_ctx["affine"]
        l_d_inv = diff_ctx["L_inv"]

        out_dir = os.path.dirname(out_path) or "."
        os.makedirs(out_dir, exist_ok=True)
        driver = gdal.GetDriverByName("GTiff")
        if driver is None:
            raise RuntimeError("Sterownik GDAL GTiff nie jest dostępny.")

        tmp_path = os.path.join(out_dir, f".{os.path.basename(out_path)}.{os.getpid()}.tmp.tif")
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

        out_ds = driver.Create(
            tmp_path,
            w_k,
            h_k,
            1,
            out_gdal_type,
            options=["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"],
        )
        if out_ds is None:
            err = gdal.GetLastErrorMsg() or "nieznany błąd zapisu"
            raise RuntimeError(f"Nie można utworzyć pliku tymczasowego '{tmp_path}': {err}")
        tmp_created = True

        out_ds.SetGeoTransform(gt_k)
        if proj_k:
            out_ds.SetProjection(proj_k)
        if area_or_point:
            out_ds.SetMetadataItem("AREA_OR_POINT", area_or_point)

        out_band = out_ds.GetRasterBand(1)
        if nodata_k is not None:
            out_band.SetNoDataValue(float(nodata_k))

        cols_c = np.arange(w_k, dtype=np.float64)[None, :] + 0.5
        valid_count = 0
        diff_sum = 0.0
        diff_min = math.inf
        diff_max = -math.inf
        eps_bounds = 1e-6

        for r_start in range(0, h_k, TRANSFORM_STRIP_ROWS):
            if cancel_check and cancel_check():
                raise CancelledError("Transformacja przerwana przez użytkownika.")
            n_rows = min(TRANSFORM_STRIP_ROWS, h_k - r_start)
            arr_strip = band_k.ReadAsArray(0, r_start, w_k, n_rows)
            if arr_strip is None:
                raise ValueError("Błąd odczytu danych z pliku KRON.")

            out_strip = arr_strip.astype(out_dtype, copy=True)
            valid_strip = get_valid_mask(arr_strip, nodata_k)

            if np.any(valid_strip):
                rows_c = np.arange(r_start, r_start + n_rows, dtype=np.float64)[:, None] + 0.5
                x_grid = affine_k[0, 0] * cols_c + affine_k[0, 1] * rows_c + affine_k[0, 2]
                y_grid = affine_k[1, 0] * cols_c + affine_k[1, 1] * rows_c + affine_k[1, 2]

                r_rel, c_rel = np.nonzero(valid_strip)
                x_v = x_grid[r_rel, c_rel]
                y_v = y_grid[r_rel, c_rel]

                dx = x_v - affine_d[0, 2]
                dy = y_v - affine_d[1, 2]
                idx_x = l_d_inv[0, 0] * dx + l_d_inv[0, 1] * dy
                idx_y = l_d_inv[1, 0] * dx + l_d_inv[1, 1] * dy

                col_v = idx_x - 0.5
                row_v = idx_y - 0.5

                in_bounds = (
                    (col_v >= -0.5 - eps_bounds)
                    & (col_v <= (w_d - 0.5) + eps_bounds)
                    & (row_v >= -0.5 - eps_bounds)
                    & (row_v <= (h_d - 0.5) + eps_bounds)
                )
                r_abs = r_start + r_rel
                if not np.all(in_bounds):
                    bad = int(np.flatnonzero(~in_bounds)[0])
                    raise ValueError(
                        f"Piksel KRON ({int(r_abs[bad])}, {int(c_rel[bad])}) o współrzędnych "
                        f"({float(x_v[bad]):.3f}, {float(y_v[bad]):.3f}) wypada poza zasięgiem pliku różnic."
                    )

                diff_vals = _sample_diff_values(col_v, row_v, diff_ctx, method, r_abs, c_rel, x_v, y_v)
                kron_vals = arr_strip[r_rel, c_rel].astype(np.float64)
                evrf_vals = (kron_vals + diff_vals) if operation == "+" else (kron_vals - diff_vals)
                out_strip[r_rel, c_rel] = evrf_vals.astype(out_dtype)

                valid_count += int(diff_vals.size)
                diff_sum += float(np.sum(diff_vals))
                diff_min = min(diff_min, float(np.min(diff_vals)))
                diff_max = max(diff_max, float(np.max(diff_vals)))

            if out_band.WriteArray(out_strip, 0, r_start) != gdal.CE_None:
                err = gdal.GetLastErrorMsg() or "nieznany błąd zapisu"
                raise RuntimeError(f"Błąd zapisu danych do '{out_path}': {err}")

        out_band.FlushCache()
        out_band = None
        out_ds = None
        os.replace(tmp_path, out_path)
        tmp_created = False

        return {
            "valid_count": valid_count,
            "total_count": h_k * w_k,
            "diff_mean": (diff_sum / valid_count) if valid_count > 0 else 0.0,
            "diff_min": diff_min if valid_count > 0 else 0.0,
            "diff_max": diff_max if valid_count > 0 else 0.0,
            "crs_k": format_crs(srs_k),
            "crs_warning": crs_msg,
            "out_dtype": str(out_dtype),
        }
    except Exception:
        out_band = None
        out_ds = None
        if tmp_created and tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
    finally:
        out_band = None
        out_ds = None
        ds_k = None
