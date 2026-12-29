"""Тесты ядра Deflator: сканирование, конвертация, проверка, планировщик, эвристики."""
import os
import queue
import threading
import time

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

import deflator as D


def make_tif(path, w=256, h=256, count=1, dtype="uint8", compress=None, crs="EPSG:32637",
             nodata=None, overviews=(), tiled=True, pattern=True):
    if pattern:
        data = (np.arange(count * h * w, dtype=np.uint32).reshape(count, h, w) % 250).astype(dtype)
    else:
        data = np.random.default_rng(7).integers(0, 256, (count, h, w)).astype(dtype)
    kw = dict(driver="GTiff", width=w, height=h, count=count, dtype=dtype,
              transform=from_origin(5e5, 6e6, 10, 10))
    if crs:
        kw["crs"] = crs
    if tiled:
        kw.update(tiled=True, blockxsize=128, blockysize=128)
    if compress:
        kw["compress"] = compress
    if nodata is not None:
        kw["nodata"] = nodata
    with rasterio.open(path, "w", **kw) as dst:
        dst.write(data)
        if overviews:
            dst.build_overviews(list(overviews))
    return data


def scanned(path, rel="t.tif", opts=None):
    it = D.Item(path=str(path), rel=rel)
    D.scan_file(it, opts or D.Opts())
    return it


class Fake:
    """Минимальная замена App для планировщика _run."""

    def __init__(self):
        self.q = queue.Queue()
        self.cancel = threading.Event()


def collect(q):
    msgs = []
    while True:
        try:
            msgs.append(q.get_nowait())
        except queue.Empty:
            return msgs


# ---------------------------------------------------------------- чистые функции

def test_in_window():
    assert D.in_window(23, 22, 7) and D.in_window(6, 22, 7)
    assert not D.in_window(12, 22, 7)
    assert D.in_window(12, 8, 18) and not D.in_window(20, 8, 18)
    assert D.in_window(15, 0, 0)  # start == end — круглосуточно


def test_suggest_workers():
    assert D.suggest_workers(0, 0, 8) == 4
    assert D.suggest_workers(50, 200, 16) == 2
    assert D.suggest_workers(50, 200, 2) == 1
    assert D.suggest_workers(150, 150, 16) == 4
    assert D.suggest_workers(350, 300, 16) == 8
    assert D.suggest_workers(2000, 1500, 16) == 16
    assert D.suggest_workers(2000, 50, 16) == 2


def test_free_ram_and_mem_estimate():
    assert D.free_ram_mb() > 0
    it = D.Item(path="x", rel="x", size=600 << 20, comp="NONE", ovr="внутр. (6)")
    per = D.mem_per_worker_mb([it], D.Opts())
    assert per > 300  # 3 окна по 32 МБ + пирамида 1:2 x2 + кэш
    it2 = D.Item(path="x", rel="x", size=1 << 20, comp="NONE", ovr="нет")
    assert D.mem_per_worker_mb([it2], D.Opts()) < per


# ---------------------------------------------------------------- сканирование

def test_scan_classifies(tmp_path):
    p = tmp_path / "none.tif"
    make_tif(p)
    it = scanned(p)
    assert it.skip_reason is None and it.comp == "NONE"

    p2 = tmp_path / "def.tif"
    make_tif(p2, compress="DEFLATE")
    assert scanned(p2).skip_reason == "уже Deflate"

    p3 = tmp_path / "lzw.tif"
    make_tif(p3, compress="LZW")
    assert "пропуск" in scanned(p3).skip_reason
    assert scanned(p3, opts=D.Opts(recompress_lossless=True)).skip_reason is None


def test_scan_survives_unreadable_tags(tmp_path, monkeypatch):
    p = tmp_path / "t.tif"
    make_tif(p)
    from rasterio.io import DatasetReader
    def boom(self, bidx=0, ns=None):
        raise UnicodeDecodeError("utf-8", b"\xcf", 0, 1, "bad")
    monkeypatch.setattr(DatasetReader, "tags", boom)
    it = scanned(p)
    assert it.skip_reason is None and it.comp == "NONE"


# ---------------------------------------------------------------- конвертация

def test_process_folder_roundtrip(tmp_path):
    data = make_tif(tmp_path / "src.tif", count=3, dtype="uint16", nodata=0, overviews=(2, 4))
    src = str(tmp_path / "src.tif")
    mtime = 946684800  # 2000-01-01
    os.utime(src, (mtime, mtime))
    out = tmp_path / "out"
    it = scanned(src, rel="src.tif")
    res = D.process_file(it, D.Opts(mode="folder", outdir=str(out)), threading.Event())
    assert res["status"] == "ok"
    assert res["new"] < res["old"]
    dst = str(out / "src.tif")
    assert os.path.getmtime(dst) == mtime  # дата сохранена
    assert os.path.exists(src)             # оригинал на месте
    with rasterio.open(dst) as d:
        assert d.tags(ns="IMAGE_STRUCTURE").get("COMPRESSION") == "DEFLATE"
        assert d.crs.to_epsg() == 32637
        assert d.overviews(1) == [2, 4]
        assert np.array_equal(d.read(), data)
        assert d.nodatavals == (0,) * 3


def test_process_replace_with_backup(tmp_path):
    data = make_tif(tmp_path / "t.tif")
    src = str(tmp_path / "t.tif")
    it = scanned(src)
    res = D.process_file(it, D.Opts(backup=True), threading.Event())
    assert res["status"] == "ok"
    with rasterio.open(src) as d:
        assert d.tags(ns="IMAGE_STRUCTURE").get("COMPRESSION") == "DEFLATE"
        assert np.array_equal(d.read(), data)
    with rasterio.open(src + ".bak") as d:  # бэкап — исходные данные
        assert np.array_equal(d.read(), data)


def test_skip_if_not_smaller(tmp_path):
    src = str(tmp_path / "noise.tif")
    make_tif(tmp_path / "noise.tif", pattern=False)  # шум не жмётся
    it = scanned(src)
    res = D.process_file(it, D.Opts(skip_if_not_smaller=True), threading.Event())
    assert res["status"] == "skip"
    assert res["msg"] == "Deflate не уменьшил файл"
    with rasterio.open(src) as d:  # оригинал не тронут
        assert (d.tags(ns="IMAGE_STRUCTURE").get("COMPRESSION") or "NONE") == "NONE"


# ---------------------------------------------------------------- проверка

def test_verify_detects_corruption(tmp_path):
    make_tif(tmp_path / "src.tif", count=3)
    src = str(tmp_path / "src.tif")
    out = tmp_path / "out"
    it = scanned(src, rel="src.tif")
    res = D.process_file(it, D.Opts(mode="folder", outdir=str(out)), threading.Event())
    assert res["status"] == "ok"
    dst = str(out / "src.tif")
    # переворачиваем байты в середине файла (область данных тайлов)
    sz = os.path.getsize(dst)
    with open(dst, "r+b") as f:
        f.seek(sz // 2)
        chunk = bytearray(f.read(4096))
        for i in range(len(chunk)):
            chunk[i] ^= 0xFF
        f.seek(sz // 2)
        f.write(chunk)
    with pytest.raises(Exception):
        D.verify(src, dst, D.Opts(), threading.Event(), False)


def test_hash_path_equals_classic(tmp_path):
    make_tif(tmp_path / "src.tif", count=2, dtype="uint16", nodata=7)
    src = str(tmp_path / "src.tif")
    out = tmp_path / "out"
    it = scanned(src, rel="src.tif")
    res = D.process_file(it, D.Opts(mode="folder", outdir=str(out)), threading.Event())
    assert res["status"] == "ok"
    dst = str(out / "src.tif")
    res_h = {}
    D._hash_windows(src, threading.Event(), res_h)
    assert res_h.get("ok")
    # хэш-путь и классический путь оба принимают корректную копию
    D.verify(src, dst, D.Opts(), threading.Event(), False, src_hashes=res_h["hashes"])
    D.verify(src, dst, D.Opts(), threading.Event(), False)


def test_verify_overviews_mismatch(tmp_path):
    data = make_tif(tmp_path / "src.tif", overviews=(2, 4))
    src = str(tmp_path / "src.tif")
    dst = str(tmp_path / "dst.tif")
    make_tif(tmp_path / "dst.tif", overviews=(2, 4))
    # смещаем пиксели, строим от них пирамиды, затем возвращаем исходную базу:
    # база совпадает с оригиналом, а пирамиды остаются «застарелыми»
    with rasterio.open(dst, "r+") as d:
        shifted = ((data.astype("uint16") + 1) % 256).astype("uint8")
        d.write(shifted)
        d.build_overviews([2, 4])
        d.write(data)
    with pytest.raises(RuntimeError):
        D.verify(src, dst, D.Opts(), threading.Event(), False)


# ---------------------------------------------------------------- планировщик

def _make_items(tmp_path, n=2, w=128, h=128, count=1):
    out = tmp_path / "out"
    items = []
    for i in range(n):
        p = tmp_path / f"t{i}.tif"
        make_tif(p, w=w, h=h, count=count)
        it = scanned(p, rel=f"t{i}.tif")
        it.state = "queue"
        items.append(it)
    return items, D.Opts(mode="folder", outdir=str(out))


def test_scheduler_all_done_without_window(tmp_path):
    items, opts = _make_items(tmp_path)
    fake = Fake()
    th = threading.Thread(target=D.App._run, args=(fake, items, opts, 2, None), daemon=True)
    th.start()
    th.join(60)
    msgs = collect(fake.q)
    kinds = [m[0] for m in msgs]
    assert kinds[-1] == "finished"
    results = [m for m in msgs if m[0] == "result"]
    assert len(results) == len(items) and all(m[2]["status"] == "ok" for m in results)
    assert "period_open" in kinds and "period_end" not in kinds


def test_scheduler_waits_outside_window(tmp_path, monkeypatch):
    items, opts = _make_items(tmp_path)
    now_h = time.localtime().tm_hour
    win = ((now_h + 2) % 24, (now_h + 3) % 24)  # окно откроется только через 2 часа
    fake = Fake()
    th = threading.Thread(target=D.App._run, args=(fake, items, opts, 2, win), daemon=True)
    th.start()
    time.sleep(3)
    fake.cancel.set()
    th.join(30)
    msgs = collect(fake.q)
    kinds = [m[0] for m in msgs]
    assert "waiting" in kinds
    assert not any(m[0] == "result" and m[2]["status"] == "ok" for m in msgs)
    assert kinds[-1] == "finished"


def test_scheduler_period_end_once(tmp_path, monkeypatch):
    items, opts = _make_items(tmp_path, n=6)
    t0 = time.time()
    real = time.localtime

    def fake_localtime(*a):  # окно «закрывается» через 0.15 с после старта
        h = 10 if time.time() - t0 < 0.15 else 12
        return time.struct_time((2000, 1, 1, h, 0, 0, 0, 0, 0))
    monkeypatch.setattr(D.time, "localtime", fake_localtime)

    def slow_process(it, opts_, cancel):  # фиксированные 0.3 с на файл: тайминги не зависят от машины
        time.sleep(0.3)
        return {"status": "ok", "old": it.size, "new": it.size // 2, "msg": "0.3 с"}
    monkeypatch.setattr(D, "process_file", slow_process)
    try:
        fake = Fake()
        th = threading.Thread(target=D.App._run, args=(fake, items, opts, 1, (9, 11)), daemon=True)
        th.start()
        time.sleep(2)
        fake.cancel.set()
        th.join(30)
    finally:
        monkeypatch.setattr(D.time, "localtime", real)
    msgs = collect(fake.q)
    kinds = [m[0] for m in msgs]
    assert kinds.count("period_open") == 1
    assert kinds.count("period_end") == 1
    assert "waiting" in kinds
    assert kinds[-1] == "finished"


def test_selftest_cleans_tempdir(tmp_path):
    import glob
    import tempfile

    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "deflator_selftest_*")))
    rep = tmp_path / "st.txt"
    rc = D.selftest(str(rep))
    after = set(glob.glob(os.path.join(tempfile.gettempdir(), "deflator_selftest_*")))
    assert rc == 0
    assert "exit=0" in rep.read_text(encoding="utf-8")
    assert after - before == set()


def test_folder_mode_keeps_source_comp(tmp_path):
    src = str(tmp_path / "src.tif")
    make_tif(src)
    out = tmp_path / "out"
    it = scanned(src, rel="src.tif")
    res = D.process_file(it, D.Opts(mode="folder", outdir=str(out)), threading.Event())
    assert res["status"] == "ok" and res["mode"] == "folder"

    class Stub:
        def __init__(self, mode):
            self.cur_mode = mode
            self.stats = dict(ok=0, err=0, skip=0, old=0, new=0, done_bytes=0, total=1, total_bytes=it.size, n_done=0)
            self.period = dict(ok=0, err=0, skip=0, old=0, new=0)
            self.write = lambda *a, **kw: None
            self.journal = lambda *a, **kw: None

    it_folder = scanned(src, rel="src.tif")
    D.App.on_result(Stub("folder"), it_folder, res)
    assert it_folder.state == "done"
    assert it_folder.comp == "NONE"
    assert it_folder.skip_reason is None

    it_rep = scanned(src, rel="src.tif")
    D.App.on_result(Stub("replace"), it_rep, {**res, "mode": "replace"})
    assert it_rep.state == "done"
    assert it_rep.comp == "DEFLATE"
    assert it_rep.skip_reason == "уже Deflate"


def test_verify_cp1251_crs_and_tags(tmp_path, monkeypatch):
    def make_cp1251_crs_tif(path, central_meridian=37.5, crs_name=True):
        wkt = (
            'PROJCS["MSK_CUSTOM_NAME_123",GEOGCS["Pulkovo 1942",'
            'DATUM["Pulkovo_1942",SPHEROID["Krassowsky 1940",6378245,298.3]],'
            'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]],'
            f'PROJECTION["Transverse_Mercator"],PARAMETER["latitude_of_origin",0],'
            f'PARAMETER["central_meridian",{central_meridian}],PARAMETER["scale_factor",1],'
            'PARAMETER["false_easting",1300000],PARAMETER["false_northing",-4511057.628],'
            'UNIT["metre",1]]'
        )
        make_tif(path, crs=wkt if crs_name else None)
        if crs_name:
            raw = path.read_bytes().replace(
                b"MSK_CUSTOM_NAME_123",
                b"\xcc\xd1\xca_50_\xc7\xee\xed\xe0_2_\xd2\xe5\xf1\xf21",
            )
            path.write_bytes(raw)

    src = tmp_path / "cp_src.tif"
    make_cp1251_crs_tif(src)
    with pytest.raises(UnicodeDecodeError):
        rasterio.open(src).close()

    out = tmp_path / "out"
    it = scanned(src, rel="cp_src.tif")
    assert it.skip_reason is None
    res = D.process_file(it, D.Opts(mode="folder", outdir=str(out)), threading.Event())
    assert res["status"] == "ok"

    no_crs = tmp_path / "no_crs.tif"
    make_cp1251_crs_tif(no_crs, crs_name=False)
    with pytest.raises(RuntimeError):
        D.verify(str(src), str(no_crs), D.Opts(verify_pixels=False), threading.Event(), False)

    bad_cm = tmp_path / "bad_cm.tif"
    make_cp1251_crs_tif(bad_cm, central_meridian=39.5)
    with pytest.raises(RuntimeError):
        D.verify(str(src), str(bad_cm), D.Opts(verify_pixels=False), threading.Event(), False)

    # Сырые TIFF-теги (270) при ошибке UTF-8 в tags()
    t1 = tmp_path / "t1.tif"
    t2 = tmp_path / "t2.tif"
    t3 = tmp_path / "t3.tif"
    for p, desc in ((t1, "DESC_SAME_01"), (t2, "DESC_SAME_01"), (t3, "DESC_DIFF_02")):
        make_tif(p)
        with rasterio.open(p, "r+") as ds:
            ds.update_tags(TIFFTAG_IMAGEDESCRIPTION=desc)

    from rasterio.io import DatasetReader
    orig_tags = DatasetReader.tags

    def bad_root_tags(self, bidx=0, ns=None):
        if bidx == 0 and ns is None:
            raise UnicodeDecodeError("utf-8", b"\xd2", 0, 1, "bad")
        return orig_tags(self, bidx, ns)

    monkeypatch.setattr(DatasetReader, "tags", bad_root_tags)
    D.verify(str(t1), str(t2), D.Opts(verify_pixels=False), threading.Event(), False)
    with pytest.raises(RuntimeError):
        D.verify(str(t1), str(t3), D.Opts(verify_pixels=False), threading.Event(), False)


def _gdal_scanned(path, opts=None):
    st = os.stat(path)
    it = D.Item(path=str(path), rel=os.path.basename(str(path)), size=st.st_size, mtime_ns=st.st_mtime_ns)
    has_msk = os.path.exists(str(path) + ".msk")
    has_ovr = os.path.exists(str(path) + ".ovr")
    has_rrd = os.path.exists(str(path) + ".rrd")
    D._scan_file_gdal(it, opts or D.Opts(), has_msk, has_ovr, has_rrd)
    it.scanned = True
    return it


def test_fast_scan_matches_gdal_bigtiff_and_overviews(tmp_path):
    cases = [
        ("none_plain.tif", dict(compress=None, overviews=()), False, False),
        ("none_ovr.tif", dict(compress=None, overviews=(2, 4)), False, False),
        ("deflate_ovr.tif", dict(compress="DEFLATE", overviews=(2, 4)), False, False),
        ("lzw_plain.tif", dict(compress="LZW", overviews=()), False, False),
        ("packbits.tif", dict(compress="PACKBITS", overviews=()), False, False),
        ("big_none.tif", dict(compress=None, overviews=(2, 4)), True, False),
        ("big_deflate.tif", dict(compress="DEFLATE", overviews=(2,)), True, False),
        ("int_mask.tif", dict(compress=None, overviews=(2,)), False, True),
    ]
    for name, kw, bigtiff, internal_mask in cases:
        p = tmp_path / name
        data = np.zeros((1, 256, 256), dtype="uint8")
        open_kw = dict(
            driver="GTiff", width=256, height=256, count=1, dtype="uint8",
            crs="EPSG:32637", transform=from_origin(5e5, 6e6, 10, 10),
            tiled=True, blockxsize=128, blockysize=128,
        )
        if kw["compress"]:
            open_kw["compress"] = kw["compress"]
        if bigtiff:
            open_kw["BIGTIFF"] = "YES"
        env_kw = {"GDAL_TIFF_INTERNAL_MASK": "YES"} if internal_mask else {}
        with rasterio.Env(**env_kw):
            with rasterio.open(p, "w", **open_kw) as dst:
                dst.write(data)
                if internal_mask:
                    mask = np.full((256, 256), 255, dtype="uint8")
                    mask[:32, :32] = 0
                    dst.write_mask(mask)
                if kw["overviews"]:
                    dst.build_overviews(list(kw["overviews"]))

        for recomp in (False, True):
            opts = D.Opts(recompress_lossless=recomp)
            fast = scanned(p, opts=opts)
            slow = _gdal_scanned(p, opts=opts)
            assert (fast.comp, fast.ovr, fast.skip_reason) == (slow.comp, slow.ovr, slow.skip_reason), (name, recomp)


def test_fast_scan_external_ovr_and_msk(tmp_path):
    p = tmp_path / "ext_ovr.tif"
    make_tif(p)
    ovr = tmp_path / "ext_ovr.tif.ovr"
    with rasterio.open(ovr, "w", driver="GTiff", width=128, height=128, count=1, dtype="uint8") as ds:
        ds.write(np.zeros((1, 128, 128), dtype="uint8"))
    with rasterio.open(ovr, "r+") as ds:
        ds.build_overviews([2])
    sibs = {"ext_ovr.tif.ovr"}
    it1 = D.Item(path=str(p), rel="ext_ovr.tif")
    D.scan_file(it1, D.Opts(), siblings=sibs)
    assert it1.ovr == "внешние (2)" and it1.skip_reason is None
    it2 = scanned(p)
    assert it2.ovr == "внешние (2)" and it2.skip_reason is None

    p_msk = tmp_path / "with_msk.tif"
    make_tif(p_msk)
    (tmp_path / "with_msk.tif.msk").write_bytes(b"mask")
    it3 = D.Item(path=str(p_msk), rel="with_msk.tif")
    D.scan_file(it3, D.Opts(), siblings={"with_msk.tif.msk"})
    assert it3.skip_reason == "внешняя маска .msk"
    assert scanned(p_msk).skip_reason == "внешняя маска .msk"


def test_fast_scan_multipage_tiff(tmp_path):
    from PIL import Image
    p = tmp_path / "multi.tif"
    im1 = Image.fromarray(np.zeros((32, 32), dtype=np.uint8))
    im2 = Image.fromarray(np.ones((32, 32), dtype=np.uint8))
    im1.save(p, format="TIFF", save_all=True, append_images=[im2])
    it = scanned(p)
    assert it.skip_reason == "многостраничный TIFF (subdatasets)"


def test_fast_scan_non_tiff_falls_back_to_gdal(tmp_path):
    from PIL import Image
    p = tmp_path / "fake.tif"
    Image.fromarray(np.zeros((16, 16, 3), dtype=np.uint8)).save(p, format="PNG")
    it = scanned(p)
    assert it.skip_reason == "не GTiff (PNG)"


def test_scan_cache_validation():
    base = {"size": 100, "mtime_ns": 12345, "comp": "NONE", "ovr": "нет", "skip": None}
    assert D._can_use_cached_scan(base, 100, 12345, False, False, set(), "a.tif")
    assert not D._can_use_cached_scan(base, 101, 12345, False, False, set(), "a.tif")
    assert not D._can_use_cached_scan(base, 100, 99999, False, False, set(), "a.tif")
    assert not D._can_use_cached_scan(base, 100, 12345, False, False, {"a.tif.msk"}, "a.tif")
    assert not D._can_use_cached_scan(base, 100, 12345, False, False, {"a.tif.ovr"}, "a.tif")
    lzw = {"size": 100, "mtime_ns": 12345, "comp": "LZW", "ovr": "нет", "skip": "сжатие LZW (пропуск)"}
    assert D._can_use_cached_scan(lzw, 100, 12345, False, False, set(), "a.tif")
    assert not D._can_use_cached_scan(lzw, 100, 12345, False, True, set(), "a.tif")
    msk = {"size": 100, "mtime_ns": 12345, "comp": "NONE", "ovr": "нет", "skip": "внешняя маска .msk"}
    assert D._can_use_cached_scan(msk, 100, 12345, False, False, {"a.tif.msk"}, "a.tif")
    assert not D._can_use_cached_scan(msk, 100, 12345, False, False, set(), "a.tif")


def test_partition_table_rows():
    items = [
        D.Item(path="a.tif", rel="a.tif", state="done"),
        D.Item(path="b.tif", rel="b.tif", state="work"),
        D.Item(path="c.tif", rel="c.tif", state="queue"),
        D.Item(path="d.tif", rel="d.tif", state="work"),
        D.Item(path="e.tif", rel="e.tif", state="skip"),
    ]
    pinned, body = D.partition_table_rows(items, False)
    assert pinned == []
    assert [i for i, _ in body] == [0, 1, 2, 3, 4]

    pinned, body = D.partition_table_rows(items, True)
    assert [(i, it.rel) for i, it in pinned] == [(1, "b.tif"), (3, "d.tif")]
    assert [(i, it.rel) for i, it in body] == [(0, "a.tif"), (2, "c.tif"), (4, "e.tif")]

    no_work = [D.Item(path="x.tif", rel="x.tif", state="queue"), D.Item(path="y.tif", rel="y.tif", state="done")]
    pinned, body = D.partition_table_rows(no_work, True)
    assert pinned == []
    assert [i for i, _ in body] == [0, 1]


def test_verify_photomod_cp1251_geokeys_normalized(tmp_path, monkeypatch):
    from PIL import Image
    from PIL.TiffImagePlugin import ImageFileDirectory_v2

    def make_photomod_tif(path, central_meridian=87.0):
        ascii_parts = (
            b"PHOTOMOD GeoReference|",
            b"Primary ref. system Generated geodetic|",
            b"\xc3\xd1\xca-2011, \xe7\xee\xed\xe0 15 (\xc3\xce\xd1\xd2 32453-2017) "
            b"84\xb0\xe2.\xe4.-90\xb0\xe2.\xe4. \xd1\xe5\xe2\xe5\xf0\xed\xee\xe5 \xef\xee\xeb\xf3\xf8\xe0\xf0\xe8\xe5|",
            b"EGM2008|",
        )
        geo_ascii = b"".join(ascii_parts)
        offs = []
        cur = 0
        for part in ascii_parts:
            offs.append((len(part), cur))
            cur += len(part)
        entries = [
            (1024, 0, 1, 1),
            (1025, 0, 1, 1),
            (1026, 34737, offs[0][0], offs[0][1]),
            (2048, 0, 1, 32767),
            (2049, 34737, offs[1][0], offs[1][1]),
            (2050, 0, 1, 32767),
            (2051, 0, 1, 8901),
            (2052, 0, 1, 9001),
            (2054, 0, 1, 9102),
            (2056, 0, 1, 1025),
            (2057, 34736, 1, 0),
            (2059, 34736, 1, 1),
            (2062, 34736, 7, 2),
            (3072, 0, 1, 32767),
            (3073, 34737, offs[2][0], offs[2][1]),
            (3074, 0, 1, 32767),
            (3075, 0, 1, 1),
            (3076, 0, 1, 9001),
            (3080, 34736, 1, 9),
            (3081, 34736, 1, 10),
            (3082, 34736, 1, 11),
            (3083, 34736, 1, 12),
            (3092, 34736, 1, 13),
            (4096, 0, 1, 32767),
            (4097, 34737, offs[3][0], offs[3][1]),
            (4099, 0, 1, 9001),
        ]
        geo_dir = [1, 1, 0, len(entries)]
        for e in entries:
            geo_dir.extend(e)
        geo_dbl = (
            6378136.5, 298.2564151,
            0.013, -0.092, -0.03, -0.00173800788, 0.0035589961, -0.00426299851, 0.0074,
            central_meridian, 0.0, 15500000.0, 0.0, 1.0,
        )
        ifd = ImageFileDirectory_v2()
        ifd[34735] = tuple(geo_dir)
        ifd[34736] = geo_dbl
        ifd[34737] = geo_ascii
        ifd[33550] = (1.0, 1.0, 0.0)
        ifd[33922] = (0.0, 0.0, 0.0, 500000.0, 6000000.0, 0.0)
        Image.fromarray(np.zeros((64, 64), dtype="uint8")).save(path, format="TIFF", tiffinfo=ifd)

    src = tmp_path / "pm.tif"
    make_photomod_tif(src, central_meridian=87.0)
    with pytest.raises(UnicodeDecodeError):
        rasterio.open(src).close()

    out = tmp_path / "out"
    it = scanned(src, rel="pm.tif")
    res = D.process_file(it, D.Opts(mode="folder", outdir=str(out)), threading.Event())
    assert res["status"] == "ok", res

    dst = out / "pm.tif"
    assert D._compare_crs_gdal(str(src), str(dst)) is True

    bad = tmp_path / "pm_bad_cm.tif"
    make_photomod_tif(bad, central_meridian=81.0)
    assert D._compare_crs_gdal(str(src), str(bad)) is False
    with pytest.raises(RuntimeError):
        D.verify(str(src), str(bad), D.Opts(verify_pixels=False), threading.Event(), False)

    # Запасной путь через нормализованные числовые GeoKeys
    monkeypatch.setattr(D, "_compare_crs_gdal", lambda a, b: None)
    D.verify(str(src), str(dst), D.Opts(verify_pixels=False), threading.Event(), False)
    with pytest.raises(RuntimeError):
        D.verify(str(src), str(bad), D.Opts(verify_pixels=False), threading.Event(), False)
