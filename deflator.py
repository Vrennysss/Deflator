#!/usr/bin/env python
"""
Deflator - пакетное lossless-сжатие GeoTIFF (Deflate) с GUI и многопоточностью.

Что делает для каждого файла:
  1. Читает параметры (сжатие, тайлинг, пирамиды, CRS...) и решает, нужно ли сжимать.
  2. Создаёт сжатую копию во ВРЕМЕННЫЙ файл рядом с оригиналом
     (структура блоков/тайлов, тип данных, NoData, привязка и ВНУТРЕННИЕ пирамиды сохраняются).
  3. Проверяет копию: метаданные, привязка, NoData, палитра, пирамиды и (по умолчанию)
     побитовое совпадение всех пикселей с оригиналом.
  4. Только после успешной проверки атомарно подменяет оригинал (или кладёт результат в другую папку).

Зависимости:  pip install rasterio numpy      (GDAL уже внутри rasterio)
"""
from __future__ import annotations

import math
import hashlib
import json
import os
import queue
import shutil
import struct
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import traceback
import zlib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as cf_wait
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk

try:
    import numpy as np
    import rasterio
    from rasterio.enums import MaskFlags
    from rasterio.io import DatasetReader
    from rasterio.shutil import copy as rio_copy
    from rasterio.windows import Window
except ImportError as _e:  # pragma: no cover
    _r = tk.Tk()
    _r.withdraw()
    messagebox.showerror(
        "Deflator",
        f"Не установлены зависимости ({_e}).\n\nВыполните в терминале:\n\npip install rasterio numpy",
    )
    raise SystemExit(1)


class _SafeReader(DatasetReader):
    """Reader, терпимый к CRS/GCP-строкам не в UTF-8 (кириллица CP1251 в GeoTIFF-ключах): такой CRS читается как None."""

    _crs_undecodable = False
    _gcps_undecodable = False

    def read_crs(self):
        self._crs_undecodable = False
        try:
            return super().read_crs()
        except UnicodeDecodeError:
            self._crs_undecodable = True
            return None

    def read_gcps(self):
        self._gcps_undecodable = False
        try:
            return super().read_gcps()
        except UnicodeDecodeError:
            self._gcps_undecodable = True
            return [], None


def _open(path, **kwargs):
    """rasterio.open с запасным вариантом для файлов, чей CRS не декодируется как UTF-8."""
    try:
        return rasterio.open(path, **kwargs)
    except UnicodeDecodeError:
        with rasterio.Env():
            return _SafeReader(path, **kwargs)

__version__ = "0.2.1"
TMP_SUFFIX = ".deflator.tmp"
RECOMPRESSIBLE = {"LZW", "PACKBITS"}  # lossless-форматы, которые можно перегнать в Deflate (опция)
INT_DTYPES = {"uint8", "int8", "uint16", "int16", "uint32", "int32", "uint64", "int64"}
FLOAT_DTYPES = {"float32", "float64"}


# --------------------------------------------------------------------------- модель

@dataclass
class Opts:
    mode: str = "replace"            # replace = заменить оригиналы; folder = сохранить в другую папку
    outdir: str = ""
    backup: bool = False             # при replace оставить оригинал как *.bak
    keep_mtime: bool = True          # сохранить дату изменения оригинала
    zlevel: int = 6                  # уровень Deflate 1..9
    predictor_auto: bool = True      # 2 для целых, 3 для float
    comp_threads: int = 1            # потоков сжатия внутри одного файла (NUM_THREADS)
    verify_pixels: bool = True       # побитовое сравнение пикселей
    recompress_lossless: bool = False
    skip_if_not_smaller: bool = True
    cache_mb: int = 128
    win_on: bool = False             # работать только в интервале часов
    win_start: int = 22
    win_end: int = 7


@dataclass
class Item:
    path: str
    rel: str                         # относительный путь для режима «в другую папку»
    size: int = 0
    mtime_ns: int = 0
    comp: str = "?"
    ovr: str = "?"
    skip_reason: str | None = None
    scanned: bool = False
    state: str = "scan"             # scan | queue | work | done | skip | error
    new_size: int = 0
    msg: str = ""
    sel: bool = False
    phase: str = ""                  # prep | copy | verify (пока файл в работе)
    prog: float = 0.0                # 0..1 - прогресс файла целиком (сжатие + проверка)


class Cancelled(Exception):
    pass


def fmt_dur(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{max(sec, 1)} с"
    if sec < 3600:
        return f"{sec // 60} мин {sec % 60:02d} с" if sec < 600 else f"{sec // 60} мин"
    return f"{sec // 3600} ч {sec % 3600 // 60:02d} мин"


def fmt_size(n: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(n) < 1024 or unit == "ТБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024


def in_window(hour: int, start: int, end: int) -> bool:
    """True, если час попадает в окно [start, end); start == end — круглосуточно."""
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


# --------------------------------------------------------------------------- тест скорости диска

def bench_disk(src_paths: list[str], dst_dir: str, budget_mb: int = 192, max_sec: float = 3.0) -> dict:
    """Замер чтения реальных файлов источника и записи рядом с результатом. {'read': МБ/с, 'write': МБ/с}."""
    res = {"read": 0.0, "write": 0.0}
    chunk = 4 << 20
    try:  # чтение: первые файлы списка, до budget_mb или max_sec
        total = 0
        t0 = time.perf_counter()
        for p in src_paths:
            if total >= budget_mb << 20 or time.perf_counter() - t0 > max_sec:
                break
            try:
                with open(p, "rb") as f:
                    while total < budget_mb << 20:
                        buf = f.read(chunk)
                        if not buf:
                            break
                        total += len(buf)
                        if time.perf_counter() - t0 > max_sec:
                            break
            except OSError:
                continue
        dt = time.perf_counter() - t0
        if total and dt > 0:
            res["read"] = total / dt / (1 << 20)
    except OSError:
        pass
    try:  # запись: временный файл там, куда пойдут результаты
        data = os.urandom(chunk)
        tmp = os.path.join(dst_dir, ".deflator_bench.tmp")
        total = 0
        t0 = time.perf_counter()
        with open(tmp, "wb") as f:
            while total < (budget_mb // 2) << 20 and time.perf_counter() - t0 < max_sec:
                f.write(data)
                total += len(data)
            f.flush()
            os.fsync(f.fileno())
        dt = time.perf_counter() - t0
        if dt > 0:
            res["write"] = total / dt / (1 << 20)
        _remove(tmp)
    except OSError:
        pass
    return res


def suggest_workers(read_mbs: float, write_mbs: float, cpu: int) -> int:
    """Сколько файлов жать параллельно: медленный диск — узкое место, быстрый — упор в CPU."""
    if read_mbs <= 0:
        return max(1, min(4, cpu // 2))      # не измерили — разумное умолчание
    if read_mbs < 80:                        # сетевой диск / медленная шина
        w = 1 if cpu <= 2 else 2
    elif read_mbs < 200:                     # HDD
        w = max(2, min(4, cpu // 4))
    elif read_mbs < 500:                     # SATA SSD
        w = max(2, min(8, cpu // 2))
    else:                                    # NVMe и быстрее
        w = max(4, min(16, cpu))
    if 0 < write_mbs < 100:
        w = min(w, 2)
    return max(1, w)


def free_ram_mb() -> float:
    """Доступная физическая память в МБ (0, если определить не удалось)."""
    try:
        import psutil
        return psutil.virtual_memory().available / (1 << 20)
    except ImportError:
        pass
    try:
        import ctypes

        class _M(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
                        ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                        ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                        ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                        ("ullAvailExtendedVirtual", ctypes.c_uint64)]
        m = _M()
        m.dwLength = ctypes.sizeof(_M)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return m.ullAvailPhys / (1 << 20)
    except Exception:  # noqa: BLE001
        return 0.0


def mem_per_worker_mb(todo, opts: Opts) -> float:
    """Грубая оценка пиковой памяти на один файл: буферы окон (x3) + пирамида 1:2 (x2) + кэш GDAL."""
    worst = 0.0
    for it in todo:
        raw_mb = it.size / (1 << 20) * (4 if it.comp not in ("NONE", "?") else 1)
        win_mb = min(32.0, max(1.0, raw_mb))
        ovr_mb = raw_mb / 4 * 2 if it.ovr.startswith("внутр.") else 0.0
        worst = max(worst, 3 * win_mb + ovr_mb)
    return worst + int(opts.cache_mb)


def flash_window(root) -> None:
    """Мигание кнопки окна на панели задач (уведомление, если окно свёрнуто или не в фокусе)."""
    try:
        import ctypes

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p), ("dwFlags", ctypes.c_uint),
                        ("uCount", ctypes.c_uint), ("dwTimeout", ctypes.c_uint)]
        try:
            hwnd = int(root.wm_frame(), 16)
        except Exception:  # noqa: BLE001
            hwnd = root.winfo_id()
        info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x3 | 0xC, 5, 0)  # FLASHW_ALL | FLASHW_TIMERNOFG
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- анализ файла

UTF8_MSG = "метаданные не в UTF-8 (вероятно, кириллица в CP1251 в тегах файла)"


def _try_utf8(fn, default):
    """Читает метаданные; если GDAL отдал байты не в UTF-8 — возвращает запасное значение."""
    try:
        return fn()
    except UnicodeDecodeError:
        return default


_SCAN_BUF = 128 << 10   # 128 КБ: один запрос по SMB/HDD обычно покрывает IFD0 и соседние уровни пирамид
_SIDECAR_EXTS = (".ovr", ".rrd", ".msk")
_TIFF_COMP_NAMES = {
    1: "NONE", 2: "CCITTRLE", 3: "CCITTFAX3", 4: "CCITTFAX4",
    5: "LZW", 6: "OJPEG", 7: "JPEG", 8: "DEFLATE",
    32773: "PACKBITS", 32946: "DEFLATE", 34661: "JBIG", 34712: "JP2000",
    34887: "LERC", 34925: "LZMA", 50000: "ZSTD", 50001: "WEBP", 50002: "JXL",
}


def _is_network_path(path: str) -> bool:
    """True для UNC-путей (\\\\server\\share) и сетевых дисков Windows (DRIVE_REMOTE)."""
    if not path:
        return False
    if path.startswith("\\\\") or path.startswith("//"):
        return True
    drive = os.path.splitdrive(path)[0]
    if not drive:
        return False
    try:
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4
    except Exception:  # noqa: BLE001
        return False


def _scan_workers_for(paths: list[str]) -> int:
    """Подбор потоков сканирования: на SMB/NAS+HDD 4 потока скрывают RTT без лишнего дёрганья головок."""
    cpu = os.cpu_count() or 2
    if any(_is_network_path(p) for p in paths[:8]):
        return min(4, max(2, cpu))
    return min(8, max(2, cpu))


def _scan_dir_info(dir_path: str) -> tuple[set[str], dict[str, tuple[int, int]]]:
    """Один вызов os.scandir: возвращает (имена sidecar .ovr/.rrd/.msk в нижнем регистре, {имя_lc: (size, mtime_ns)})."""
    siblings: set[str] = set()
    stats: dict[str, tuple[int, int]] = {}
    try:
        with os.scandir(dir_path) as it:
            for e in it:
                name_lc = e.name.lower()
                if name_lc.endswith(_SIDECAR_EXTS):
                    siblings.add(name_lc)
                elif name_lc.endswith((".tif", ".tiff")):
                    try:
                        if e.is_file(follow_symlinks=False):
                            st = e.stat(follow_symlinks=False)
                            stats[name_lc] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        pass
    except OSError:
        pass
    return siblings, stats


class _BufReader:
    """Минимальный буферизованный читатель поверх файлового дескриптора для быстрого разбора IFD."""

    __slots__ = ("f", "off", "data")

    def __init__(self, f):
        self.f = f
        self.off = 0
        self.data = b""

    def in_buf(self, pos: int, n: int) -> bool:
        return pos >= self.off and pos + n <= self.off + len(self.data)

    def read_at(self, pos: int, n: int) -> bytes:
        if pos < 0 or n <= 0:
            return b""
        if self.in_buf(pos, n):
            rel = pos - self.off
            return self.data[rel:rel + n]
        self.f.seek(pos)
        buf = self.f.read(max(n, _SCAN_BUF))
        self.off = pos
        self.data = buf
        return buf[:n]


def _open_tiff_header(br: _BufReader) -> tuple[str, bool, int] | None:
    """Читает заголовок TIFF/BigTIFF; возвращает (byte_order, is_big, first_ifd_off) или None."""
    hdr = br.read_at(0, 16)
    if len(hdr) < 8 or hdr[:2] not in (b"II", b"MM"):
        return None
    bo = "<" if hdr[:2] == b"II" else ">"
    magic = struct.unpack(bo + "H", hdr[2:4])[0]
    if magic == 42:
        return bo, False, struct.unpack(bo + "I", hdr[4:8])[0]
    if magic == 43:
        if len(hdr) < 16:
            return None
        off_sz, zero = struct.unpack(bo + "HH", hdr[4:8])
        if off_sz != 8 or zero != 0:
            return None
        return bo, True, struct.unpack(bo + "Q", hdr[8:16])[0]
    return None


def _read_ifd_header(
    br: _BufReader, ifd_off: int, bo: str, big: bool, want_tags: set[int]
) -> tuple[dict, int] | None:
    """Читает записи IFD (без массивов TileOffsets/TileByteCounts) и смещение следующего IFD."""
    if big:
        cnt_fmt, cnt_sz, ent_sz, next_fmt, next_sz = "Q", 8, 20, "Q", 8
    else:
        cnt_fmt, cnt_sz, ent_sz, next_fmt, next_sz = "H", 2, 12, "I", 4
    raw_n = br.read_at(ifd_off, cnt_sz)
    if len(raw_n) < cnt_sz:
        return None
    n = struct.unpack(bo + cnt_fmt, raw_n)[0]
    if n > 4096:
        return None
    need = n * ent_sz + next_sz
    buf = br.read_at(ifd_off + cnt_sz, need)
    if len(buf) < need:
        return None
    tags: dict = {}
    hdr_fmt = bo + ("HHQ" if big else "HHI")
    val_delta = 12 if big else 8
    for i in range(n):
        off = i * ent_sz
        tag, typ, cnt = struct.unpack_from(hdr_fmt, buf, off)
        if tag not in want_tags:
            continue
        vo = off + val_delta
        if cnt == 1 and typ == 1:
            tags[tag] = buf[vo]
        elif cnt == 1 and typ == 3:
            tags[tag] = struct.unpack_from(bo + "H", buf, vo)[0]
        elif cnt == 1 and typ == 4:
            tags[tag] = struct.unpack_from(bo + "I", buf, vo)[0]
        elif big and cnt == 1 and typ == 16:
            tags[tag] = struct.unpack_from(bo + "Q", buf, vo)[0]
        else:
            tags[tag] = ("other", typ, cnt)
    next_off = struct.unpack_from(bo + next_fmt, buf, n * ent_sz)[0]
    return tags, next_off


def _count_ovr_ifds(path: str) -> int | None:
    """Считает уровни пирамид во внешнем .ovr (TIFF/BigTIFF), пропуская маски."""
    try:
        with open(path, "rb") as f:
            br = _BufReader(f)
            hdr = _open_tiff_header(br)
            if hdr is None:
                return None
            bo, big, cur = hdr
            count = 0
            seen: set[int] = set()
            while cur and cur not in seen and len(seen) < 64:
                seen.add(cur)
                ifd = _read_ifd_header(br, cur, bo, big, {254})
                if ifd is None:
                    return None
                tags, cur = ifd
                sub = tags.get(254, 0)
                if not isinstance(sub, int) or (sub & 4) == 0:
                    count += 1
            return count
    except (OSError, struct.error):
        return None


def _fast_scan_tiff(
    path: str, opts: Opts, has_msk: bool, has_ovr: bool, has_rrd: bool
) -> tuple[str, str, str | None] | None:
    """Быстрый разбор заголовков TIFF/BigTIFF без GDAL. None — нужен фолбэк в _scan_file_gdal."""
    with open(path, "rb") as f:
        br = _BufReader(f)
        hdr = _open_tiff_header(br)
        if hdr is None:
            return None
        bo, big, first_off = hdr
        if not first_off:
            return None
        ifd0_res = _read_ifd_header(br, first_off, bo, big, {254, 256, 257, 259, 277, 330})
        if ifd0_res is None:
            return None
        ifd0, next_off = ifd0_res
        if 330 in ifd0:  # SubIFDs — редкий случай, передаём в GDAL
            return None
        w, h = ifd0.get(256), ifd0.get(257)
        if not (isinstance(w, int) and w > 0 and isinstance(h, int) and h > 0):
            return None
        comp_code = ifd0.get(259, 1)
        if not isinstance(comp_code, int) or comp_code not in _TIFF_COMP_NAMES:
            return None
        samples = ifd0.get(277, 1)
        if not isinstance(samples, int):
            return None
        comp = _TIFF_COMP_NAMES[comp_code]

        early_skip: str | None = None
        if samples == 0:
            early_skip = "нет каналов"
        elif has_msk:
            early_skip = "внешняя маска .msk"
        elif comp == "DEFLATE":
            early_skip = "уже Deflate"
        elif comp != "NONE" and not (opts.recompress_lossless and comp in RECOMPRESSIBLE):
            early_skip = f"сжатие {comp} (пропуск)"

        if early_skip is not None:
            if has_ovr or has_rrd:
                ovr = "внешние"
            elif not next_off:
                ovr = "нет"
            else:
                # Для уже отсеянных файлов читаем IFD1..N только из текущего RAM-буфера (0 лишних seek на HDD/NAS)
                int_ovrs = 0
                seen = {first_off}
                cur = next_off
                in_ram = True
                cnt_sz = 8 if big else 2
                ent_sz = 20 if big else 12
                next_sz = 8 if big else 4
                while cur and cur not in seen and len(seen) < 128:
                    if not br.in_buf(cur, cnt_sz):
                        in_ram = False
                        break
                    raw_n = br.read_at(cur, cnt_sz)
                    n_ent = struct.unpack(bo + ("Q" if big else "H"), raw_n)[0]
                    if n_ent > 4096 or not br.in_buf(cur + cnt_sz, n_ent * ent_sz + next_sz):
                        in_ram = False
                        break
                    seen.add(cur)
                    ifd = _read_ifd_header(br, cur, bo, big, {254})
                    if ifd is None:
                        in_ram = False
                        break
                    tags, cur = ifd
                    sub = tags.get(254, 0)
                    if isinstance(sub, int) and (sub & 4) == 0 and (sub & 1):
                        int_ovrs += 1
                if not in_ram:
                    ovr = "внутр."
                elif int_ovrs:
                    ovr = f"внутр. ({int_ovrs})"
                else:
                    ovr = "нет"
            return comp, ovr, early_skip

        if has_rrd:
            return None

        int_ovrs = 0
        seen = {first_off}
        cur = next_off
        while cur and cur not in seen and len(seen) < 128:
            seen.add(cur)
            ifd = _read_ifd_header(br, cur, bo, big, {254})
            if ifd is None:
                return None
            tags, cur = ifd
            sub = tags.get(254, 0)
            if not isinstance(sub, int):
                sub = 0
            if sub & 4:  # внутренняя маска (FILETYPE_MASK / с пирамидой)
                continue
            if sub & 1:  # пирамида (FILETYPE_REDUCEDIMAGE)
                int_ovrs += 1
            elif (sub & 5) == 0:
                ovr = f"внутр. ({int_ovrs})" if int_ovrs else "нет"
                return comp, ovr, "многостраничный TIFF (subdatasets)"

        if has_ovr:
            n_ext = _count_ovr_ifds(path + ".ovr")
            if n_ext is None:
                return None
            ovr = f"внешние ({n_ext})"
        elif int_ovrs:
            ovr = f"внутр. ({int_ovrs})"
        else:
            ovr = "нет"
        return comp, ovr, None


def _scan_file_gdal(item: Item, opts: Opts, has_msk: bool, has_ovr: bool, has_rrd: bool) -> None:
    """Полное открытие через GDAL (резервный путь для нестандартных TIFF и не-TIFF)."""
    env_kw = {} if (has_ovr or has_rrd or has_msk) else {"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR"}
    with rasterio.Env(**env_kw):
        with _open(item.path) as src:
            if src.driver != "GTiff":
                item.skip_reason = f"не GTiff ({src.driver})"
                return
            ims = _try_utf8(lambda: src.tags(ns="IMAGE_STRUCTURE"), {})
            item.comp = (ims.get("COMPRESSION") or "NONE").upper()
            ovs = src.overviews(1) if src.count else []
            files_lc = [f.lower() for f in src.files]
            ext = has_ovr or has_rrd or any(f.endswith((".ovr", ".rrd")) for f in files_lc)
            if ext:
                item.ovr = f"внешние ({len(ovs)})"
            elif ovs:
                item.ovr = f"внутр. ({len(ovs)})"
            else:
                item.ovr = "нет"
            if src.count == 0:
                item.skip_reason = "нет каналов"
            elif _try_utf8(lambda: src.subdatasets, []):
                item.skip_reason = "многостраничный TIFF (subdatasets)"
            elif has_msk or any(f.endswith(".msk") for f in files_lc):
                item.skip_reason = "внешняя маска .msk"
            elif item.comp == "DEFLATE":
                item.skip_reason = "уже Deflate"
            elif item.comp != "NONE" and not (opts.recompress_lossless and item.comp in RECOMPRESSIBLE):
                item.skip_reason = f"сжатие {item.comp} (пропуск)"


def _can_use_cached_scan(
    cached: dict,
    live_size: int,
    live_mtime_ns: int,
    saved_recomp: bool,
    cur_recomp: bool,
    siblings: set[str],
    base_lc: str,
) -> bool:
    """Проверяет, актуален ли сохранённый результат сканирования из deflator_config.json."""
    comp = cached.get("comp")
    if not comp or comp == "?":
        return False
    if cached.get("size") != live_size:
        return False
    mtime_ns = cached.get("mtime_ns", 0)
    if not mtime_ns or mtime_ns != live_mtime_ns:
        return False
    if comp in RECOMPRESSIBLE and saved_recomp != cur_recomp:
        return False
    has_msk = (base_lc + ".msk") in siblings
    skip = cached.get("skip")
    if has_msk != (skip == "внешняя маска .msk"):
        return False
    has_ext = (base_lc + ".ovr") in siblings or (base_lc + ".rrd") in siblings
    if has_ext != str(cached.get("ovr", "")).startswith("внешние"):
        return False
    return True


def scan_file(
    item: Item,
    opts: Opts,
    siblings: set[str] | None = None,
    size: int | None = None,
    mtime_ns: int | None = None,
) -> None:
    """Заполняет item.size / item.mtime_ns / item.comp / item.ovr / item.skip_reason."""
    try:
        if size is None or mtime_ns is None:
            st = os.stat(item.path)
            size = st.st_size
            mtime_ns = st.st_mtime_ns
        item.size = size
        item.mtime_ns = mtime_ns
        if siblings is not None:
            base_lc = os.path.basename(item.path).lower()
            has_msk = (base_lc + ".msk") in siblings
            has_ovr = (base_lc + ".ovr") in siblings
            has_rrd = (base_lc + ".rrd") in siblings
        else:
            has_msk = os.path.exists(item.path + ".msk")
            has_ovr = os.path.exists(item.path + ".ovr")
            has_rrd = os.path.exists(item.path + ".rrd")
        fast = _fast_scan_tiff(item.path, opts, has_msk, has_ovr, has_rrd)
        if fast is not None:
            item.comp, item.ovr, item.skip_reason = fast
            return
        _scan_file_gdal(item, opts, has_msk, has_ovr, has_rrd)
    except UnicodeDecodeError:
        item.skip_reason = UTF8_MSG
    except Exception as e:  # noqa: BLE001
        item.skip_reason = f"ошибка чтения: {e}"
    finally:
        item.scanned = True


# --------------------------------------------------------------------------- конвертация

def _creation_options(src, opts: Opts, has_ext_ovr: bool) -> dict:
    ims = _try_utf8(lambda: src.tags(ns="IMAGE_STRUCTURE"), {})
    h_block, w_block = src.block_shapes[0]
    prof = _try_utf8(lambda: src.profile, None)     # profile внутри читает теги — тоже может упасть
    tiled = bool(prof.get("tiled")) if prof is not None else (w_block != src.width)
    dtype = src.dtypes[0]
    nbits = ims.get("NBITS")
    odd_bits = bool(nbits) and int(nbits) != np.dtype(dtype).itemsize * 8

    kw = {
        "driver": "GTiff",
        "compress": "DEFLATE",
        "zlevel": str(opts.zlevel),
        "bigtiff": "IF_SAFER",
        "interleave": (ims.get("INTERLEAVE") or "PIXEL").upper(),
    }
    if tiled:
        kw.update(tiled="YES", blockxsize=str(w_block), blockysize=str(h_block))
    else:
        kw.update(tiled="NO", blockysize=str(h_block))
    if odd_bits:
        kw["nbits"] = nbits

    if opts.predictor_auto and not odd_bits:
        if dtype in INT_DTYPES:
            kw["predictor"] = "2"
        elif dtype in FLOAT_DTYPES:
            kw["predictor"] = "3"
    if opts.comp_threads > 1:
        kw["num_threads"] = str(opts.comp_threads)

    has_int_ovr = bool(src.overviews(1)) and not has_ext_ovr
    if has_int_ovr:
        kw["copy_src_overviews"] = "YES"
    return kw


def _same_float(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    return a == b


_UTF8_ERR = object()
_RAW_TEXT_TAGS = {270, 305, 306, 315, 33432, 42112}
_TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 16: 8, 17: 8, 18: 8}


def _read_raw_tiff_tags(path: str, want: set[int]) -> dict[int, tuple[str, int, int, bytes]]:
    """Читает сырые значения указанных тегов из IFD0 (TIFF 42 и BigTIFF 43, II/MM)."""
    try:
        with open(path, "rb") as f:
            hdr = f.read(8)
            if len(hdr) < 8 or hdr[:2] not in (b"II", b"MM"):
                return {}
            bo = "<" if hdr[:2] == b"II" else ">"
            magic = struct.unpack(bo + "H", hdr[2:4])[0]
            if magic not in (42, 43):
                return {}
            big = magic == 43
            if big:
                off_sz, zero = struct.unpack(bo + "HH", hdr[4:8])
                if off_sz != 8 or zero != 0:
                    return {}
                hdr2 = f.read(8)
                if len(hdr2) < 8:
                    return {}
                ifd_off = struct.unpack(bo + "Q", hdr2)[0]
            else:
                ifd_off = struct.unpack(bo + "I", hdr[4:8])[0]
            f.seek(ifd_off)
            cnt_raw = f.read(8 if big else 2)
            if len(cnt_raw) < (8 if big else 2):
                return {}
            n = struct.unpack(bo + ("Q" if big else "H"), cnt_raw)[0]
            ent_sz = 20 if big else 12
            inline_max = 8 if big else 4
            out: dict[int, tuple[str, int, int, bytes]] = {}
            for _ in range(n):
                ent = f.read(ent_sz)
                if len(ent) < ent_sz:
                    break
                tag, typ, cnt = struct.unpack(bo + ("HHQ" if big else "HHI"), ent[:12 if big else 8])
                if tag not in want:
                    continue
                nbytes = cnt * _TIFF_TYPE_SIZES.get(typ, 0)
                if not (0 <= nbytes <= (16 << 20)):
                    continue
                val_raw = ent[12:20] if big else ent[8:12]
                if nbytes <= inline_max:
                    data = val_raw[:nbytes]
                else:
                    off = struct.unpack(bo + ("Q" if big else "I"), val_raw)[0]
                    pos = f.tell()
                    f.seek(off)
                    data = f.read(nbytes)
                    f.seek(pos)
                    if len(data) != nbytes:
                        continue
                out[tag] = (bo, typ, cnt, data)
            return out
    except (OSError, struct.error, ValueError):
        return {}


def _read_numeric_geokeys(path: str) -> dict[int, int | tuple[float, ...]]:
    """Читает числовые GeoKeys (теги 34735 и 34736); ASCII-цитаты (34737) опускаются."""
    try:
        tags = _read_raw_tiff_tags(path, {34735, 34736})
        if 34735 not in tags:
            return {}
        bo, typ, cnt, raw = tags[34735]
        if typ != 3 or len(raw) < 8 or len(raw) != cnt * 2:
            return {}
        vals = struct.unpack(f"{bo}{cnt}H", raw)
        nkeys = vals[3]
        if len(vals) < 4 + 4 * nkeys:
            return {}
        dbls: tuple[float, ...] = ()
        if 34736 in tags:
            dbo, dtyp, dcnt, draw = tags[34736]
            if dtyp == 12 and len(draw) == dcnt * 8:
                dbls = struct.unpack(f"{dbo}{dcnt}d", draw)
        res: dict[int, int | tuple[float, ...]] = {}
        for k in range(nkeys):
            kid, loc, kcnt, off = vals[4 + 4 * k:8 + 4 * k]
            if loc == 0:
                res[kid] = off
            elif loc == 34736:
                res[kid] = dbls[off:off + kcnt]
        return res
    except (struct.error, ValueError):
        return {}


_GDAL_LIB_LOCK = threading.Lock()
_GDAL_LIB_INIT = False
_GDAL_LIB = None


def _find_gdal_dll() -> str | None:
    import ctypes
    import glob
    import sys

    dirs: list[str] = []
    if getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            dirs += [meipass, os.path.join(meipass, "rasterio.libs"), os.path.join(meipass, "rasterio")]
    rdir = os.path.dirname(rasterio.__file__)
    dirs += [
        os.path.join(os.path.dirname(rdir), "rasterio.libs"),
        rdir,
        os.path.join(rdir, ".libs"),
        os.path.join(rdir, ".dylibs"),
    ]
    if os.name == "nt":
        patterns = ("*gdal*.dll",)
    elif sys.platform == "darwin":
        patterns = ("libgdal*.dylib",)
    else:
        patterns = ("libgdal*.so*",)
    seen: set[str] = set()
    for d in dirs:
        if not d or d in seen or not os.path.isdir(d):
            continue
        seen.add(d)
        for pat in patterns:
            for cand in sorted(glob.glob(os.path.join(d, pat))):
                if os.path.isfile(cand):
                    return cand
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.K32EnumProcessModules.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
            k32.K32EnumProcessModules.restype = ctypes.c_int
            k32.K32GetModuleFileNameExW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32]
            k32.K32GetModuleFileNameExW.restype = ctypes.c_uint32
            hproc = k32.GetCurrentProcess()
            mods = (ctypes.c_void_p * 1024)()
            needed = ctypes.c_uint32(0)
            if k32.K32EnumProcessModules(hproc, mods, ctypes.sizeof(mods), ctypes.byref(needed)):
                nmods = min(len(mods), needed.value // ctypes.sizeof(ctypes.c_void_p))
                buf = ctypes.create_unicode_buffer(1024)
                for i in range(nmods):
                    hm = mods[i]
                    if not hm:
                        continue
                    if k32.K32GetModuleFileNameExW(hproc, hm, buf, len(buf)):
                        name = buf.value
                        base = os.path.basename(name).lower()
                        if "gdal" in base and base.endswith(".dll") and os.path.isfile(name):
                            return name
        except (OSError, AttributeError, ValueError):
            pass
    return None


def _get_gdal_lib():
    global _GDAL_LIB_INIT, _GDAL_LIB
    if _GDAL_LIB_INIT:
        return _GDAL_LIB
    with _GDAL_LIB_LOCK:
        if _GDAL_LIB_INIT:
            return _GDAL_LIB
        try:
            import ctypes

            dll = _find_gdal_dll()
            if dll:
                lib = ctypes.CDLL(dll)
                lib.GDALAllRegister.argtypes = []
                lib.GDALAllRegister.restype = None
                lib.GDALOpen.argtypes = [ctypes.c_char_p, ctypes.c_int]
                lib.GDALOpen.restype = ctypes.c_void_p
                lib.GDALClose.argtypes = [ctypes.c_void_p]
                lib.GDALClose.restype = None
                lib.GDALGetSpatialRef.argtypes = [ctypes.c_void_p]
                lib.GDALGetSpatialRef.restype = ctypes.c_void_p
                lib.OSRIsSame.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                lib.OSRIsSame.restype = ctypes.c_int
                lib.GDALAllRegister()
                _GDAL_LIB = lib
        except (OSError, AttributeError, ValueError):
            _GDAL_LIB = None
        _GDAL_LIB_INIT = True
        return _GDAL_LIB


def _compare_crs_gdal(src_path: str, dst_path: str) -> bool | None:
    """Сравнивает CRS двух файлов напрямую через GDAL OSRIsSame (устойчиво к CP1251 в GeoAsciiParamsTag)."""
    lib = _get_gdal_lib()
    if lib is None:
        return None
    enc = (lambda p: p.encode("utf-8")) if os.name == "nt" else os.fsencode
    h1 = h2 = None
    try:
        with rasterio.Env():
            h1 = lib.GDALOpen(enc(src_path), 0)
            h2 = lib.GDALOpen(enc(dst_path), 0)
            if not h1 or not h2:
                return None
            s1 = lib.GDALGetSpatialRef(h1)
            s2 = lib.GDALGetSpatialRef(h2)
            if not s1 or not s2:
                return (not s1) and (not s2)
            return bool(lib.OSRIsSame(s1, s2))
    except (OSError, UnicodeEncodeError, ValueError):
        return None
    finally:
        if h1:
            lib.GDALClose(h1)
        if h2:
            lib.GDALClose(h2)


def _normalize_geokeys(gk: dict) -> dict:
    """Нормализует канонические эквиваленты GeoKeys, которые GDAL переписывает при CreateCopy."""
    out = dict(gk)
    if out.get(2051) == 8901:  # Greenwich -> PrimeMeridianLong = 0.0
        out.pop(2051, None)
        out.setdefault(2061, (0.0,))
    if out.get(2052) == 9001:  # дефолтный GeogLinearUnits = Meter
        out.pop(2052, None)
    if out.get(4096) == 32767 and 4098 not in out:  # пустая заглушка вертикальной СК без VerticalDatum
        out.pop(4096, None)
        out.pop(4099, None)
    return out


def _same_geokeys(a: dict, b: dict) -> bool:
    a, b = _normalize_geokeys(a), _normalize_geokeys(b)
    if set(a) != set(b):
        return False
    for k, va in a.items():
        vb = b[k]
        if isinstance(va, tuple) and isinstance(vb, tuple):
            if len(va) != len(vb) or not all(
                (math.isnan(x) and math.isnan(y)) or math.isclose(x, y, rel_tol=1e-12, abs_tol=1e-12)
                for x, y in zip(va, vb)
            ):
                return False
        elif va != vb:
            return False
    return True


def _compare_meta(s, d, check_overviews: bool) -> list[str]:
    diffs: list[str] = []

    def chk(name, a, b):
        if a != b:
            diffs.append(f"{name}: {a!r} != {b!r}")

    chk("ширина", s.width, d.width)
    chk("высота", s.height, d.height)
    chk("каналов", s.count, d.count)
    chk("типы данных", s.dtypes, d.dtypes)

    s_crs, d_crs = s.crs, d.crs
    s_bad_crs = getattr(s, "_crs_undecodable", False)
    d_bad_crs = getattr(d, "_crs_undecodable", False)
    if s_bad_crs or d_bad_crs:
        gdal_same = _compare_crs_gdal(s.name, d.name)
        if gdal_same is False:
            diffs.append("CRS: параметры не совпадают")
        elif gdal_same is None:
            if s_bad_crs != d_bad_crs:
                diffs.append("CRS: нечитаемый UTF-8 только в одном из файлов")
            elif not _same_geokeys(_read_numeric_geokeys(s.name), _read_numeric_geokeys(d.name)):
                diffs.append("CRS (GeoKeys): параметры не совпадают")
    else:
        chk("CRS", s_crs, d_crs)

    if not all(math.isclose(x, y, rel_tol=1e-12, abs_tol=1e-12) for x, y in zip(tuple(s.transform), tuple(d.transform))):
        diffs.append(f"геопривязка: {s.transform} != {d.transform}")

    s_gcps, d_gcps = s.gcps[0], d.gcps[0]
    s_bad_gcps = getattr(s, "_gcps_undecodable", False)
    d_bad_gcps = getattr(d, "_gcps_undecodable", False)
    if s_bad_gcps != d_bad_gcps:
        diffs.append("GCP: нечитаемый UTF-8 только в одном из файлов")
    elif len(s_gcps) != len(d_gcps):
        diffs.append("число GCP")

    if not all(_same_float(a, b) for a, b in zip(s.nodatavals, d.nodatavals)):
        diffs.append(f"NoData: {s.nodatavals} != {d.nodatavals}")
    chk("colorinterp", s.colorinterp, d.colorinterp)
    chk("описания каналов", _try_utf8(lambda: s.descriptions, _UTF8_ERR), _try_utf8(lambda: d.descriptions, _UTF8_ERR))
    chk("единицы", _try_utf8(lambda: s.units, _UTF8_ERR), _try_utf8(lambda: d.units, _UTF8_ERR))
    chk("scale", s.scales, d.scales)
    chk("offset", s.offsets, d.offsets)
    chk("флаги масок", s.mask_flag_enums, d.mask_flag_enums)

    ns_s = _try_utf8(lambda: set(s.tag_namespaces()), _UTF8_ERR)
    ns_d = _try_utf8(lambda: set(d.tag_namespaces()), _UTF8_ERR)
    if ns_s is _UTF8_ERR or ns_d is _UTF8_ERR:
        if ns_s is not ns_d:
            diffs.append("пространства тегов: нечитаемый UTF-8 только в одном из файлов")
        namespaces = set()
    else:
        namespaces = (ns_s | ns_d) - {"IMAGE_STRUCTURE", "DERIVED_SUBDATASETS", "SUBDATASETS"}

    st, dt = _try_utf8(s.tags, _UTF8_ERR), _try_utf8(d.tags, _UTF8_ERR)
    if st is _UTF8_ERR and dt is _UTF8_ERR:
        raw_s = {k: v[3] for k, v in _read_raw_tiff_tags(s.name, _RAW_TEXT_TAGS).items()}
        raw_d = {k: v[3] for k, v in _read_raw_tiff_tags(d.name, _RAW_TEXT_TAGS).items()}
        if raw_s != raw_d:
            diffs.append("метаданные (сырые TIFF-теги): не совпадают")
    else:
        chk("метаданные", st, dt)

    for ns in sorted(namespaces):
        chk(f"метаданные [{ns}]", _try_utf8(lambda: s.tags(ns=ns), _UTF8_ERR), _try_utf8(lambda: d.tags(ns=ns), _UTF8_ERR))
    for i in range(1, s.count + 1):
        chk(f"теги канала {i}", _try_utf8(lambda: s.tags(i), _UTF8_ERR), _try_utf8(lambda: d.tags(i), _UTF8_ERR))
        try:
            cm_s = s.colormap(i)
        except ValueError:
            cm_s = None
        try:
            cm_d = d.colormap(i)
        except ValueError:
            cm_d = None
        chk(f"палитра канала {i}", cm_s, cm_d)
    if check_overviews:
        chk("пирамиды", s.overviews(1), d.overviews(1))
    return diffs


def _windows(height, width, count, itemsize, block_h, max_bytes=32 << 20):
    rows = max(1, max_bytes // max(1, width * count * itemsize))
    if rows > block_h:
        rows = rows // block_h * block_h
    for r in range(0, height, rows):
        yield Window(0, r, width, min(rows, height - r))


def _estimate_new_size(src, opts: Opts, with_ovr: bool, fallback: int) -> int:
    """Оценка размера результата: сжимаем zlib-ом несколько кусочков из разных мест растра."""
    try:
        itemsize = max(1, np.dtype(src.dtypes[0]).itemsize)
        raw = src.count * src.width * src.height * itemsize
        if with_ovr:
            for f in src.overviews(1):
                raw += src.count * math.ceil(src.height / f) * math.ceil(src.width / f) * itemsize
        rows = max(1, min(src.height, (2 << 20) // max(1, src.width * src.count * itemsize)))
        n = 6
        offs = sorted({int(k * (src.height - rows) / (n - 1)) for k in range(n)})
        dtype = src.dtypes[0]
        comp = tot = 0
        for r in offs:
            a = np.ascontiguousarray(src.read(window=Window(0, r, src.width, rows)))
            if opts.predictor_auto and dtype in FLOAT_DTYPES:
                u8 = a.view(np.uint8).reshape(a.shape[0] * a.shape[1], a.shape[2], itemsize)
                data = np.diff(u8.transpose(0, 2, 1).reshape(u8.shape[0], -1), axis=1)
            elif opts.predictor_auto and dtype in INT_DTYPES:
                data = np.diff(a, axis=2)
            else:
                data = a
            comp += len(zlib.compress(data.tobytes(), min(opts.zlevel, 6)))
            tot += a.nbytes
        return max(1, int(raw * comp / tot)) if tot else fallback
    except Exception:  # noqa: BLE001
        return fallback


def _watch_size(item: Item, path: str, est: int, weight: float, stop: threading.Event) -> None:
    """Пока GDAL пишет файл (прогресса у CreateCopy нет), следим за ростом временного файла."""
    while not stop.wait(0.3):
        try:
            sz = os.path.getsize(path)
        except OSError:
            continue
        item.prog = weight * min(0.99, sz / max(est, sz * 1.02, 1))


def _hash_windows(path: str, cancel: threading.Event, result: dict) -> None:
    """Фоново (пока идёт сжатие) считает blake2b-хэши окон пикселей и масок оригинала.

    Пишет result['hashes'] = [(pix_hash, mask_hash|None), ...] и result['ok']=True;
    при любой ошибке — result['err'], тогда проверка идёт классическим путём.
    """
    try:
        with rasterio.Env():
            with _open(path) as ds:
                per_ds_mask = any(MaskFlags.per_dataset in f for f in ds.mask_flag_enums)
                itemsize = max(1, np.dtype(ds.dtypes[0]).itemsize)
                wins = list(_windows(ds.height, ds.width, ds.count, itemsize, ds.block_shapes[0][0]))
                hs = []
                for w in wins:
                    if cancel.is_set():
                        return
                    a = np.ascontiguousarray(ds.read(window=w))
                    ph = hashlib.blake2b(a.view(np.uint8), digest_size=16).digest()
                    mh = None
                    if per_ds_mask:
                        m = np.ascontiguousarray(ds.read_masks(window=w))
                        mh = hashlib.blake2b(m.view(np.uint8), digest_size=16).digest()
                    hs.append((ph, mh))
                result.update(ok=True, hashes=hs)
    except Exception as e:  # noqa: BLE001
        result["err"] = e


def verify(src_path: str, dst_path: str, opts: Opts, cancel: threading.Event, has_ext_ovr: bool,
           item: Item | None = None, base: float = 0.0, src_hashes: list | None = None) -> None:
    """Бросает RuntimeError, если копия отличается от оригинала.

    Если переданы src_hashes (посчитаны фоном во время сжатия), оригинал повторно
    не читается: каждое окно копии хэшируется и сравнивается с хэшем оригинала.
    """
    kw = {"num_threads": str(opts.comp_threads)} if opts.comp_threads > 1 else {}
    with _open(src_path, **kw) as s, _open(dst_path, **kw) as d:
        diffs = _compare_meta(s, d, check_overviews=not has_ext_ovr)
        if diffs:
            raise RuntimeError("проверка метаданных: " + "; ".join(diffs[:4]))

        per_ds_mask = any(MaskFlags.per_dataset in f for f in s.mask_flag_enums)
        itemsize = np.dtype(s.dtypes[0]).itemsize
        if opts.verify_pixels:
            wins = list(_windows(s.height, s.width, s.count, max(itemsize, 1), s.block_shapes[0][0]))
            ovrs = [] if has_ext_ovr else list(s.overviews(1))
            total_steps = len(wins) + len(ovrs)
            step = 0

            def tick():
                nonlocal step
                step += 1
                if item is not None:
                    item.prog = base + (1 - base) * step / total_steps

            use_hash = src_hashes is not None and len(src_hashes) == len(wins)
            for k, win in enumerate(wins):
                if cancel.is_set():
                    raise Cancelled
                b = np.ascontiguousarray(d.read(window=win))
                what = f"пиксели не совпадают (строки {win.row_off}-{win.row_off + win.height})"
                if use_hash:  # быстрый путь: сверяем хэш копии с хэшем оригинала
                    ph, mh = src_hashes[k]
                    if hashlib.blake2b(b.view(np.uint8), digest_size=16).digest() != ph:
                        raise RuntimeError(what)
                    if mh is not None:
                        m = np.ascontiguousarray(d.read_masks(window=win))
                        if hashlib.blake2b(m.view(np.uint8), digest_size=16).digest() != mh:
                            raise RuntimeError("маска не совпадает")
                else:  # классический путь: читаем оба файла и сравниваем побитово
                    a = np.ascontiguousarray(s.read(window=win))
                    if not np.array_equal(a.view(np.uint8), b.view(np.uint8)):
                        raise RuntimeError(what)
                    if per_ds_mask:
                        if not np.array_equal(s.read_masks(window=win), d.read_masks(window=win)):
                            raise RuntimeError("маска не совпадает")
                tick()
            # внутренние пирамиды: читаем уровни как есть (open-опция OVERVIEW_LEVEL),
            # а не декимирование из полного разрешения — оно перечитывает весь кадр на каждом уровне
            for i, f in enumerate(ovrs):
                if cancel.is_set():
                    raise Cancelled
                with _open(src_path, overview_level=i, **kw) as so, _open(dst_path, overview_level=i, **kw) as do:
                    a = np.ascontiguousarray(so.read())
                    b = np.ascontiguousarray(do.read())
                if a.shape != b.shape or not np.array_equal(a.view(np.uint8), b.view(np.uint8)):
                    raise RuntimeError(f"пирамида 1:{f} не совпадает")
                tick()


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def process_file(item: Item, opts: Opts, cancel: threading.Event) -> dict:
    """Возвращает {'status': ok|skip|error|cancel, 'old': int, 'new': int, 'msg': str}."""
    t0 = time.time()
    src_path = item.path
    old_size = os.path.getsize(src_path)
    res = {"status": "error", "old": old_size, "new": old_size, "msg": "", "mode": opts.mode}

    if opts.mode == "folder":
        final_path = os.path.join(opts.outdir, item.rel)
        os.makedirs(os.path.dirname(final_path), exist_ok=True)
        if os.path.exists(final_path):
            return {**res, "status": "skip", "msg": "в целевой папке уже есть такой файл"}
    else:
        final_path = src_path
    tmp = os.path.join(os.path.dirname(final_path), "." + os.path.basename(final_path) + TMP_SUFFIX)
    tmp_aux = tmp + ".aux.xml"

    try:
        free = shutil.disk_usage(os.path.dirname(final_path)).free
        if free < old_size * 1.1:
            return {**res, "msg": f"мало места на диске (свободно {fmt_size(free)})"}
        if cancel.is_set():
            raise Cancelled

        _remove(tmp)
        _remove(tmp_aux)
        with rasterio.Env(GDAL_CACHEMAX=int(opts.cache_mb)):
            item.phase, item.prog = "prep", 0.0
            with _open(src_path) as src:
                others = [f for f in src.files if os.path.normcase(f) != os.path.normcase(os.path.abspath(src_path))]
                has_ext_ovr = any(f.lower().endswith((".ovr", ".rrd")) for f in others)
                kw = _creation_options(src, opts, has_ext_ovr)
                est = _estimate_new_size(src, opts, kw.get("copy_src_overviews") == "YES", old_size // 2)
            wc = 0.6 if opts.verify_pixels else 0.95   # доля сжатия в общем прогрессе файла
            item.phase = "copy"
            hash_res: dict = {}
            hash_thread = None
            if opts.verify_pixels:  # пока GDAL жмёт (CPU), фоново читаем оригинал и считаем хэши окон
                hash_thread = threading.Thread(target=_hash_windows, args=(src_path, cancel, hash_res), daemon=True)
                hash_thread.start()
            stop_watch = threading.Event()
            watcher = threading.Thread(target=_watch_size, args=(item, tmp, est, wc, stop_watch), daemon=True)
            watcher.start()
            try:
                rio_copy(src_path, tmp, strict=False, **kw)
            finally:
                stop_watch.set()
                watcher.join()
            if hash_thread is not None:
                hash_thread.join()
            item.prog = wc
            if cancel.is_set():
                raise Cancelled
            item.phase = "verify"
            src_hashes = hash_res.get("hashes") if hash_res.get("ok") else None
            verify(src_path, tmp, opts, cancel, has_ext_ovr, item, wc, src_hashes)
            item.prog = 1.0

        new_size = os.path.getsize(tmp)
        res["new"] = new_size
        if opts.skip_if_not_smaller and new_size >= old_size:
            _remove(tmp)
            _remove(tmp_aux)
            return {**res, "new": old_size, "status": "skip", "msg": "Deflate не уменьшил файл"}

        st = os.stat(src_path)
        if opts.keep_mtime:
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))

        if opts.mode == "folder":
            os.replace(tmp, final_path)
            if os.path.exists(tmp_aux):
                os.replace(tmp_aux, final_path + ".aux.xml")
            for f in others:  # .ovr, .aux.xml, .tfw, .prj ... рядом с оригиналом
                dst_side = os.path.join(os.path.dirname(final_path), os.path.basename(f))
                if not os.path.exists(dst_side):
                    shutil.copy2(f, dst_side)
        else:
            bak = None
            if opts.backup:
                bak = src_path + ".bak"
                n = 1
                while os.path.exists(bak):
                    n += 1
                    bak = f"{src_path}.bak{n}"
                os.replace(src_path, bak)
            try:
                os.replace(tmp, src_path)
            except Exception:
                if bak:
                    os.replace(bak, src_path)
                raise
            # sidecar .aux.xml оригинала остаётся на месте; если GDAL создал новый, а старого нет - сохраняем
            if os.path.exists(tmp_aux):
                if not os.path.exists(src_path + ".aux.xml"):
                    os.replace(tmp_aux, src_path + ".aux.xml")
                else:
                    _remove(tmp_aux)
            try:
                res["new_mtime_ns"] = os.stat(src_path).st_mtime_ns
            except OSError:
                pass
        res.update(status="ok", msg=f"{time.time() - t0:.1f} с")
        return res
    except Cancelled:
        _remove(tmp)
        _remove(tmp_aux)
        return {**res, "status": "cancel", "msg": "отменено"}
    except UnicodeDecodeError:
        _remove(tmp)
        _remove(tmp_aux)
        return {**res, "msg": UTF8_MSG}
    except PermissionError as e:
        _remove(tmp)
        _remove(tmp_aux)
        return {**res, "locked": True, "msg": f"файл занят другой программой? закройте проекты ({e})"}
    except Exception as e:  # noqa: BLE001
        _remove(tmp)
        _remove(tmp_aux)
        return {**res, "msg": str(e) or e.__class__.__name__, "trace": traceback.format_exc()}



# --------------------------------------------------------------------------- GUI (стиль «Press»)

THEMES = {
    "light": dict(bg="#e9ecee", pan="#f4f6f7", ink="#1d242b", mut="#66727c", line="#c9d0d5", line2="#dde2e6",
                  brass="#a86a1e", work="#ebe5da", sel="#d7dee3", hatch="#aeb7be", queue="#9aa5ae",
                  err="#b3402e", prim="#1d242b", prim_fg="#f4f6f7"),
    "dark": dict(bg="#171b1f", pan="#1e2328", ink="#e6e9eb", mut="#8f9aa3", line="#323a41", line2="#272e34",
                 brass="#d6a15a", work="#2b2822", sel="#2c343b", hatch="#4a545c", queue="#59646d",
                 err="#e07a66", prim="#e6e9eb", prim_fg="#171b1f"),
}


UI_SCALE = 1.0


def sc(n: float) -> int:
    """Масштабирование пикселей под DPI экрана."""
    return int(round(n * UI_SCALE))


def fmtr(n: float) -> str:
    return fmt_size(n).replace(".", ",")


def partition_table_rows(items: list[Item], pin_work: bool) -> tuple[list[tuple[int, Item]], list[tuple[int, Item]]]:
    """Делит строки на закреплённые (state == 'work') и остальные с сохранением исходных индексов."""
    if not pin_work:
        return [], list(enumerate(items))
    pinned: list[tuple[int, Item]] = []
    body: list[tuple[int, Item]] = []
    for i, it in enumerate(items):
        (pinned if it.state == "work" else body).append((i, it))
    return pinned, body


class FileTable(tk.Frame):
    """Таблица на Canvas: выровненные столбцы, полоса «остаток от исходного», рисуются только видимые строки."""
    ROW_H = 31
    HEAD_H = 28
    COLS = [  # key, заголовок, ширина (None = гибкая), выравнивание
        ("idx", "№", 56, "w"), ("name", "Файл", None, "w"), ("comp", "Сжатие", 76, "w"),
        ("ovr", "Пирамиды", 104, "w"), ("size", "Было", 94, "e"), ("new", "Стало", 94, "e"),
        ("gain", "Δ", 68, "e"), ("bar", "Остаток от исходного", 190, "w"), ("status", "Статус", 150, "w"),
    ]
    STATE_TEXT = {"scan": "скан…", "queue": "очередь", "work": "сжатие", "done": "готово", "skip": "", "error": "ошибка"}

    def __init__(self, master, app):
        T, F = app.T, app.F
        super().__init__(master, bg=T["bg"])
        self.app, self.T, self.F = app, T, F
        self.ROW_H, self.HEAD_H = sc(31), sc(28)
        self.anchor = 0
        self._pending = False
        self._pin_visible = False
        self._pin_h = 0
        self._pin_region = None
        self._pinned_rows: list[tuple[int, Item]] = []
        self._body_rows: list[tuple[int, Item]] | None = None
        self._pin_vis_rows = 0
        self.head = tk.Canvas(self, height=self.HEAD_H, bg=T["pan"], highlightthickness=0)
        self.pinned = tk.Canvas(self, height=0, bg=T["work"], highlightthickness=0, yscrollincrement=self.ROW_H)
        self.pin_pad = tk.Frame(self, bg=T["work"], width=sc(14))
        self.pin_sep = tk.Frame(self, height=sc(2), bg=T["brass"])
        self.body = tk.Canvas(self, bg=T["bg"], highlightthickness=0, takefocus=True, yscrollincrement=self.ROW_H)
        self.sb = ttk.Scrollbar(self, orient="vertical", style="D.Vertical.TScrollbar", command=self.body.yview)
        self.body.configure(yscrollcommand=self._on_yscroll)
        self.head.grid(row=0, column=0, sticky="ew")
        tk.Frame(self, bg=T["pan"], width=sc(14), height=self.HEAD_H).grid(row=0, column=1)
        self.pinned.grid(row=1, column=0, sticky="ew")
        self.pin_pad.grid(row=1, column=1, sticky="ns")
        self.pin_sep.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.pinned.grid_remove()
        self.pin_pad.grid_remove()
        self.pin_sep.grid_remove()
        self.body.grid(row=3, column=0, sticky="nsew")
        self.sb.grid(row=3, column=1, sticky="ns")
        self.grid_rowconfigure(3, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.body.bind("<Configure>", lambda e: self.redraw())
        self.body.bind("<Button-1>", self._click)
        self.body.bind("<Double-Button-1>", self._dbl)
        self.body.bind("<Delete>", lambda e: app.remove_selected())
        self.body.bind("<Control-a>", self._select_all)
        self.pinned.bind("<Button-1>", self._click_pinned)
        self.pinned.bind("<Double-Button-1>", self._dbl_pinned)
        self.pinned.bind("<MouseWheel>", self._wheel_pinned)
        self.pinned.bind("<Delete>", lambda e: app.remove_selected())
        self.pinned.bind("<Control-a>", self._select_all)
        for w in (self.body, self.head):
            w.bind("<MouseWheel>", self._wheel)
        self.head.bind("<Button-1>", self._head_click)

    # ---- геометрия
    def col_bounds(self, total):
        fixed = sum(sc(c[2]) for c in self.COLS if c[2])
        flex = max(sc(220), total - fixed)
        xs, x = [], 0
        for _, _, w, _ in self.COLS:
            w = sc(w) if w else flex
            xs.append((x, x + w))
            x += w
        return xs

    def redraw(self):
        if not self._pending:
            self._pending = True
            self.after_idle(self._draw)

    def _on_yscroll(self, a, b):
        self.sb.set(a, b)
        self.redraw()

    def _fit(self, text, font, maxw):
        if font.measure(text) <= maxw:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(text[:mid] + "…") <= maxw:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + "…"

    # ---- отрисовка
    def _draw(self):
        self._pending = False
        T, F, items = self.T, self.F, self.app.items
        W, H = self.body.winfo_width(), self.body.winfo_height()
        if W < 50:
            return
        xs = self.col_bounds(W)
        if bool(self.app.v_pin_work.get()):
            pinned_rows, body_rows = partition_table_rows(items, True)
        else:
            pinned_rows, body_rows = [], None
        self._pinned_rows = pinned_rows
        self._body_rows = body_rows
        # шапка
        h = self.head
        h.delete("all")
        for (x0, x1), (key, title, _, al) in zip(xs, self.COLS):
            if x0:
                h.create_line(x0, 0, x0, self.HEAD_H, fill=T["line"])
            arrow = ""
            if self.app.sort_key == key:
                arrow = " ▼" if self.app.sort_rev else " ▲"
            txt = self._fit((title + arrow).upper(), F["cap"], x1 - x0 - sc(22))
            if al == "e":
                h.create_text(x1 - sc(12), self.HEAD_H / 2, text=txt, anchor="e", font=F["cap"], fill=T["mut"])
            else:
                h.create_text(x0 + sc(16 if key == "idx" else 12), self.HEAD_H / 2, text=txt, anchor="w",
                              font=F["cap"], fill=T["mut"])
        h.create_line(0, self.HEAD_H - 1, W, self.HEAD_H - 1, fill=T["line"])
        # закреплённые строки в работе
        p = self.pinned
        if pinned_rows:
            avail_h = max(self.ROW_H * 3, self.winfo_height() - self.HEAD_H)
            max_vis = max(1, min(8, (avail_h * 2 // 5) // self.ROW_H))
            vis_rows = min(len(pinned_rows), max_vis)
            pin_h = vis_rows * self.ROW_H
            self._pin_vis_rows = vis_rows
            if not self._pin_visible:
                p.grid()
                self.pin_pad.grid()
                self.pin_sep.grid()
                self._pin_visible = True
            if pin_h != self._pin_h:
                p.configure(height=pin_h)
                self._pin_h = pin_h
            pin_region = (0, 0, W, len(pinned_rows) * self.ROW_H)
            if pin_region != self._pin_region:
                self._pin_region = pin_region
                p.configure(scrollregion=pin_region)
            if len(pinned_rows) <= vis_rows:
                p.yview_moveto(0.0)
            p.delete("all")
            ptop = p.canvasy(0)
            pfirst = max(0, int(ptop // self.ROW_H))
            plast = min(len(pinned_rows), int((ptop + pin_h) // self.ROW_H) + 2)
            for slot_i in range(pfirst, plast):
                orig_idx, it = pinned_rows[slot_i]
                self._draw_row(p, slot_i, orig_idx, it, xs, W)
            for x0, _ in xs[1:]:
                p.create_line(x0, ptop, x0, ptop + pin_h, fill=T["line2"])
        else:
            if self._pin_visible:
                p.delete("all")
                p.grid_remove()
                self.pin_pad.grid_remove()
                self.pin_sep.grid_remove()
                self._pin_visible = False
                self._pin_h = 0
                self._pin_vis_rows = 0
                self._pin_region = None
                p.yview_moveto(0.0)
        # тело
        n = len(items) if body_rows is None else len(body_rows)
        region = (0, 0, W, max(n * self.ROW_H, H))
        if region != getattr(self, "_region", None):  # повторная установка заново дёргает scrollbar -> бесконечный цикл
            self._region = region
            self.body.configure(scrollregion=region)
        b = self.body
        b.delete("all")
        top = b.canvasy(0)
        first = max(0, int(top // self.ROW_H))
        last = min(n, int((top + H) // self.ROW_H) + 2)
        for i in range(first, last):
            if body_rows is None:
                orig_idx, it = i, items[i]
            else:
                orig_idx, it = body_rows[i]
            self._draw_row(b, i, orig_idx, it, xs, W)
        for x0, _ in xs[1:]:
            b.create_line(x0, top, x0, top + H, fill=T["line2"])

    def _draw_row(self, b, slot_i, orig_idx, it, xs, W):
        T, F = self.T, self.F
        y0 = slot_i * self.ROW_H
        ym = y0 + self.ROW_H / 2
        st = it.state
        bg = T["sel"] if it.sel else (T["work"] if st == "work" else T["bg"])
        b.create_rectangle(0, y0, W, y0 + self.ROW_H, fill=bg, outline="")
        if st == "work":
            b.create_rectangle(0, y0, sc(2), y0 + self.ROW_H, fill=T["brass"], outline="")
        b.create_line(0, y0 + self.ROW_H - 1, W, y0 + self.ROW_H - 1, fill=T["line2"])

        def text(col, s, font, fill, right=False):
            x0, x1 = xs[col]
            s = self._fit(s, font, x1 - x0 - sc(24))
            if right:
                b.create_text(x1 - sc(12), ym, text=s, anchor="e", font=font, fill=fill)
            else:
                b.create_text(x0 + sc(16 if col == 0 else 12), ym, text=s, anchor="w", font=font, fill=fill)

        text(0, f"{orig_idx + 1:02d}", F["mono"], T["mut"])
        text(1, os.path.basename(it.path), F["name"], T["ink"])
        text(2, it.comp if it.comp != "?" else "", F["monos"], T["mut"])
        text(3, it.ovr if it.ovr != "?" else "", F["monos"], T["mut"])
        text(4, fmtr(it.size) if it.size else "…", F["mono"], T["ink"], True)
        done = st == "done"
        text(5, fmtr(it.new_size) if done else "—", F["mono"], T["ink"] if done else T["queue"], True)
        gain = round(100 * (1 - it.new_size / it.size)) if done and it.size else None
        if gain is None:
            text(6, "—", F["mono"], T["queue"], True)
        else:
            text(6, f"−{gain}%", F["mono_b"], T["brass"], True)
        # полоса остатка
        bx0, bx1 = xs[7][0] + sc(14), xs[7][1] - sc(14)
        bw = bx1 - bx0
        t0, t1 = ym - sc(4), ym + sc(4)
        b.create_rectangle(bx0, t0, bx1, t1, outline=T["line"], fill=T["hatch"], stipple="gray25")
        if done and it.size:
            k = max(0.0, min(1.0, it.new_size / it.size))
            b.create_rectangle(bx0, t0, bx0 + max(sc(2), bw * k), t1, outline="", fill=T["ink"])
        elif st == "work":
            ph = max(0.0, min(1.0, it.prog))
            b.create_rectangle(bx0, t0, bx1, t1, outline="", fill=T["queue"])
            b.create_rectangle(bx0, t0, bx0 + bw * ph, t1, outline="", fill=T["ink"])
            b.create_rectangle(bx0 + bw * ph - sc(1), ym - sc(8), bx0 + bw * ph + sc(2), ym + sc(8), outline="", fill=T["brass"])
        elif st == "error":
            b.create_rectangle(bx0, t0, bx1, t1, outline="", fill=T["err"])
        else:
            b.create_rectangle(bx0, t0, bx1, t1, outline="", fill=T["queue"])
        # статус
        label = it.skip_reason if st == "skip" else self.STATE_TEXT[st]
        if st == "work":
            word = {"prep": "анализ", "copy": "сжатие", "verify": "проверка"}.get(it.phase, "сжатие")
            label = f"{word} {int(it.prog * 100)}%" if it.phase in ("copy", "verify") else word
        color = {"work": T["brass"], "done": T["ink"], "error": T["err"]}.get(st, T["mut"])
        text(8, label or "", F["monos"], color)

    # ---- мышь и клавиатура
    def _orig_at_body(self, y):
        slot = int(self.body.canvasy(y) // self.ROW_H)
        if self._body_rows is None:
            return slot if 0 <= slot < len(self.app.items) else None
        return self._body_rows[slot][0] if 0 <= slot < len(self._body_rows) else None

    def _orig_at_pinned(self, y):
        slot = int(self.pinned.canvasy(y) // self.ROW_H)
        return self._pinned_rows[slot][0] if 0 <= slot < len(self._pinned_rows) else None

    def _select_orig(self, i, e):
        items = self.app.items
        ctrl, shift = bool(e.state & 0x4), bool(e.state & 0x1)
        if i is None:
            if not ctrl:
                for it in items:
                    it.sel = False
            self.redraw()
            return
        if shift:
            a, c = sorted((self.anchor, i))
            for k, it in enumerate(items):
                it.sel = a <= k <= c
        elif ctrl:
            items[i].sel = not items[i].sel
            self.anchor = i
        else:
            for it in items:
                it.sel = False
            items[i].sel = True
            self.anchor = i
        self.redraw()

    def _show_item_info(self, i):
        if i is not None:
            it = self.app.items[i]
            text = it.msg or it.skip_reason or it.state
            messagebox.showinfo(os.path.basename(it.path), f"{it.path}\n\n{text}")

    def _click(self, e):
        self.body.focus_set()
        self._select_orig(self._orig_at_body(e.y), e)

    def _click_pinned(self, e):
        self.body.focus_set()
        self._select_orig(self._orig_at_pinned(e.y), e)

    def _select_all(self, _e=None):
        for it in self.app.items:
            it.sel = True
        self.redraw()
        return "break"

    def _dbl(self, e):
        self._show_item_info(self._orig_at_body(e.y))

    def _dbl_pinned(self, e):
        self._show_item_info(self._orig_at_pinned(e.y))

    def _wheel(self, e):
        self.body.yview_scroll(-1 if e.delta > 0 else 1, "units")
        self.redraw()

    def _wheel_pinned(self, e):
        if len(self._pinned_rows) > self._pin_vis_rows:
            self.pinned.yview_scroll(-1 if e.delta > 0 else 1, "units")
            self.redraw()
        else:
            self._wheel(e)

    def _head_click(self, e):
        for (x0, x1), (key, *_r) in zip(self.col_bounds(self.body.winfo_width()), self.COLS):
            if x0 <= e.x < x1:
                self.app.sort_by(key)
                return


class App:
    def __init__(self, root: tk.Tk):
        global UI_SCALE
        UI_SCALE = max(1.0, root.winfo_fpixels("1i") / 96)
        self.root = root
        root.title(f"Deflator {__version__}")
        root.geometry(f"{sc(1220)}x{sc(880)}")
        root.minsize(sc(1060), sc(640))
        self.items: list[Item] = []
        self.known: set[str] = set()
        self.q: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.running = False
        self.scanning = 0
        self.close_after = False
        self.sort_key = None
        self.sort_rev = False
        self.anim = 0
        self.t_run = time.time()
        self.theme_name = "light"
        self.T = THEMES["light"]
        self.log_lines: list[tuple[str, str, str]] = []
        self.stats = dict(ok=0, err=0, skip=0, old=0, new=0, done_bytes=0, total=0, total_bytes=0, n_done=0)
        self.period = dict(ok=0, err=0, skip=0, old=0, new=0)   # итоги текущего периода активности
        self.wait_text = ""                                     # «Ожидание окна …» вместо счётчика прогресса
        self.cur_win: tuple[int, int] | None = None             # активное окно расписания текущего прогона
        self.cur_mode = "replace"
        self._scan_gen = 0
        self._scan_jobs = 0
        self.scan_cancel = threading.Event()
        self._scan_total = 0
        self._scan_done = 0

        fam = set(tkfont.families())
        cond = "Bahnschrift SemiBold" if "Bahnschrift SemiBold" in fam else "Segoe UI Semibold"
        mono = "Cascadia Mono" if "Cascadia Mono" in fam else "Consolas"
        self.F = dict(
            name=tkfont.Font(family="Segoe UI", size=10, weight="bold"),
            mono=tkfont.Font(family=mono, size=10),
            mono_b=tkfont.Font(family=mono, size=10, weight="bold"),
            monos=tkfont.Font(family=mono, size=9),
            cap=tkfont.Font(family=mono, size=8),
            btn=tkfont.Font(family=mono, size=9, weight="bold"),
            cond=tkfont.Font(family=cond, size=26),
            kpi=tkfont.Font(family=cond, size=20),
            go=tkfont.Font(family=mono, size=12, weight="bold"),
        )
        cpu = os.cpu_count() or 4
        self.v_workers = tk.IntVar(value=max(1, min(4, cpu // 2)))
        self.v_threads = tk.IntVar(value=1)
        self.v_zlevel = tk.IntVar(value=6)
        self.v_pred = tk.StringVar(value="Авто")
        self.v_verify = tk.BooleanVar(value=True)
        self.v_recomp = tk.BooleanVar(value=False)
        self.v_notsmaller = tk.BooleanVar(value=True)
        self.v_mtime = tk.BooleanVar(value=True)
        self.v_mode = tk.StringVar(value="replace")
        self.v_backup = tk.BooleanVar(value=False)
        self.v_sched = tk.BooleanVar(value=False)
        self.v_from = tk.IntVar(value=22)
        self.v_to = tk.IntVar(value=7)
        self.v_outdir = tk.StringVar()
        self.recursive = tk.BooleanVar(value=True)
        self.v_pin_work = tk.BooleanVar(value=False)
        saved_files, saved_recomp = self.load_config()

        self.apply_ttk()
        self.build()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.pump)
        if saved_files:
            self._start_restore(saved_files, saved_recomp)

    # ---- тема
    def apply_ttk(self):
        T, F = self.T, self.F
        st = ttk.Style()
        st.theme_use("clam")
        for name in ("D.TSpinbox", "D.TCombobox"):
            st.configure(name, fieldbackground=T["pan"], background=T["pan"], foreground=T["ink"],
                         bordercolor=T["line"], lightcolor=T["pan"], darkcolor=T["pan"], arrowcolor=T["ink"],
                         arrowsize=12, padding=3, insertcolor=T["ink"])
            st.map(name, bordercolor=[("focus", T["ink"])])
        st.map("D.TCombobox", fieldbackground=[("readonly", T["pan"])], foreground=[("readonly", T["ink"])],
               selectbackground=[("readonly", T["pan"])], selectforeground=[("readonly", T["ink"])])
        st.configure("D.Vertical.TScrollbar", background=T["line"], troughcolor=T["bg"], bordercolor=T["bg"],
                     arrowcolor=T["mut"], lightcolor=T["line"], darkcolor=T["line"], gripcount=0, relief="flat")
        self.root.option_add("*TCombobox*Listbox.background", T["pan"])
        self.root.option_add("*TCombobox*Listbox.foreground", T["ink"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", T["ink"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", T["pan"])
        self.root.option_add("*TCombobox*Listbox.font", F["monos"])
        self.root.configure(bg=T["bg"])

    def toggle_theme(self):
        self.theme_name = "dark" if self.theme_name == "light" else "light"
        self.T = THEMES[self.theme_name]
        self.apply_ttk()
        self.main.destroy()
        self.build()

    # ---- построение интерфейса
    def build(self):
        T, F = self.T, self.F
        self.ent_out = None      # виджеты прошлой сборки (при смене темы) уже уничтожены
        self._seg_colors = None
        self.main = tk.Frame(self.root, bg=T["bg"])
        self.main.pack(fill="both", expand=True)
        m = self.main
        m.grid_columnconfigure(0, weight=1)
        self._row = 0

        def put(w, weight=0, **kw):
            """Главная колонка на grid: таблица (weight=1) сжимается первой, нижние блоки всегда видны."""
            w.grid(row=self._row, column=0, sticky="nsew" if weight else "ew", **kw)
            m.grid_rowconfigure(self._row, weight=weight)
            self._row += 1

        def hline(parent, color=None):
            f = tk.Frame(parent, height=1, bg=color or T["line"])
            put(f)
            return f

        def btn(parent, text, cmd, primary=False, **kw):
            b = tk.Button(parent, text=text.upper(), command=cmd, relief="flat", bd=0, cursor="hand2", font=F["btn"],
                          bg=T["prim"] if primary else T["pan"], fg=T["prim_fg"] if primary else T["ink"],
                          activebackground=T["line2"] if not primary else T["prim"],
                          activeforeground=T["ink"] if not primary else T["prim_fg"],
                          disabledforeground=T["queue"], highlightthickness=1,
                          highlightbackground=T["prim"] if primary else T["line"], highlightcolor=T["ink"],
                          padx=14, pady=5, **kw)
            if not primary:
                b.bind("<Enter>", lambda e: b.configure(highlightbackground=T["ink"]) if str(b["state"]) != "disabled" else None)
                b.bind("<Leave>", lambda e: b.configure(highlightbackground=T["line"]))
            return b

        def check(parent, text, var, cmd=None):
            return tk.Checkbutton(parent, text=text, variable=var, command=cmd, bg=T["bg"], fg=T["mut"], font=F["monos"],
                                  activebackground=T["bg"], activeforeground=T["ink"], selectcolor=T["pan"],
                                  highlightthickness=0, bd=0, cursor="hand2")

        # шапка
        top = tk.Frame(m, bg=T["bg"])
        put(top, padx=sc(22), pady=(sc(16), sc(14)))
        self.icon = tk.Canvas(top, width=sc(46), height=sc(46), bg=T["bg"], highlightthickness=0)
        self.icon.pack(side="left")
        brand = tk.Frame(top, bg=T["bg"])
        brand.pack(side="left", padx=14)
        tk.Label(brand, text="DEFLATOR", font=F["cond"], fg=T["ink"], bg=T["bg"]).pack(anchor="w")
        tk.Label(brand, text=f"СЖАТИЕ GEOTIFF БЕЗ ПОТЕРЬ · DEFLATE · V{__version__}", font=F["cap"], fg=T["mut"], bg=T["bg"]).pack(anchor="w")
        self.kpi = {}
        for key, cap, acc in (("files", "ФАЙЛОВ", False), ("pct", "ИТОГ", False), ("eaten", "СЭКОНОМЛЕНО", True)):
            box = tk.Frame(top, bg=T["bg"])
            box.pack(side="right")
            tk.Frame(box, width=1, bg=T["line"]).pack(side="left", fill="y")
            inner = tk.Frame(box, bg=T["bg"])
            inner.pack(side="left", padx=20)
            tk.Label(inner, text=cap, font=F["cap"], fg=T["mut"], bg=T["bg"]).pack(anchor="w")
            self.kpi[key] = tk.Label(inner, text="0", font=F["kpi"], fg=T["brass"] if acc else T["ink"], bg=T["bg"])
            self.kpi[key].pack(anchor="w")
        hline(m)

        # панель кнопок
        bar = tk.Frame(m, bg=T["bg"])
        put(bar, padx=sc(22), pady=sc(10))
        for text, cmd in (("Добавить папку", self.add_folder), ("Добавить файлы", self.add_files),
                          ("Убрать", self.remove_selected), ("Убрать сжатые", self.remove_done),
                          ("Очистить", self.clear)):
            btn(bar, text, cmd).pack(side="left", padx=(0, 8))
        btn(bar, "◐ Тема", self.toggle_theme).pack(side="right")
        btn(bar, "? Справка", self.show_help).pack(side="right", padx=8)
        btn(bar, "Журнал", self.open_journal).pack(side="right")
        check(bar, "Включая подпапки", self.recursive).pack(side="right", padx=(10, 14))
        check(bar, "Закрепить в работе", self.v_pin_work, self._pin_changed).pack(side="right", padx=(0, 4))
        hline(m)

        # таблица
        self.table = FileTable(m, self)
        put(self.table, weight=1)
        hline(m)

        # параметры
        opts = tk.Frame(m, bg=T["bg"])
        put(opts)

        def cell(col, label):
            if col:
                tk.Frame(opts, width=1, bg=T["line2"]).grid(row=0, column=col * 2 - 1, sticky="ns")
            f = tk.Frame(opts, bg=T["bg"])
            f.grid(row=0, column=col * 2, sticky="nsew", padx=0)
            opts.grid_columnconfigure(col * 2, weight=1, uniform="o")
            inner = tk.Frame(f, bg=T["bg"])
            inner.pack(anchor="w", padx=22 if col == 0 else 16, pady=10)
            tk.Label(inner, text=label.upper(), font=F["cap"], fg=T["mut"], bg=T["bg"]).pack(anchor="w", pady=(0, 4))
            return inner

        c = cell(0, "Параллельно")
        ttk.Spinbox(c, from_=1, to=64, width=5, textvariable=self.v_workers, style="D.TSpinbox", font=F["mono"]).pack(anchor="w")
        btn(c, "Авто: тест диска", self.bench_speed).pack(anchor="w", pady=(6, 0))
        c = cell(1, "Потоков / файл")
        ttk.Spinbox(c, from_=1, to=64, width=5, textvariable=self.v_threads, style="D.TSpinbox", font=F["mono"]).pack(anchor="w")
        c = cell(2, "Уровень Deflate")
        ttk.Spinbox(c, from_=1, to=9, width=5, textvariable=self.v_zlevel, style="D.TSpinbox", font=F["mono"]).pack(anchor="w")
        c = cell(3, "Predictor")
        ttk.Combobox(c, values=("Авто", "Нет"), width=7, state="readonly", textvariable=self.v_pred, style="D.TCombobox",
                     font=F["mono"]).pack(anchor="w")
        c = cell(4, "Режим")
        seg = tk.Frame(c, bg=T["ink"], padx=1, pady=1)
        seg.pack(anchor="w")
        for text, val in (("Замена", "replace"), ("В папку", "folder")):
            tk.Radiobutton(seg, text=text, value=val, variable=self.v_mode, indicatoron=False, bd=0, relief="flat",
                           font=F["monos"], padx=8, pady=3, bg=T["pan"], fg=T["ink"], selectcolor=T["ink"],
                           activebackground=T["line2"], activeforeground=T["ink"], cursor="hand2",
                           command=self._mode_changed).pack(side="left")
        self._seg_colors = seg
        c = cell(5, "Проверка")
        check(c, "все пиксели", self.v_verify).pack(anchor="w")
        check(c, "копия .bak", self.v_backup).pack(anchor="w")
        # selectcolor у radiobutton с indicatoron=False задаёт фон выбранной кнопки; текст выбранной делаем светлым
        for rb in seg.winfo_children():
            rb.configure(selectcolor=T["ink"])
        self._mode_changed()
        hline(m, T["line2"])

        row2 = tk.Frame(m, bg=T["bg"])
        put(row2, padx=sc(22), pady=sc(8))
        check(row2, "Перепаковывать LZW/PackBits", self.v_recomp, self.rescan).pack(side="left")
        check(row2, "Не заменять, если не уменьшился", self.v_notsmaller).pack(side="left", padx=14)
        check(row2, "Сохранять дату изменения", self.v_mtime).pack(side="left")
        tk.Frame(row2, width=1, bg=T["line"]).pack(side="left", fill="y", padx=16, pady=2)
        check(row2, "Только в часы", self.v_sched).pack(side="left")
        ttk.Spinbox(row2, from_=0, to=23, width=3, textvariable=self.v_from, style="D.TSpinbox",
                    font=F["mono"]).pack(side="left", padx=(8, 2))
        tk.Label(row2, text="–", font=F["mono"], fg=T["mut"], bg=T["bg"]).pack(side="left")
        ttk.Spinbox(row2, from_=0, to=23, width=3, textvariable=self.v_to, style="D.TSpinbox",
                    font=F["mono"]).pack(side="left", padx=(2, 0))
        btn(row2, "…", self.pick_outdir).pack(side="right")
        self.ent_out = tk.Entry(row2, textvariable=self.v_outdir, width=38, font=F["monos"], relief="flat", bd=0,
                                bg=T["pan"], fg=T["ink"], insertbackground=T["ink"], highlightthickness=1,
                                highlightbackground=T["line"], highlightcolor=T["ink"])
        self.ent_out.pack(side="right", padx=8, ipady=4)
        tk.Label(row2, text="ПАПКА РЕЗУЛЬТАТА", font=F["cap"], fg=T["mut"], bg=T["bg"]).pack(side="right")
        hline(m)

        # запуск
        run = tk.Frame(m, bg=T["bg"])
        put(run, padx=sc(22), pady=sc(14))
        self.btn_start = btn(run, "Сжать", self.start, primary=True, width=14, height=1)
        self.btn_start.configure(font=F["go"], pady=9)
        self.btn_start.pack(side="left")
        self.btn_stop = btn(run, "Стоп", self.stop, width=7)
        self.btn_stop.configure(pady=11)
        self.btn_stop.pack(side="left", padx=12)
        self.lbl_pct = tk.Label(run, text="0%", font=F["kpi"], fg=T["ink"], bg=T["bg"], width=5, anchor="e")
        self.lbl_pct.pack(side="right")
        self.lbl_cnt = tk.Label(run, text="", font=F["cap"], fg=T["mut"], bg=T["bg"])
        self.lbl_cnt.pack(side="right", padx=(0, 6))
        self.pbar = tk.Canvas(run, height=sc(10), bg=T["line2"], highlightthickness=0)
        self.pbar.pack(side="left", fill="x", expand=True, padx=(4, 16))
        self.pbar.bind("<Configure>", lambda e: self.refresh())
        hline(m)

        # лог
        self.log = tk.Text(m, height=6, state="disabled", wrap="word", relief="flat", bd=0, bg=T["pan"], fg=T["mut"],
                           font=F["monos"], padx=22, pady=10, highlightthickness=0, spacing1=2)
        put(self.log)
        self.log.tag_configure("ok", foreground=T["brass"], font=F["btn"])
        self.log.tag_configure("err", foreground=T["err"], font=F["btn"])
        self.log.tag_configure("file", foreground=T["ink"])
        for stamp, tag, text in self.log_lines[-200:]:
            self._log_insert(stamp, tag, text)
        self.refresh()
        self._set_running_ui()

    HELP = f"""# DEFLATOR {__version__}
Пакетное сжатие GeoTIFF методом Deflate без потерь.

# Как работать
1. Добавьте папку или файлы. Программа просканирует их и отметит, что можно сжать.
2. Выберите режим: «Замена» (оригинал заменяется после проверки) или «В папку» (оригиналы не трогаются).
3. Нажмите «Сжать». «Стоп» останавливает работу после файлов, которые уже в обработке.

# Что сохраняется
Значения пикселей, привязка (CRS), NoData, палитра, метаданные, тайлинг и внутренние пирамиды. Копия проверяется до замены; при любой ошибке оригинал остаётся нетронутым.

# Параметры
• Параллельно: сколько файлов обрабатывать одновременно.
• Потоков / файл: дополнительные потоки сжатия внутри одного файла.
• Уровень Deflate 1-9: выше значит меньше файл, но медленнее. По умолчанию 6.
• Predictor: «Авто» включает 2 для целых и 3 для вещественных данных, сжатие лучше.
• Все пиксели: побитовая проверка копии (рекомендуется). Пока идёт сжатие, оригинал фоново хэшируется, поэтому проверка читает только копию — это заметно быстрее. Пирамиды проверяются по уровням, а не декимированием полного кадра.
• Копия .bak: оставить оригинал рядом с результатом.
• Только в часы: работа идёт лишь в указанном окне часов (можно через полночь, например 22–7). Вне окна программа ждёт и продолжает автоматически; по концу каждого периода и всей задачи показывается баннер с итогами.
• Авто: тест диска: замеряет скорость чтения добавленных файлов и записи в папку результатов, затем сам подставляет «Параллельно». Медленный диск (HDD, сеть) — меньше потоков, быстрый SSD — больше, пока не упрётся в число ядер CPU. Если файлов мало и они крупные (>200 МБ), также подставляет «Потоков / файл» — сжатие внутри файла параллелится.

# Автоматика
• Настройки и список файлов с кэшем анализа (размер, дата, сжатие, пирамиды) сохраняются в deflator_config.json рядом с программой и восстанавливаются без повторного чтения неизменившихся TIFF. Быстрое сканирование читает только заголовки TIFF/BigTIFF и оптимизировано под HDD и сетевые диски.
• Файлы, занятые другими программами (ошибка «файл занят...»), повторяются один раз через минуту после основного прогона — за это время их обычно отпускают.
• Параллельность автоматически снижается, если свободной памяти мало.
• По концу прогона и периода активности кнопка окна мигает на панели задач, а итоги показывает баннер.

# Журнал
Рядом с программой ведётся файл deflator_journal.log: какие файлы сжаты, по какому пути, на сколько процентов, итоги периодов и задач. Кнопка «Журнал» открывает его.

# Важно
• Файл, открытый в QGIS, ArcGIS и других программах, заменить нельзя. Закройте проекты.
• Внешние пирамиды (.ovr) остаются как есть, внутренние переносятся сжатыми.
• Пропускаются файлы: уже Deflate, JPEG/LERC/ZSTD и другие форматы, многостраничные TIFF, с внешней маской .msk. LZW и PackBits включаются галочкой.
• Если Deflate не уменьшил файл, он не заменяется.

# Подсказки
Клик по заголовку столбца сортирует список. Ctrl+A выбирает все строки, Delete убирает выбранные. Двойной клик по строке показывает подробности или текст ошибки. Галочка «Закрепить в работе» выносит текущие файлы в обработке в закреплённые строки под шапкой таблицы.
"""

    def show_help(self):
        T, F = self.T, self.F
        win = tk.Toplevel(self.root)
        win.title(f"Справка - Deflator {__version__}")
        win.configure(bg=T["bg"])
        win.transient(self.root)
        w, h = sc(680), sc(720)
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 2)
        win.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")
        bottom = tk.Frame(win, bg=T["bg"])
        bottom.pack(side="bottom", fill="x", padx=sc(22), pady=sc(14))
        tk.Button(bottom, text="ЗАКРЫТЬ", command=win.destroy, relief="flat", bd=0, cursor="hand2", font=F["btn"],
                  bg=T["prim"], fg=T["prim_fg"], activebackground=T["prim"], activeforeground=T["prim_fg"],
                  highlightthickness=0, padx=sc(18), pady=sc(6)).pack(side="right")
        tk.Label(bottom, text=f"Версия {__version__}", font=F["cap"], fg=T["mut"], bg=T["bg"]).pack(side="left")
        tk.Frame(win, height=1, bg=T["line"]).pack(side="bottom", fill="x")
        txt = tk.Text(win, wrap="word", relief="flat", bd=0, bg=T["bg"], fg=T["ink"], font=F["monos"],
                      padx=sc(22), pady=sc(16), highlightthickness=0, spacing1=sc(2), spacing3=sc(2),
                      cursor="arrow")
        sb = ttk.Scrollbar(win, orient="vertical", style="D.Vertical.TScrollbar", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(fill="both", expand=True)
        txt.tag_configure("h", font=F["btn"], foreground=T["brass"], spacing1=sc(8), spacing3=sc(2))
        txt.tag_configure("t", font=F["name"], foreground=T["ink"])
        for line in self.HELP.splitlines():
            if line.startswith("# DEFLATOR"):
                txt.insert("end", line[2:] + "\n", "t")
            elif line.startswith("# "):
                txt.insert("end", line[2:].upper() + "\n", "h")
            else:
                txt.insert("end", line + "\n")
        txt.configure(state="disabled")
        win.bind("<Escape>", lambda e: win.destroy())
        win.focus_set()
        win.grab_set()

    def show_banner(self, title: str, lines: list[str]):
        """Немодальный баннер с итогами задачи или периода активности."""
        T, F = self.T, self.F
        win = tk.Toplevel(self.root)
        win.title(title)
        win.configure(bg=T["bg"], highlightthickness=1, highlightbackground=T["brass"])
        win.transient(self.root)
        win.resizable(False, False)
        tk.Frame(win, height=sc(3), bg=T["brass"]).pack(fill="x")
        body = tk.Frame(win, bg=T["bg"])
        body.pack(fill="both", expand=True, padx=sc(24), pady=(sc(14), sc(16)))
        tk.Label(body, text=title.upper(), font=F["btn"], fg=T["brass"], bg=T["bg"]).pack(anchor="w")
        tk.Frame(body, height=1, bg=T["line"]).pack(fill="x", pady=(sc(8), sc(8)))
        for ln in lines:
            tk.Label(body, text=ln, font=F["monos"], fg=T["ink"], bg=T["bg"], justify="left").pack(anchor="w", pady=1)
        tk.Button(body, text="OK", command=win.destroy, relief="flat", bd=0, cursor="hand2", font=F["btn"],
                  bg=T["prim"], fg=T["prim_fg"], activebackground=T["prim"], activeforeground=T["prim_fg"],
                  highlightthickness=0, padx=sc(18), pady=sc(5)).pack(anchor="e", pady=(sc(12), 0))
        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 3)
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        win.bind("<Escape>", lambda e: win.destroy())

    def _mode_changed(self):
        if getattr(self, "ent_out", None) is not None:
            self.ent_out.configure(state="normal" if self.v_mode.get() == "folder" else "disabled")
        seg = getattr(self, "_seg_colors", None)
        for rb in (seg.winfo_children() if seg is not None else ()):
            sel = rb["value"] == self.v_mode.get()
            rb.configure(bg=self.T["ink"] if sel else self.T["pan"], fg=self.T["prim_fg"] if sel else self.T["ink"])

    def _pin_changed(self):
        self.table.redraw()

    def _set_running_ui(self):
        self.btn_start.configure(state="disabled" if self.running else "normal")
        self.btn_stop.configure(state="normal" if self.running else "disabled")

    # ---- журнал
    def _log_insert(self, stamp, tag, text):
        self.log.configure(state="normal")
        self.log.insert("end", stamp + "  ", "file")
        if tag:
            self.log.insert("end", {"ok": "OK   ", "err": "ERR  "}[tag], tag)
        self.log.insert("end", text + "\n", "file")
        self.log.see("end")
        self.log.configure(state="disabled")

    def write(self, text: str, tag: str | None = None):
        stamp = time.strftime("%H:%M:%S")
        self.log_lines.append((stamp, tag or "", text))
        if len(self.log_lines) > 2000:
            del self.log_lines[:500]
        self._log_insert(stamp, tag or "", text)

    # ---- журнал на диске
    @staticmethod
    def _journal_path() -> str:
        import sys
        base = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
        return os.path.join(base, "deflator_journal.log")

    def journal(self, text: str) -> None:
        try:
            with open(self._journal_path(), "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}\n")
        except OSError:
            pass

    def open_journal(self):
        path = self._journal_path()
        try:
            if not os.path.exists(path):
                with open(path, "a", encoding="utf-8"):
                    pass
            os.startfile(path)
        except OSError as e:
            messagebox.showerror("Deflator", f"Не удалось открыть журнал:\n{path}\n\n{e}")

    # ---- сохранение настроек и списка файлов между запусками
    @staticmethod
    def _config_path() -> str:
        import sys
        base = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
        return os.path.join(base, "deflator_config.json")

    def save_config(self) -> None:
        files_out = []
        for it in self.items:
            if it.scanned and it.mtime_ns:
                disk_sz = it.new_size if (it.state == "done" and it.comp == "DEFLATE" and it.new_size) else it.size
                files_out.append({
                    "path": it.path, "rel": it.rel,
                    "size": disk_sz, "mtime_ns": it.mtime_ns,
                    "comp": it.comp, "ovr": it.ovr, "skip": it.skip_reason,
                })
            else:
                files_out.append({"path": it.path, "rel": it.rel})
        data = {
            "version": 2,
            "workers": self.v_workers.get(), "threads": self.v_threads.get(), "zlevel": self.v_zlevel.get(),
            "pred": self.v_pred.get(), "verify": self.v_verify.get(), "recomp": self.v_recomp.get(),
            "notsmaller": self.v_notsmaller.get(), "mtime": self.v_mtime.get(), "mode": self.v_mode.get(),
            "backup": self.v_backup.get(), "sched": self.v_sched.get(), "from": self.v_from.get(),
            "to": self.v_to.get(), "outdir": self.v_outdir.get(), "recursive": self.recursive.get(),
            "pin_work": self.v_pin_work.get(),
            "theme": self.theme_name,
            "files": files_out,
        }
        try:
            with open(self._config_path(), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        except OSError:
            pass

    def load_config(self) -> tuple[list[dict], bool]:
        """Применяет сохранённые настройки; возвращает (список записей файлов, saved_recomp) без обхода диска."""
        try:
            with open(self._config_path(), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return [], False
        setters = {
            "workers": self.v_workers, "threads": self.v_threads, "zlevel": self.v_zlevel,
            "pred": self.v_pred, "verify": self.v_verify, "recomp": self.v_recomp,
            "notsmaller": self.v_notsmaller, "mtime": self.v_mtime, "mode": self.v_mode,
            "backup": self.v_backup, "sched": self.v_sched, "from": self.v_from,
            "to": self.v_to, "outdir": self.v_outdir, "recursive": self.recursive,
            "pin_work": self.v_pin_work,
        }
        for key, var in setters.items():
            if key in data:
                try:
                    var.set(data[key])
                except tk.TclError:
                    pass
        if data.get("theme") in THEMES:
            self.theme_name = data["theme"]
            self.T = THEMES[self.theme_name]
        raw_files = data.get("files", [])
        files = [d for d in raw_files if isinstance(d, dict) and d.get("path")] if isinstance(raw_files, list) else []
        return files, bool(data.get("recomp", False))

    # ---- сводка
    def refresh(self):
        done = [i for i in self.items if i.state == "done"]
        base = sum(i.size for i in done)
        eaten = sum(i.size - i.new_size for i in done)
        self.kpi["eaten"].config(text=fmtr(eaten))
        self.kpi["pct"].config(text=f"−{round(100 * eaten / base)}%" if base else "—")
        self.kpi["files"].config(text=f"{len(done)} / {len(self.items)}")
        frac = self._progress_ui()
        # иконка пресса: плита опускается по мере прогресса
        c = self.icon
        c.delete("all")
        k = UI_SCALE
        H = 30 * (1 - 0.7 * frac)
        top = 40 - H
        ink, br = self.T["ink"], self.T["brass"]
        c.create_rectangle(19 * k, 0, 27 * k, max(0, top - 5) * k, fill=ink, outline="")
        c.create_rectangle(6 * k, (top - 5) * k, 40 * k, top * k, fill=ink, outline="")
        c.create_rectangle(12 * k, top * k, 34 * k, 40 * k, fill=br, outline="")
        c.create_rectangle(6 * k, 40 * k, 40 * k, 45 * k, fill=ink, outline="")
        self.table.redraw()

    def _progress_ui(self) -> float:
        """Общий прогресс (по байтам, с учётом файлов в работе) и оценка оставшегося времени."""
        s = self.stats
        total = s["total_bytes"]
        cur = s["done_bytes"] + sum(i.size * i.prog for i in self.items if i.state == "work")
        frac = max(0.0, min(1.0, cur / total)) if total else 0.0
        w = self.pbar.winfo_width()
        self.pbar.delete("all")
        self.pbar.create_rectangle(0, 0, w * frac, sc(10), fill=self.T["brass"], outline="")
        self.lbl_pct.config(text=f"{int(frac * 100)}%")
        if self.running:
            if self.wait_text:
                self.lbl_cnt.config(text=self.wait_text)
            else:
                text = f"{s['n_done']}/{s['total']}"
                el = time.time() - self.t_run
                if el >= 8 and frac >= 0.02 and frac < 1:
                    text += f" · осталось ≈ {fmt_dur(el * (1 - frac) / frac)}"
                self.lbl_cnt.config(text=text)
        elif self._scan_jobs:
            if self._scan_total:
                self.lbl_cnt.config(text=f"СКАНИРОВАНИЕ: {self._scan_done} / {self._scan_total}…")
            else:
                self.lbl_cnt.config(text="ПОИСК ФАЙЛОВ…")
        else:
            ready = sum(1 for i in self.items if i.scanned and not i.skip_reason and i.state in ("queue", "error"))
            self.lbl_cnt.config(text=f"К СЖАТИЮ: {ready}")
        return frac

    # ---- параметры
    def get_opts(self) -> Opts:
        def iv(v, lo, hi, d):
            try:
                return max(lo, min(hi, v.get()))
            except tk.TclError:
                return d
        return Opts(
            mode=self.v_mode.get(), outdir=self.v_outdir.get().strip(), backup=self.v_backup.get(),
            keep_mtime=self.v_mtime.get(), zlevel=iv(self.v_zlevel, 1, 9, 6),
            predictor_auto=self.v_pred.get() == "Авто", comp_threads=iv(self.v_threads, 1, 64, 1),
            verify_pixels=self.v_verify.get(), recompress_lossless=self.v_recomp.get(),
            skip_if_not_smaller=self.v_notsmaller.get(),
            win_on=self.v_sched.get(), win_start=iv(self.v_from, 0, 23, 22), win_end=iv(self.v_to, 0, 23, 7),
        )

    def pick_outdir(self):
        d = filedialog.askdirectory(title="Папка для результатов")
        if d:
            self.v_outdir.set(d)
            self.v_mode.set("folder")
            self._mode_changed()

    # ---- тест скорости диска
    def bench_speed(self):
        if self.running or getattr(self, "_benching", False):
            return
        srcs = [it.path for it in self.items if os.path.exists(it.path)]
        if not srcs:
            messagebox.showinfo("Deflator", "Сначала добавьте файлы или папку — тест читает реальные данные.")
            return
        dst_dir = self.v_outdir.get().strip() if self.v_mode.get() == "folder" else ""
        if not dst_dir:
            dst_dir = os.path.dirname(srcs[0])
        self._benching = True
        self.write(f"Тест скорости: чтение {os.path.dirname(srcs[0])}, запись {dst_dir}…")

        def job():
            self.q.put(("bench", bench_disk(srcs, dst_dir)))

        threading.Thread(target=job, daemon=True).start()

    def on_bench(self, r: dict):
        self._benching = False
        cpu = os.cpu_count() or 4
        read, write = r["read"], r["write"]
        w = suggest_workers(read, write, cpu)
        threads = 1
        # мало файлов, и они крупные — выгоднее жать меньше файлов, но в несколько потоков внутри файла
        ready = [it for it in self.items if it.scanned and not it.skip_reason and it.state in ("queue", "error")]
        if ready:
            big = [it for it in ready if it.size > 200 << 20]
            if len(ready) <= max(1, cpu // 2) and len(big) * 2 >= len(ready):
                threads = max(1, min(8, cpu // len(ready)))
                w = max(1, min(w, cpu // threads))
        self.v_workers.set(w)
        self.v_threads.set(threads)
        if read > 0:
            text = (f"Диск: чтение {read:.0f} МБ/с, запись {write:.0f} МБ/с "
                    f"→ параллельно: {w}, потоков/файл: {threads} (ядер CPU: {cpu})")
        else:
            text = f"Скорость диска измерить не удалось → параллельно: {w}, потоков/файл: {threads}"
        self.write(text, "ok")
        self.journal(f"BENCH {text}")

    # ---- фоновое сканирование и список файлов
    def _cancel_scans(self):
        self.scan_cancel.set()
        self._scan_gen += 1
        self.scan_cancel = threading.Event()
        self._scan_jobs = 0
        self.scanning = 0
        self._scan_total = 0
        self._scan_done = 0

    def _spawn_scan(self, fn, *args):
        gen = self._scan_gen
        cancel = self.scan_cancel
        self._scan_jobs += 1
        self.refresh()

        def runner():
            try:
                fn(gen, cancel, *args)
            except Exception as e:  # noqa: BLE001
                self.q.put(("scan_log", gen, f"Ошибка сканирования: {e}", "err"))
            finally:
                self.q.put(("scan_job_done", gen))

        threading.Thread(target=runner, daemon=True).start()

    def _start_restore(self, saved_files: list[dict], saved_recomp: bool):
        opts = self.get_opts()
        self._spawn_scan(self._restore_worker, saved_files, saved_recomp, opts)

    def _restore_worker(self, gen, cancel, saved_files: list[dict], saved_recomp: bool, opts: Opts):
        t0 = time.perf_counter()
        by_dir: dict[str, list[dict]] = {}
        seen_keys: set[str] = set()
        for entry in saved_files:
            if not isinstance(entry, dict):
                continue
            raw_p = entry.get("path", "")
            if not raw_p:
                continue
            ap = os.path.abspath(raw_p)
            key = os.path.normcase(ap)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            rec = dict(entry)
            rec["path"] = ap
            rec["rel"] = entry.get("rel") or os.path.basename(ap)
            by_dir.setdefault(os.path.dirname(ap), []).append(rec)

        cached_batch: list[Item] = []
        to_scan: list[tuple[Item, set[str], int, int]] = []
        total_valid = 0
        for dpath in sorted(by_dir, key=str.lower):
            if cancel.is_set():
                return
            siblings, stats = _scan_dir_info(dpath)
            for rec in by_dir[dpath]:
                ap = rec["path"]
                base_lc = os.path.basename(ap).lower()
                st = stats.get(base_lc)
                if st is None:
                    try:
                        os_st = os.stat(ap)
                        st = (os_st.st_size, os_st.st_mtime_ns)
                    except OSError:
                        continue
                live_size, live_mtime_ns = st
                total_valid += 1
                if _can_use_cached_scan(rec, live_size, live_mtime_ns, saved_recomp, opts.recompress_lossless, siblings, base_lc):
                    skip = rec.get("skip")
                    it = Item(
                        path=ap, rel=rec["rel"], size=live_size, mtime_ns=live_mtime_ns,
                        comp=str(rec.get("comp", "?")), ovr=str(rec.get("ovr", "?")),
                        skip_reason=skip, scanned=True, state="skip" if skip else "queue",
                    )
                    cached_batch.append(it)
                    if len(cached_batch) >= 256:
                        self.q.put(("add_items_batch", gen, cached_batch))
                        cached_batch = []
                else:
                    it = Item(path=ap, rel=rec["rel"])
                    to_scan.append((it, siblings, live_size, live_mtime_ns))

        from_cache = total_valid - len(to_scan)
        if cached_batch:
            self.q.put(("add_items_batch", gen, cached_batch))
        self.q.put(("scan_progress", gen, from_cache, total_valid))

        if to_scan and not cancel.is_set():
            workers = _scan_workers_for([x[0].path for x in to_scan])
            done = from_cache
            batch: list[Item] = []
            last_flush = time.monotonic()

            def job(args):
                it, sib, sz, mt = args
                if cancel.is_set():
                    return None
                scan_file(it, opts, siblings=sib, size=sz, mtime_ns=mt)
                it.state = "skip" if it.skip_reason else "queue"
                return it

            with ThreadPoolExecutor(max_workers=workers) as pool:
                pending = set()
                it_args = iter(to_scan)
                exhausted = False
                while pending or (not exhausted and not cancel.is_set()):
                    while not exhausted and not cancel.is_set() and len(pending) < workers * 4:
                        try:
                            pending.add(pool.submit(job, next(it_args)))
                        except StopIteration:
                            exhausted = True
                            break
                    if not pending:
                        break
                    done_futs, pending = cf_wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                    for fut in done_futs:
                        res = fut.result()
                        if res is not None:
                            batch.append(res)
                            done += 1
                    now = time.monotonic()
                    if batch and (len(batch) >= 64 or now - last_flush >= 0.15):
                        self.q.put(("add_items_batch", gen, batch))
                        self.q.put(("scan_progress", gen, done, total_valid))
                        batch = []
                        last_flush = now
            if batch and not cancel.is_set():
                self.q.put(("add_items_batch", gen, batch))
                self.q.put(("scan_progress", gen, done, total_valid))

        if not cancel.is_set() and total_valid:
            self.q.put((
                "scan_log", gen,
                f"Восстановлен список: файлов {total_valid} (из кэша {from_cache}, проверено {len(to_scan)}) за {time.perf_counter() - t0:.1f} с",
                "",
            ))

    def add_folder(self):
        d = filedialog.askdirectory(title="Папка с GeoTIFF")
        if not d:
            return
        opts = self.get_opts()
        recursive = self.recursive.get()
        known_snap = set(self.known)
        self._spawn_scan(self._folder_worker, d, recursive, known_snap, opts)

    def _folder_worker(self, gen, cancel, root_dir: str, recursive: bool, known_snap: set[str], opts: Opts):
        t0 = time.perf_counter()
        workers = _scan_workers_for([root_dir])
        stack = [root_dir]
        total = 0
        done = 0
        batch: list[Item] = []
        last_flush = time.monotonic()
        pending = set()

        def job(path, rel, sib, sz, mt):
            if cancel.is_set():
                return None
            it = Item(path=path, rel=rel)
            scan_file(it, opts, siblings=sib, size=sz, mtime_ns=mt)
            it.state = "skip" if it.skip_reason else "queue"
            return it

        def drain(wait_all=False):
            nonlocal done, batch, last_flush, pending
            while pending:
                timeout = None if wait_all else 0.05
                done_futs, pending = cf_wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                if not done_futs:
                    break
                for fut in done_futs:
                    res = fut.result()
                    if res is not None:
                        batch.append(res)
                        done += 1
                now = time.monotonic()
                if batch and (len(batch) >= 64 or now - last_flush >= 0.15):
                    self.q.put(("add_items_batch", gen, batch))
                    self.q.put(("scan_progress", gen, done, total))
                    batch = []
                    last_flush = now
                if not wait_all and len(pending) < workers * 4:
                    break

        with ThreadPoolExecutor(max_workers=workers) as pool:
            while stack and not cancel.is_set():
                cur = stack.pop()
                subdirs: list[str] = []
                siblings: set[str] = set()
                tifs: list[tuple[str, str, int, int]] = []
                try:
                    with os.scandir(cur) as it:
                        for e in it:
                            name = e.name
                            name_lc = name.lower()
                            try:
                                if recursive and e.is_dir(follow_symlinks=False):
                                    subdirs.append(e.path)
                                elif name_lc.endswith(_SIDECAR_EXTS):
                                    siblings.add(name_lc)
                                elif name_lc.endswith((".tif", ".tiff")) and not name.endswith(TMP_SUFFIX):
                                    if e.is_file(follow_symlinks=False):
                                        st = e.stat(follow_symlinks=False)
                                        tifs.append((name_lc, e.path, st.st_size, st.st_mtime_ns))
                            except OSError:
                                pass
                except OSError:
                    continue
                if subdirs:
                    subdirs.sort(key=lambda s: os.path.basename(s).lower(), reverse=True)
                    stack.extend(subdirs)
                if not tifs:
                    continue
                tifs.sort(key=lambda x: x[0])
                for _name_lc, full_p, sz, mt in tifs:
                    if cancel.is_set():
                        break
                    ap = os.path.abspath(full_p)
                    key = os.path.normcase(ap)
                    if key in known_snap:
                        continue
                    known_snap.add(key)
                    total += 1
                    pending.add(pool.submit(job, ap, os.path.relpath(ap, root_dir), siblings, sz, mt))
                    if len(pending) >= workers * 4:
                        drain(False)
                if time.monotonic() - last_flush >= 0.25:
                    self.q.put(("scan_progress", gen, done, total))
            drain(True)

        if batch and not cancel.is_set():
            self.q.put(("add_items_batch", gen, batch))
            self.q.put(("scan_progress", gen, done, total))
        if not cancel.is_set():
            self.q.put(("scan_log", gen, f"Добавлено файлов: {done} ({time.perf_counter() - t0:.1f} с)", ""))

    def add_files(self):
        fs = filedialog.askopenfilenames(title="GeoTIFF", filetypes=[("GeoTIFF", "*.tif *.tiff"), ("Все", "*.*")])
        if fs:
            self.add_items([(p, os.path.basename(p)) for p in fs])

    def add_items(self, pairs):
        opts = self.get_opts()
        known_snap = set(self.known)
        fresh: list[tuple[str, str]] = []
        for path, rel in pairs:
            ap = os.path.abspath(path)
            key = os.path.normcase(ap)
            if key in known_snap:
                continue
            known_snap.add(key)
            fresh.append((ap, rel))
        if not fresh:
            return
        self._spawn_scan(self._items_worker, fresh, opts)

    def _items_worker(self, gen, cancel, fresh: list[tuple[str, str]], opts: Opts):
        t0 = time.perf_counter()
        by_dir: dict[str, list[tuple[str, str]]] = {}
        for ap, rel in fresh:
            by_dir.setdefault(os.path.dirname(ap), []).append((ap, rel))

        tasks: list[tuple[str, str, set[str], int | None, int | None]] = []
        for dpath in sorted(by_dir, key=str.lower):
            if cancel.is_set():
                return
            siblings, stats = _scan_dir_info(dpath)
            for ap, rel in by_dir[dpath]:
                st = stats.get(os.path.basename(ap).lower())
                if st is not None:
                    tasks.append((ap, rel, siblings, st[0], st[1]))
                else:
                    tasks.append((ap, rel, siblings, None, None))

        total = len(tasks)
        self.q.put(("scan_progress", gen, 0, total))
        workers = _scan_workers_for([x[0] for x in tasks])
        done = 0
        batch: list[Item] = []
        last_flush = time.monotonic()

        def job(args):
            ap, rel, sib, sz, mt = args
            if cancel.is_set():
                return None
            it = Item(path=ap, rel=rel)
            scan_file(it, opts, siblings=sib, size=sz, mtime_ns=mt)
            it.state = "skip" if it.skip_reason else "queue"
            return it

        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = set()
            it_args = iter(tasks)
            exhausted = False
            while pending or (not exhausted and not cancel.is_set()):
                while not exhausted and not cancel.is_set() and len(pending) < workers * 4:
                    try:
                        pending.add(pool.submit(job, next(it_args)))
                    except StopIteration:
                        exhausted = True
                        break
                if not pending:
                    break
                done_futs, pending = cf_wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    res = fut.result()
                    if res is not None:
                        batch.append(res)
                        done += 1
                now = time.monotonic()
                if batch and (len(batch) >= 64 or now - last_flush >= 0.15):
                    self.q.put(("add_items_batch", gen, batch))
                    self.q.put(("scan_progress", gen, done, total))
                    batch = []
                    last_flush = now
        if batch and not cancel.is_set():
            self.q.put(("add_items_batch", gen, batch))
            self.q.put(("scan_progress", gen, done, total))
        if not cancel.is_set():
            self.q.put(("scan_log", gen, f"Добавлено файлов: {done} ({time.perf_counter() - t0:.1f} с)", ""))

    def rescan(self):
        if self.running or self._scan_jobs:
            return
        targets = [
            it for it in self.items
            if it.state != "done" and (not it.scanned or it.comp in RECOMPRESSIBLE or it.comp == "?")
        ]
        if not targets:
            return
        opts = self.get_opts()
        for it in targets:
            it.scanned, it.skip_reason, it.state = False, None, "scan"
        self._spawn_scan(self._rescan_worker, targets, opts)

    def _rescan_worker(self, gen, cancel, targets: list[Item], opts: Opts):
        by_dir: dict[str, list[Item]] = {}
        for it in targets:
            by_dir.setdefault(os.path.dirname(it.path), []).append(it)
        tasks: list[tuple[Item, set[str], int | None, int | None]] = []
        for dpath in sorted(by_dir, key=str.lower):
            if cancel.is_set():
                return
            siblings, stats = _scan_dir_info(dpath)
            for it in by_dir[dpath]:
                st = stats.get(os.path.basename(it.path).lower())
                tasks.append((it, siblings, st[0], st[1]) if st is not None else (it, siblings, None, None))
        total = len(tasks)
        self.q.put(("scan_progress", gen, 0, total))
        workers = _scan_workers_for([x[0].path for x in tasks])
        done = 0
        batch: list[tuple] = []
        last_flush = time.monotonic()

        def job(args):
            it, sib, sz, mt = args
            if cancel.is_set():
                return None
            tmp = Item(path=it.path, rel=it.rel)
            scan_file(tmp, opts, siblings=sib, size=sz, mtime_ns=mt)
            return (it, tmp.size, tmp.mtime_ns, tmp.comp, tmp.ovr, tmp.skip_reason, tmp.scanned)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = set()
            it_args = iter(tasks)
            exhausted = False
            while pending or (not exhausted and not cancel.is_set()):
                while not exhausted and not cancel.is_set() and len(pending) < workers * 4:
                    try:
                        pending.add(pool.submit(job, next(it_args)))
                    except StopIteration:
                        exhausted = True
                        break
                if not pending:
                    break
                done_futs, pending = cf_wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    res = fut.result()
                    if res is not None:
                        batch.append(res)
                        done += 1
                now = time.monotonic()
                if batch and (len(batch) >= 64 or now - last_flush >= 0.15):
                    self.q.put(("rescan_batch", gen, batch))
                    self.q.put(("scan_progress", gen, done, total))
                    batch = []
                    last_flush = now
        if batch and not cancel.is_set():
            self.q.put(("rescan_batch", gen, batch))
            self.q.put(("scan_progress", gen, done, total))

    def remove_selected(self):
        if self.running or self._scan_jobs:
            return
        keep = []
        for it in self.items:
            if it.sel:
                self.known.discard(os.path.normcase(it.path))
            else:
                keep.append(it)
        self.items = keep
        self.refresh()

    def remove_done(self):
        """Убрать из списка уже сжатые файлы (сжатые сейчас и те, что уже были с Deflate)."""
        if self.running or self._scan_jobs:
            return
        keep = []
        for it in self.items:
            if it.state == "done" or (it.state == "skip" and it.skip_reason == "уже Deflate"):
                self.known.discard(os.path.normcase(it.path))
            else:
                keep.append(it)
        n = len(self.items) - len(keep)
        self.items = keep
        self.stats.update(done_bytes=0, total_bytes=0, n_done=0, total=0)   # итоги прошлого прогона больше не нужны
        self.write(f"Убрано сжатых файлов из списка: {n}")
        self.refresh()

    def clear(self):
        if self.running:
            return
        self._cancel_scans()
        self.items.clear()
        self.known.clear()
        self.stats.update(done_bytes=0, total_bytes=0, n_done=0, total=0)
        self.refresh()

    def sort_by(self, key):
        if self.running or self._scan_jobs:
            return
        self.sort_rev = (not self.sort_rev) if self.sort_key == key else False
        self.sort_key = key
        order = {"scan": 0, "queue": 1, "work": 2, "done": 3, "skip": 4, "error": 5}
        fn = {
            "idx": lambda i: 0, "name": lambda i: os.path.basename(i.path).lower(), "comp": lambda i: i.comp,
            "ovr": lambda i: i.ovr, "size": lambda i: i.size, "new": lambda i: i.new_size,
            "gain": lambda i: (1 - i.new_size / i.size) if i.state == "done" and i.size else -1,
            "bar": lambda i: i.size, "status": lambda i: order[i.state],
        }[key]
        self.items.sort(key=fn, reverse=self.sort_rev)
        self.refresh()

    # ---- запуск
    def start(self):
        if self.running:
            return
        if self._scan_jobs or self.scanning:
            messagebox.showinfo("Deflator", "Подождите, идёт сканирование файлов.")
            return
        opts = self.get_opts()
        if opts.mode == "folder":
            if not opts.outdir:
                messagebox.showwarning("Deflator", "Укажите папку для результатов.")
                return
            os.makedirs(opts.outdir, exist_ok=True)
        todo = [it for it in self.items if it.scanned and not it.skip_reason and it.state in ("queue", "error")]
        if not todo:
            messagebox.showinfo("Deflator", "Нет файлов, подходящих для сжатия.")
            return
        if opts.mode == "replace" and not opts.backup:
            if not messagebox.askyesno(
                "Deflator",
                f"Будет заменено оригиналов: {len(todo)}.\nОригинал удаляется только после успешной проверки копии.\n"
                "Файлы, открытые в других программах (QGIS, ArcGIS...), заменить не удастся - закройте проекты.\n\nПродолжить?",
            ):
                return
        self.cancel.clear()
        self.running = True
        for it in todo:
            it.state, it.msg, it.prog, it.phase = "queue", "", 0.0, ""
        self.t_run = time.time()
        self._set_running_ui()
        self.stats = dict(ok=0, err=0, skip=0, old=0, new=0, done_bytes=0, total=len(todo),
                          total_bytes=max(1, sum(it.size for it in todo)), n_done=0)
        self.period = dict(ok=0, err=0, skip=0, old=0, new=0)
        self.wait_text = ""
        self.cur_mode = opts.mode
        self.cur_win = (opts.win_start, opts.win_end) if opts.win_on else None
        workers = max(1, min(64, self.v_workers.get()))
        avail, per = free_ram_mb(), mem_per_worker_mb(todo, opts)
        if avail > 0 and per > 0:
            fit = max(1, int(avail * 0.75 // per))
            if fit < workers:
                workers = fit
                self.write(f"Ограничение по памяти: параллельность снижена до {workers} "
                           f"(свободно {avail:.0f} МБ, ≈{per:.0f} МБ на файл)")
        wtxt = f", окно {opts.win_start:02d}:00–{opts.win_end:02d}:00" if self.cur_win else ""
        self.write(f"Старт: {len(todo)} файлов, параллельно {workers}, уровень Deflate {opts.zlevel}{wtxt}")
        self.journal(f"=== Старт: файлов {len(todo)}, параллельно {workers}, Deflate {opts.zlevel}{wtxt} ===")
        threading.Thread(target=self._run, args=(todo, opts, workers, self.cur_win), daemon=True).start()
        self.refresh()

    def _run(self, todo, opts, workers, win):
        """Подаёт файлы в пул, работая только внутри окна часов (win) — между окнами ждёт.
        Файлы, занятые другими программами, после прогона повторяются один раз через минуту."""
        done_q: queue.Queue = queue.Queue()

        def job(it):
            if self.cancel.is_set():
                done_q.put((it, {"status": "cancel", "old": it.size, "new": it.size, "msg": "отменено"}))
                return
            self.q.put(("work", it))
            done_q.put((it, process_file(it, opts, self.cancel)))

        def opened() -> bool:
            return win is None or in_window(time.localtime().tm_hour, *win)

        def run_batch(batch) -> list:
            """Прогоняет batch; возвращает файлы, не обработанные из-за блокировки."""
            pending = list(batch)
            in_flight = 0
            locked = []
            period_open = False
            close_reported = False
            with ThreadPoolExecutor(max_workers=workers) as pool:
                while (pending or in_flight) and not self.cancel.is_set():
                    if opened():
                        if not period_open:
                            period_open, close_reported = True, False
                            self.q.put(("period_open",))
                        while pending and in_flight < workers:
                            it = pending.pop(0)
                            in_flight += 1
                            pool.submit(job, it)
                    else:
                        if period_open and in_flight == 0 and not close_reported:
                            close_reported = True
                            self.q.put(("period_end",))
                        if pending and in_flight == 0:
                            self.q.put(("waiting", f"Ожидание окна {win[0]:02d}:00–{win[1]:02d}:00"))
                    try:
                        it, res = done_q.get(timeout=1.0)
                        in_flight -= 1
                        if res.get("locked"):
                            locked.append(it)
                        self.q.put(("result", it, res))
                    except queue.Empty:
                        pass
                while in_flight:  # отмена: дождаться файлов, которые уже в работе
                    it, res = done_q.get()
                    in_flight -= 1
                    self.q.put(("result", it, res))
            return locked

        locked = run_batch(todo)
        if locked and not self.cancel.is_set():
            self.q.put(("retry_reset", locked))
            self.q.put(("waiting", f"Повтор через 1 мин: заблокированных файлов {len(locked)}"))
            for _ in range(60):
                if self.cancel.is_set():
                    break
                time.sleep(1)
            self.q.put(("waiting", ""))
            if not self.cancel.is_set():
                run_batch(locked)
        self.q.put(("finished",))

    def stop(self):
        if not self.running:
            return
        self.cancel.set()
        self.btn_stop.config(state="disabled")
        self.write("Остановка: дожидаемся файлов, которые уже в работе…")

    # ---- события из потоков
    def pump(self):
        dirty = False
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "scanned":
                    self.scanning = max(0, self.scanning - 1)
                    it = msg[1]
                    if it.state != "done":
                        if it.skip_reason:
                            it.state = "skip"
                        else:
                            it.state, it.msg = "queue", ""
                    dirty = True
                elif kind == "add_items_batch":
                    if msg[1] == self._scan_gen:
                        for it in msg[2]:
                            key = os.path.normcase(os.path.abspath(it.path))
                            if key in self.known:
                                continue
                            self.known.add(key)
                            self.items.append(it)
                        dirty = True
                elif kind == "rescan_batch":
                    if msg[1] == self._scan_gen:
                        for it, size, mtime_ns, comp, ovr, skip_reason, scanned in msg[2]:
                            if it.state != "done":
                                it.size = size
                                it.mtime_ns = mtime_ns
                                it.comp = comp
                                it.ovr = ovr
                                it.skip_reason = skip_reason
                                it.scanned = scanned
                                if skip_reason:
                                    it.state = "skip"
                                else:
                                    it.state, it.msg = "queue", ""
                        dirty = True
                elif kind == "scan_progress":
                    if msg[1] == self._scan_gen:
                        self._scan_done, self._scan_total = msg[2], msg[3]
                        dirty = True
                elif kind == "scan_log":
                    if msg[1] == self._scan_gen:
                        self.write(msg[2], msg[3] or None)
                elif kind == "scan_job_done":
                    if msg[1] == self._scan_gen:
                        self._scan_jobs = max(0, self._scan_jobs - 1)
                        if not self._scan_jobs:
                            self._scan_total = 0
                            self._scan_done = 0
                        dirty = True
                elif kind == "work":
                    msg[1].state = "work"
                    dirty = True
                elif kind == "result":
                    self.on_result(msg[1], msg[2])
                    dirty = True
                elif kind == "waiting":
                    self.wait_text = msg[1]
                    dirty = True
                elif kind == "retry_reset":
                    for it in msg[1]:  # откат статистики ошибки: файл уйдёт на повтор
                        it.state = "queue"
                        self.stats["n_done"] -= 1
                        self.stats["done_bytes"] -= it.size
                        self.stats["err"] -= 1
                    self.write(f"Файлы, занятые другими программами ({len(msg[1])}), будут повторены через 1 минуту")
                    dirty = True
                elif kind == "period_open":
                    self.wait_text = ""
                    self.on_period_open()
                    dirty = True
                elif kind == "period_end":
                    self.wait_text = ""
                    self.on_period_end()
                    dirty = True
                elif kind == "bench":
                    self.on_bench(msg[1])
                    dirty = True
                elif kind == "finished":
                    self.on_finished()
                    dirty = True
        except queue.Empty:
            pass
        if self.running:
            self.anim += 1
            self.table.redraw()
            if not dirty:
                self._progress_ui()
        elif self._scan_jobs and not dirty:
            self._progress_ui()
        if dirty:
            self.refresh()
        self.root.after(100, self.pump)

    def on_result(self, it, r):
        s, p = self.stats, self.period
        s["n_done"] += 1
        s["done_bytes"] += it.size
        st = r["status"]
        it.prog, it.phase = 0.0, ""
        name = os.path.basename(it.path)
        it.msg = r.get("msg", "")
        if st == "ok":
            s["ok"] += 1
            s["old"] += r["old"]
            s["new"] += r["new"]
            p["ok"] += 1
            p["old"] += r["old"]
            p["new"] += r["new"]
            it.state, it.new_size = "done", r["new"]
            if r.get("mode", getattr(self, "cur_mode", "replace")) == "replace":
                it.comp = "DEFLATE"
                it.skip_reason = "уже Deflate"
                it.mtime_ns = r.get("new_mtime_ns", it.mtime_ns)
            gain = round(100 * (1 - r["new"] / r["old"])) if r["old"] else 0
            self.write(f"{name}: {fmtr(r['old'])} → {fmtr(r['new'])} (−{gain}%)", "ok")
            self.journal(f"OK   {it.path}  {fmtr(r['old'])} → {fmtr(r['new'])}  (−{gain}%)")
        elif st == "error":
            s["err"] += 1
            p["err"] += 1
            it.state = "error"
            self.write(f"{name}: {r['msg']}", "err")
            self.journal(f"ERR  {it.path}  {r['msg']}")
        elif st == "cancel":
            it.state = "queue"
        else:
            s["skip"] += 1
            p["skip"] += 1
            it.state, it.skip_reason = "skip", r["msg"]
            self.write(f"{name}: {r['msg']}")
            self.journal(f"SKIP {it.path}  {r['msg']}")

    def on_period_open(self):
        self.period = dict(ok=0, err=0, skip=0, old=0, new=0)
        if self.cur_win:
            self.write(f"Окно {self.cur_win[0]:02d}:00–{self.cur_win[1]:02d}:00 открыто, продолжаю")
            self.journal(f"--- Окно открыто, продолжение ---")

    def on_period_end(self):
        s, p = self.stats, self.period
        left = s["total"] - s["n_done"]
        saved = p["old"] - p["new"]
        pct = 100 * saved / p["old"] if p["old"] else 0
        win_txt = f"{self.cur_win[0]:02d}:00–{self.cur_win[1]:02d}:00" if self.cur_win else ""
        self.write(f"Период завершён: за период {p['ok']} файлов, освобождено {fmtr(saved)} (−{pct:.0f}%), "
                   f"осталось необработанных: {left} из {s['total']}")
        self.journal(f"--- Период завершён: файлов {p['ok']} (ошибок {p['err']}, пропущено {p['skip']}), "
                     f"было {fmtr(p['old'])}, стало {fmtr(p['new'])}, освобождено {fmtr(saved)} ({pct:.0f}%), "
                     f"осталось {left} из {s['total']} ---")
        flash_window(self.root)
        lines = [
            f"Обработано за период: {p['ok']} файлов (ошибок: {p['err']}, пропущено: {p['skip']})",
            f"Объём: {fmtr(p['old'])} → {fmtr(p['new'])}",
            f"Освобождено: {fmtr(saved)}  (−{pct:.0f}%)",
            f"Осталось необработанных: {left} из {s['total']}",
            f"Следующее окно: {win_txt} — обработка продолжится автоматически.",
        ]
        self.show_banner("Период активности завершён", lines)

    def on_finished(self):
        s = self.stats
        saved = s["old"] - s["new"]
        pct = 100 * saved / s["old"] if s["old"] else 0
        left = s["total"] - s["n_done"]
        stopped = self.cancel.is_set()
        self.write(f"Готово. Успешно: {s['ok']}, ошибок: {s['err']}, пропущено: {s['skip']}. "
                   f"Было {fmtr(s['old'])}, стало {fmtr(s['new'])}, сэкономлено {fmtr(saved)} ({pct:.0f}%)")
        self.journal(f"=== {'Остановлено' if stopped else 'Готово'}: успешно {s['ok']}, ошибок {s['err']}, "
                     f"пропущено {s['skip']}. Было {fmtr(s['old'])}, стало {fmtr(s['new'])}, "
                     f"сэкономлено {fmtr(saved)} ({pct:.0f}%), осталось {left} ===")
        self.running = False
        self._set_running_ui()
        self.refresh()
        self.save_config()
        flash_window(self.root)
        if self.close_after:
            self.root.destroy()
            return
        lines = [
            f"Обработано: {s['n_done']} из {s['total']} файлов "
            f"(успешно {s['ok']}, ошибок {s['err']}, пропущено {s['skip']})",
            f"Объём: {fmtr(s['old'])} → {fmtr(s['new'])}",
            f"Освобождено: {fmtr(saved)}  (−{pct:.0f}%)",
        ]
        if left:
            lines.append(f"Осталось необработанных: {left} из {s['total']}")
        self.show_banner("Задача остановлена" if stopped else "Задача завершена", lines)

    def on_close(self):
        self.save_config()
        self._cancel_scans()
        if self.running:
            self.close_after = True
            self.stop()
            messagebox.showinfo("Deflator", "Обработка остановится после текущих файлов, затем окно закроется.\n"
                                            "Оригиналы не пострадают: подмена происходит только после проверки.")
            return
        self.root.destroy()


def selftest(out_path: str) -> int:
    """Проверка собранного exe: GDAL/PROJ на месте, сжатие + проверка работают. Результат пишется в файл."""
    import tempfile
    from rasterio.transform import from_origin
    lines, rc, d = [], 0, None
    try:
        d = tempfile.mkdtemp(prefix="deflator_selftest_")
        p = os.path.join(d, "t.tif")
        data = (np.arange(256 * 256).reshape(256, 256) % 251).astype("int16")
        with rasterio.open(p, "w", driver="GTiff", width=256, height=256, count=1, dtype="int16", crs="EPSG:32637",
                           transform=from_origin(5e5, 6e6, 10, 10), tiled=True, blockxsize=128, blockysize=128) as dst:
            dst.write(data[None])
            dst.build_overviews([2, 4])
        item = Item(path=p, rel="t.tif")
        scan_file(item, Opts())
        res = process_file(item, Opts(), threading.Event())
        with rasterio.open(p) as src:
            ok = (src.tags(ns="IMAGE_STRUCTURE").get("COMPRESSION") == "DEFLATE" and src.crs.to_epsg() == 32637
                  and src.overviews(1) == [2, 4] and np.array_equal(src.read(1), data))
        gdal_osr_ok = _get_gdal_lib() is not None
        lines += [f"version={__version__}", f"gdal={rasterio.__gdal_version__}", f"gdal_osr_ok={gdal_osr_ok}",
                  f"result={res['status']} {res.get('msg', '')}", f"roundtrip_ok={ok}"]
        rc = 0 if res["status"] in ("ok", "skip") and ok and gdal_osr_ok else 1
    except Exception:  # noqa: BLE001
        lines.append(traceback.format_exc())
        rc = 2
    finally:
        if d:
            shutil.rmtree(d, ignore_errors=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + f"\nexit={rc}\n")
    return rc


def main():
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        raise SystemExit(selftest(sys.argv[2]))
    try:  # чёткий текст на HiDPI
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
