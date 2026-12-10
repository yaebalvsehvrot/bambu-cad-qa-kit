#!/usr/bin/env python3
"""
Bambu P1S — Автоматический учёт филамента, синхронизация inventory.md и авто-коммиты в Git.

Источники правды:
  - data/spools.json          — текущее состояние всех катушек (FIL-XX) и их привязка к слотам AMS / RFID
  - data/filament_ledger.jsonl — append-only журнал всех операций (покупки, печати, возвраты при стопе, калибровка весами)
  - data/print_cache.json     — кэш метаданных слайсов (.gcode.3mf) и активной печати + защита от двойного списания
  - inventory.md              — человекочитаемая таблица для Obsidian (автоматически синхронизируется)

Ноль внешних зависимостей (только стандартная библиотека Python 3).
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import glob
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SPOOLS_PATH = DATA_DIR / "spools.json"
LEDGER_PATH = DATA_DIR / "filament_ledger.jsonl"
CACHE_PATH = DATA_DIR / "print_cache.json"
OBSERVER_STATE_PATH = DATA_DIR / "observer_state.json"
INVENTORY_PATH = ROOT / "inventory.md"
MODELS_DIR = ROOT / "models"
LOCK_PATH = ROOT / ".git" / "bambu_filament.lock"

TABLE_START = "<!-- FILAMENT_TABLE_START -->"
TABLE_END = "<!-- FILAMENT_TABLE_END -->"

DEFAULT_PURGE_G = 1.0
DEDUPE_WINDOW_SEC = 60.0
OBSERVER_ALIVE_TTL_SEC = 90.0


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _today_ru() -> str:
    return dt.datetime.now().strftime("%d.%m.%Y")


def _fmt_int_space(val: float) -> str:
    n = int(round(val))
    return f"{n:,}".replace(",", " ")


def _fmt_g(val: float) -> str:
    if abs(val - round(val)) < 0.05:
        return f"{int(round(val))} г"
    return f"{val:.1f} г"


def _fmt_rub(val: float) -> str:
    if abs(val - round(val)) < 0.05:
        return f"{_fmt_int_space(val)} ₽"
    return f"{val:.2f} ₽"


def _norm_hex(color: str) -> str:
    if not color:
        return ""
    c = color.strip().lstrip("#").upper()
    if len(c) == 8:  # RRGGBBAA from Bambu AMS
        c = c[:6]
    return f"#{c}" if len(c) == 6 else ""


def _is_valid_rfid(uid) -> bool:
    if not uid:
        return False
    s = str(uid).strip().upper()
    return bool(s) and set(s) != {"0"}


@contextlib.contextmanager
def state_lock():
    lock_file = LOCK_PATH if LOCK_PATH.parent.exists() else (DATA_DIR / ".filament.lock")
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def load_spools() -> dict:
    if not SPOOLS_PATH.exists():
        return {"version": 1, "startup_purge_g": DEFAULT_PURGE_G, "spools": []}
    with open(SPOOLS_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_spools(data: dict):
    _atomic_write_json(SPOOLS_PATH, data)


def load_cache() -> dict:
    if not CACHE_PATH.exists():
        return {"files": {}, "active_print": None, "processed_keys": []}
    with open(CACHE_PATH, "r", encoding="utf-8") as fh:
        d = json.load(fh)
    d.setdefault("files", {})
    d.setdefault("active_print", None)
    d.setdefault("processed_keys", [])
    return d


def save_cache(data: dict):
    # Keep processed_keys bounded
    if len(data.get("processed_keys", [])) > 200:
        data["processed_keys"] = data["processed_keys"][-200:]
    _atomic_write_json(CACHE_PATH, data)


def append_ledger(entry: dict):
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LEDGER_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_ledger(limit: int = 20) -> list:
    if not LEDGER_PATH.exists():
        return []
    with open(LEDGER_PATH, "r", encoding="utf-8") as fh:
        lines = [ln.strip() for ln in fh if ln.strip()]
    out = []
    for ln in lines[-limit:]:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            pass
    return out


# ---------------------------------------------------------------------------
# Парсер .gcode.3mf / .gcode (точный вес филамента по слотам из слайсера)
# ---------------------------------------------------------------------------
def parse_3mf_filament(path: str, plate: int = 1) -> dict:
    """Извлекает вес пластика (г), длину (м), цвета и время печати из .gcode.3mf или .gcode."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Файл не найден: {path}")

    result = {
        "local_path": str(p.resolve()),
        "basename": p.name,
        "mtime": p.stat().st_mtime,
        "size_bytes": p.stat().st_size,
        "plates": {},
    }

    if p.suffix.lower() == ".gcode":
        text = p.read_text(encoding="utf-8", errors="ignore")[:65536]
        w = _grab_float(r";\s*total filament weight \[g\]\s*:\s*([\d.]+)", text)
        l_mm = _grab_float(r";\s*total filament length \[mm\]\s*:\s*([\d.]+)", text)
        t_str = _grab_str(r";\s*total estimated time:\s*(.+)", text)
        result["plates"]["1"] = {
            "plate": 1,
            "total_weight_g": round(w or 0.0, 2),
            "prediction_sec": _parse_duration_sec(t_str),
            "objects": [p.stem],
            "filaments": [
                {
                    "id": 1,
                    "type": _grab_str(r";\s*filament_type\s*=\s*([^\n;,]+)", text) or "",
                    "color": _norm_hex(_grab_str(r";\s*filament_colour\s*=\s*([^\n;,]+)", text) or ""),
                    "used_g": round(w or 0.0, 2),
                    "used_m": round((l_mm or 0.0) / 1000.0, 2),
                }
            ] if w else [],
        }
        return result

    with zipfile.ZipFile(p, "r") as z:
        names = set(z.namelist())
        if "Metadata/slice_info.config" in names:
            xml_text = z.read("Metadata/slice_info.config").decode("utf-8", errors="ignore")
            result["plates"].update(_parse_slice_info_xml(xml_text))

        # Fallback: parse gcode header if slice_info.config didn't give plate data
        gcode_name = f"Metadata/plate_{int(plate)}.gcode"
        if str(plate) not in result["plates"] and gcode_name in names:
            header = z.read(gcode_name).decode("utf-8", errors="ignore")[:65536]
            w = _grab_float(r";\s*total filament weight \[g\]\s*:\s*([\d.]+)", header)
            l_mm = _grab_float(r";\s*total filament length \[mm\]\s*:\s*([\d.]+)", header)
            t_str = _grab_str(r";\s*total estimated time:\s*(.+)", header)
            if w is not None:
                result["plates"][str(plate)] = {
                    "plate": int(plate),
                    "total_weight_g": round(w, 2),
                    "prediction_sec": _parse_duration_sec(t_str),
                    "objects": [p.stem],
                    "filaments": [{"id": 1, "type": "", "color": "", "used_g": round(w, 2), "used_m": round((l_mm or 0.0) / 1000.0, 2)}],
                }

    return result


def _parse_xml_attrs(tag_body: str) -> dict:
    return {m.group(1): m.group(2) for m in re.finditer(r'([a-zA-Z0-9_:-]+)="([^"]*)"', tag_body)}


def _parse_slice_info_xml(xml_text: str) -> dict:
    """Pure-Python парсер Metadata/slice_info.config без зависимости от C-библиотеки pyexpat."""
    plates = {}
    for plate_match in re.finditer(r"<plate\b[^>]*>(.*?)</plate>", xml_text, re.S):
        block = plate_match.group(1)
        meta = {}
        for m in re.finditer(r"<metadata\b([^>]*)/?>", block):
            attrs = _parse_xml_attrs(m.group(1))
            if "key" in attrs:
                meta[attrs["key"]] = attrs.get("value", "")

        idx = int(meta.get("index", "1") or "1")
        total_w = float(meta.get("weight", "0") or 0.0)
        pred_sec = int(float(meta.get("prediction", "0") or 0))

        objects = []
        for m in re.finditer(r"<object\b([^>]*)/?>", block):
            attrs = _parse_xml_attrs(m.group(1))
            if attrs.get("skipped", "false").lower() != "true" and attrs.get("name"):
                objects.append(attrs["name"])

        fils = []
        for m in re.finditer(r"<filament\b([^>]*)/?>", block):
            attrs = _parse_xml_attrs(m.group(1))
            ug = float(attrs.get("used_g", "0") or 0.0)
            um = float(attrs.get("used_m", "0") or 0.0)
            if ug <= 0 and um <= 0:
                continue
            fils.append({
                "id": int(attrs.get("id", len(fils) + 1)),
                "type": (attrs.get("type") or "").strip(),
                "color": _norm_hex(attrs.get("color") or ""),
                "used_g": round(ug, 2),
                "used_m": round(um, 2),
                "used_for_object": attrs.get("used_for_object", "true") == "true",
                "used_for_support": attrs.get("used_for_support", "false") == "true",
            })
        if not fils and total_w > 0:
            fils.append({"id": 1, "type": "", "color": "", "used_g": round(total_w, 2), "used_m": 0.0})

        plates[str(idx)] = {
            "plate": idx,
            "total_weight_g": round(total_w or sum(x["used_g"] for x in fils), 2),
            "prediction_sec": pred_sec,
            "objects": objects,
            "filaments": fils,
        }
    return plates


def parse_gcode_header_text(text: str, basename: str = "unknown.gcode", plate: int = 1) -> dict:
    """Парсит заголовок G-code (первые ~64 КБ) — поддерживает и одноцветные, и многоцветные списки через запятую."""
    w_raw = _grab_str(r";\s*total filament weight \[g\]\s*:\s*([^\n]+)", text) or ""
    l_raw = _grab_str(r";\s*total filament length \[mm\]\s*:\s*([^\n]+)", text) or ""
    t_str = _grab_str(r";\s*total estimated time:\s*(.+)", text)
    types_raw = _grab_str(r";\s*filament_type\s*=\s*([^\n]+)", text) or ""
    colors_raw = _grab_str(r";\s*filament_colour\s*=\s*([^\n]+)", text) or ""

    weights = []
    for tok in re.split(r"[,;\s]+", w_raw.strip()):
        try:
            weights.append(float(tok))
        except ValueError:
            pass
    lengths = []
    for tok in re.split(r"[,;\s]+", l_raw.strip()):
        try:
            lengths.append(float(tok))
        except ValueError:
            pass
    types = [x.strip() for x in re.split(r"[;,]", types_raw) if x.strip()]
    colors = [_norm_hex(x) for x in re.split(r"[;,]", colors_raw) if x.strip()]

    fils = []
    for idx, w in enumerate(weights):
        if w <= 0:
            continue
        fils.append({
            "id": idx + 1,
            "type": types[idx] if idx < len(types) else (types[0] if types else ""),
            "color": colors[idx] if idx < len(colors) else "",
            "used_g": round(w, 2),
            "used_m": round((lengths[idx] if idx < len(lengths) else 0.0) / 1000.0, 2),
        })

    return {
        "local_path": "",
        "basename": basename,
        "mtime": time.time(),
        "size_bytes": len(text),
        "plates": {
            str(plate): {
                "plate": int(plate),
                "total_weight_g": round(sum(x["used_g"] for x in fils), 2),
                "prediction_sec": _parse_duration_sec(t_str),
                "objects": [Path(basename).stem],
                "filaments": fils,
            }
        } if fils else {},
    }


def is_observer_alive(max_age_sec: float = OBSERVER_ALIVE_TTL_SEC) -> bool:
    """Проверяет, работает ли сейчас фоновый демон scripts/bambu_observer.py."""
    if not OBSERVER_STATE_PATH.exists():
        return False
    try:
        st = json.loads(OBSERVER_STATE_PATH.read_text(encoding="utf-8"))
        hb = float(st.get("last_heartbeat", 0.0))
        if (time.time() - hb) > max_age_sec:
            return False
        pid = int(st.get("pid", 0))
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return bool(st.get("connected", False))
    except Exception:
        return False


def save_ams_mapping_hint(filename: str, plate: int = 1, use_ams: bool = True, ams_mapping=None):
    """Сохраняет подсказку ams_mapping от bambu_start_print для фонового observer-демона."""
    fname = os.path.basename((filename or "").lstrip("/"))
    if not fname:
        return
    with state_lock():
        cache = load_cache()
        hints = cache.setdefault("mapping_hints", {})
        hints[fname] = {
            "plate": int(plate),
            "use_ams": bool(use_ams),
            "ams_mapping": list(ams_mapping) if ams_mapping is not None else None,
            "ts": time.time(),
        }
        # Keep hints small
        if len(hints) > 50:
            oldest = sorted(hints.items(), key=lambda kv: kv[1].get("ts", 0))[:-50]
            for k, _ in oldest:
                hints.pop(k, None)
        save_cache(cache)


def cache_slice_info(remote_name: str, info: dict):
    """Кладёт разобранные метаданные слайса (в т.ч. скачанные с SD-карты по FTPS) в print_cache.json."""
    fname = os.path.basename((remote_name or "").lstrip("/"))
    if not fname or not info or not info.get("plates"):
        return
    with state_lock():
        cache = load_cache()
        cache["files"][fname] = info
        save_cache(cache)


def _grab_str(pattern: str, text: str):
    m = re.search(pattern, text)
    return m.group(1).strip() if m else None


def _grab_float(pattern: str, text: str):
    s = _grab_str(pattern, text)
    if s is None:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_duration_sec(text: str) -> int:
    if not text:
        return 0
    sec = 0
    for val, unit in re.findall(r"(\d+)\s*([dhms])", text.lower()):
        n = int(val)
        if unit == "d":
            sec += n * 86400
        elif unit == "h":
            sec += n * 3600
        elif unit == "m":
            sec += n * 60
        elif unit == "s":
            sec += n
    return sec


def index_3mf(local_path: str, remote_name: str = None, extra_aliases: list = None) -> dict:
    """Индексирует .gcode.3mf в data/print_cache.json (привязка remote_name -> веса филаментов)."""
    info = parse_3mf_filament(local_path)
    with state_lock():
        cache = load_cache()
        keys = {Path(local_path).name}
        if remote_name:
            keys.add(os.path.basename(remote_name.lstrip("/")))
        for al in (extra_aliases or []):
            if al:
                keys.add(os.path.basename(al.lstrip("/")))
        for k in keys:
            cache["files"][k] = info
        save_cache(cache)
    return info


def scan_models() -> list:
    """Индексирует все локальные .gcode.3mf / .gcode из папки models/."""
    indexed = []
    if not MODELS_DIR.exists():
        return indexed
    patterns = [str(MODELS_DIR / "**" / "*.gcode.3mf"), str(MODELS_DIR / "**" / "*.gcode")]
    found = []
    for pat in patterns:
        found.extend(glob.glob(pat, recursive=True))
    for path in sorted(set(found)):
        try:
            info = index_3mf(path)
            indexed.append(info)
        except Exception:
            pass
    return indexed


def _find_slice_info(filename: str, plate: int = 1, local_path: str = None, cache: dict = None):
    fname = os.path.basename((filename or "").lstrip("/"))
    if local_path and os.path.isfile(local_path):
        info = parse_3mf_filament(local_path, plate=plate)
        return info, info["plates"].get(str(plate)) or next(iter(info["plates"].values()), None)

    if cache is None:
        cache = load_cache()

    if fname in cache.get("files", {}):
        info = cache["files"][fname]
        # Re-parse if local file was updated on disk
        lp = info.get("local_path")
        if lp and os.path.isfile(lp) and os.path.getmtime(lp) != info.get("mtime"):
            info = parse_3mf_filament(lp, plate=plate)
            cache["files"][fname] = info
        return info, info.get("plates", {}).get(str(plate)) or next(iter(info.get("plates", {}).values()), None)

    # Search models/ directory by exact filename
    if MODELS_DIR.exists():
        for cand in MODELS_DIR.rglob(fname):
            if cand.is_file():
                info = parse_3mf_filament(str(cand), plate=plate)
                cache["files"][fname] = info
                return info, info.get("plates", {}).get(str(plate)) or next(iter(info.get("plates", {}).values()), None)

    return None, None


# ---------------------------------------------------------------------------
# Сопоставление слотов AMS / RFID с катушками FIL-XX
# ---------------------------------------------------------------------------
def _extract_ams_trays(ams_units: list) -> dict:
    """Возвращает dict slot_number (1..4) -> tray telemetry dict."""
    trays_by_slot = {}
    for unit in (ams_units or []):
        for t in (unit.get("trays") or []):
            snum = t.get("slot_number")
            if snum is not None:
                trays_by_slot[int(snum)] = t
    return trays_by_slot


def sync_ams_rfid(spools_data: dict, ams_units: list) -> list:
    """Обновляет ams_slot у катушек с известным RFID, если их переставили в другой слот AMS."""
    changes = []
    if not ams_units:
        return changes
    trays = _extract_ams_trays(ams_units)
    rfid_to_slot = {}
    for snum, t in trays.items():
        uid = t.get("tag_uid")
        if _is_valid_rfid(uid):
            rfid_to_slot[str(uid).strip().upper()] = snum

    if not rfid_to_slot:
        return changes

    for sp in spools_data["spools"]:
        uid = sp.get("rfid_uid")
        if _is_valid_rfid(uid):
            u = str(uid).strip().upper()
            if u in rfid_to_slot:
                new_slot = rfid_to_slot[u]
                if sp.get("ams_slot") != new_slot or sp.get("status") != "in_ams":
                    old_slot = sp.get("ams_slot")
                    sp["ams_slot"] = new_slot
                    sp["status"] = "in_ams"
                    changes.append(f"{sp['id']}: Слот {old_slot} -> Слот {new_slot} (RFID)")
    return changes


def resolve_spool(
    spools_data: dict,
    filament_item: dict,
    use_ams: bool = True,
    ams_mapping: list = None,
    ams_units: list = None,
):
    """Определяет (spool_dict | None, target_slot, match_reason)."""
    fid = int(filament_item.get("id", 1))
    f_type = (filament_item.get("type") or "").upper()
    f_color = _norm_hex(filament_item.get("color") or "")

    target_slot = None
    if not use_ams:
        target_slot = "external"
    elif ams_mapping is not None and (fid - 1) < len(ams_mapping):
        raw_tray = int(ams_mapping[fid - 1])
        if raw_tray == -1:
            return None, None, "skipped_by_ams_mapping"
        elif raw_tray == 254:
            target_slot = "external"
        elif 0 <= raw_tray <= 3:
            target_slot = raw_tray + 1
    else:
        # No explicit ams_mapping: try matching color+type in live AMS trays, else default slot = fid
        trays = _extract_ams_trays(ams_units or [])
        matched_slot = None
        if trays and f_type:
            for snum, t in sorted(trays.items()):
                if t.get("empty"):
                    continue
                t_type = (t.get("type") or "").upper()
                t_col = _norm_hex(t.get("color_rgba") or "")
                if t_type == f_type and (not f_color or t_col == f_color):
                    matched_slot = snum
                    break
        target_slot = matched_slot if matched_slot is not None else fid

    spools = spools_data["spools"]
    trays = _extract_ams_trays(ams_units or [])

    # 1. Exact RFID match for target AMS slot
    if isinstance(target_slot, int) and target_slot in trays:
        uid = trays[target_slot].get("tag_uid")
        if _is_valid_rfid(uid):
            u = str(uid).strip().upper()
            for sp in spools:
                if _is_valid_rfid(sp.get("rfid_uid")) and str(sp["rfid_uid"]).strip().upper() == u:
                    return sp, target_slot, "rfid"

    # 2. Match by registered ams_slot
    for sp in spools:
        if sp.get("status") in ("empty", "archived"):
            continue
        if sp.get("ams_slot") == target_slot:
            return sp, target_slot, "ams_slot"

    # 3. Fallback: match by material + color among open/in_ams spools
    if f_type and f_color:
        cands = [
            sp for sp in spools
            if sp.get("status") not in ("empty", "archived", "sealed")
            and (sp.get("material") or "").upper() == f_type
            and _norm_hex(sp.get("color_hex") or "") == f_color
        ]
        if len(cands) == 1:
            return cands[0], target_slot, "material_color"

    return None, target_slot, "unmatched"


# ---------------------------------------------------------------------------
# Синхронизация таблицы в inventory.md и авто-коммит в Git
# ---------------------------------------------------------------------------
def _format_spool_status(sp: dict) -> str:
    st = sp.get("status", "sealed")
    slot = sp.get("ams_slot")
    rem = float(sp.get("remaining_g", 0.0))
    thresh = float(sp.get("reorder_threshold_g", 0.0) or 0.0)
    notes = (sp.get("notes") or "").strip()

    low = thresh > 0 and rem < thresh
    if st == "empty" or rem <= 0.5:
        base = "⭕ Закончилась"
    elif st == "in_ams" and isinstance(slot, int):
        icon = "⚠️" if low else "✅"
        extra = f"; {notes}" if notes else ""
        base = f"{icon} В AMS (Слот {slot}{extra})"
    elif st == "external" or slot == "external":
        icon = "⚠️" if low else "✅"
        extra = f" ({notes})" if notes else ""
        base = f"{icon} Внешний держатель{extra}"
    elif st == "open":
        icon = "⚠️" if low else "✅"
        extra = f" ({notes})" if notes else ""
        base = f"{icon} Вскрыта{extra}"
    else:
        extra = f" ({notes})" if notes else " (запечатана)"
        base = f"✅ В наличии{extra}"

    if low and rem > 0.5:
        base += " — **дозаказать!**"
    return base


def render_filament_block(spools_data: dict, last_event_note: str = None) -> str:
    lines = [
        TABLE_START,
        "| ID | Бренд и тип | Цвет | Цена за кг | Всего (г) | Остаток (г) | Сушилась? | Статус |",
        "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
    ]
    by_mat = {}
    total_g = 0.0
    low_spools = []

    for sp in spools_data["spools"]:
        if sp.get("status") == "archived":
            continue
        rem = float(sp.get("remaining_g", 0.0))
        init_g = float(sp.get("initial_g", 1000.0))
        mat = sp.get("material") or "Другое"
        by_mat[mat] = by_mat.get(mat, 0.0) + rem
        total_g += rem

        thresh = float(sp.get("reorder_threshold_g", 0.0) or 0.0)
        if thresh > 0 and rem < thresh and sp.get("status") != "empty":
            low_spools.append(f"`{sp['id']}` ({sp['brand']} {sp['color']} — осталось {_fmt_g(rem)})")

        color_str = sp.get("color", "")
        chex = _norm_hex(sp.get("color_hex") or "")
        # Show hex for colored spools (skip default placeholder for standard black/white PETG unless in AMS)
        if chex and (sp.get("ams_slot") is not None or color_str not in ("Чёрный", "Белый")):
            color_disp = f"{color_str} (`{chex}`)"
        else:
            color_disp = color_str

        price = float(sp.get("price_rub", 0))
        price_str = f"{_fmt_int_space(price)} ₽"
        init_str = f"{_fmt_int_space(init_g)} г" if init_g >= 500 else f"~{_fmt_int_space(init_g)} г"
        rem_str = f"{_fmt_int_space(rem)} г" if (init_g >= 500 or sp.get("tare_g") is not None) else f"~{_fmt_int_space(rem)} г"
        if sp.get("tare_g") is not None:
            rem_str = f"**{_fmt_int_space(rem)} г**"

        lines.append(
            f"| {sp['id']} | {sp['brand']} | {color_disp} | {price_str} | {init_str} | {rem_str} | {sp.get('dried', 'Нет')} | {_format_spool_status(sp)} |"
        )

    mat_parts = [f"{m}: {_fmt_int_space(g)} г" for m, g in by_mat.items() if g > 0.5]
    summary = f"> **Итого на складе:** {_fmt_int_space(total_g)} г ({' · '.join(mat_parts)})"
    if not last_event_note:
        recent = read_ledger(limit=1)
        if recent:
            ev = recent[-1]
            d = ev.get("delta_g", 0.0)
            sign = "+" if d > 0 else ""
            last_event_note = f"{ev.get('ts', '')[:16].replace('T', ' ')} · `{ev.get('spool_id')}` ({sign}{d:.1f} г) — {ev.get('reason', '')}"
    if last_event_note:
        summary += f"  \n> **Последняя операция:** {last_event_note}"
    lines.append("")
    lines.append(summary)

    if low_spools:
        lines.append(f"> ⚠️ **Порог дозаказа:** {', '.join(low_spools)}")

    lines.append(TABLE_END)
    return "\n".join(lines)


def sync_inventory_md(spools_data: dict = None, last_event_note: str = None) -> bool:
    if spools_data is None:
        spools_data = load_spools()
    if not INVENTORY_PATH.exists():
        return False

    text = INVENTORY_PATH.read_text(encoding="utf-8")
    block = render_filament_block(spools_data, last_event_note=last_event_note)

    if TABLE_START in text and TABLE_END in text:
        pattern = re.compile(re.escape(TABLE_START) + r".*?" + re.escape(TABLE_END), re.S)
        new_text = pattern.sub(block, text, count=1)
    else:
        # Fallback: replace markdown table right under "## 🧵 2. Сырьё — филамент"
        pattern = re.compile(
            r"(\| ID \| Бренд и тип \| Цвет \|.*?\n(?:\|.*?\n)+)",
            re.M,
        )
        if not pattern.search(text):
            raise RuntimeError("Не найдена таблица филамента в inventory.md")
        new_text = pattern.sub(block + "\n", text, count=1)

    # Update "> **Обновлено:** DD.MM.YYYY"
    new_text = re.sub(
        r"(>\s*\*\*Обновлено:\*\*\s*)\d{2}\.\d{2}\.\d{4}",
        rf"\g<1>{_today_ru()}",
        new_text,
        count=1,
    )

    if new_text != text:
        INVENTORY_PATH.write_text(new_text, encoding="utf-8")
        return True
    return False


def git_commit_inventory(subject: str, body: str = "") -> dict:
    """Атомарно коммитит только файлы учёта (inventory.md + data/*) без захвата чужих правок."""
    if not (ROOT / ".git").exists():
        return {"committed": False, "reason": "not_a_git_repo"}

    tracked_files = [
        p for p in [
            "inventory.md",
            "data/spools.json",
            "data/filament_ledger.jsonl",
            "data/print_cache.json",
        ]
        if (ROOT / p).exists()
    ]
    if not tracked_files:
        return {"committed": False, "reason": "no_files"}

    try:
        subprocess.run(
            ["git", "add", "--", *tracked_files],
            cwd=str(ROOT),
            check=True,
            capture_output=True,
            text=True,
        )
        diff_check = subprocess.run(
            ["git", "diff", "--cached", "--quiet", "--", *tracked_files],
            cwd=str(ROOT),
            capture_output=True,
        )
        if diff_check.returncode == 0:
            return {"committed": False, "reason": "no_changes"}

        cmd = ["git", "commit", "-m", subject]
        if body:
            cmd.extend(["-m", body])
        cmd.extend(["--", *tracked_files])

        res = subprocess.run(cmd, cwd=str(ROOT), check=True, capture_output=True, text=True)
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return {"committed": True, "sha": sha, "subject": subject, "output": res.stdout.strip()}
    except subprocess.CalledProcessError as e:
        return {"committed": False, "error": (e.stderr or e.stdout or str(e)).strip()}


# ---------------------------------------------------------------------------
# Бизнес-операции: старт печати, стоп/возврат, покупка, ручное списание, весы, AMS
# ---------------------------------------------------------------------------
def record_print_start(
    filename: str,
    plate: int = 1,
    use_ams: bool = True,
    ams_mapping: list = None,
    ams_units: list = None,
    local_path: str = None,
    purge_g: float = None,
    source: str = "mcp",
    idempotency_key: str = None,
    auto_commit: bool = True,
) -> dict:
    fname = os.path.basename((filename or "").lstrip("/"))
    now_ts = time.time()

    with state_lock():
        spools_data = load_spools()
        cache = load_cache()

        # Idempotency check (prevents double deduction when both MCP & AGY hook fire)
        for rec in reversed(cache.get("processed_keys", [])):
            if idempotency_key and rec.get("key") == idempotency_key:
                return {"status": "duplicate_skipped", "reason": "same_idempotency_key", "filename": fname}
            if (
                rec.get("filename") == fname
                and rec.get("plate") == int(plate)
                and (now_ts - float(rec.get("ts", 0))) < DEDUPE_WINDOW_SEC
            ):
                return {"status": "duplicate_skipped", "reason": "recent_same_print", "filename": fname}

        # Sync RFID slots if live telemetry was passed
        rfid_changes = sync_ams_rfid(spools_data, ams_units)

        info, plate_data = _find_slice_info(fname, plate=plate, local_path=local_path, cache=cache)
        if not plate_data or not plate_data.get("filaments"):
            save_cache(cache)
            return {
                "status": "metadata_not_found",
                "filename": fname,
                "warning": (
                    f"Не удалось найти локальный .gcode.3mf для '{fname}' в кэше или models/. "
                    f"Проиндексируй файл или спиши расход вручную через scripts/filament_tracker.py use."
                ),
            }

        eff_purge = float(spools_data.get("startup_purge_g", DEFAULT_PURGE_G) if purge_g is None else purge_g)
        deductions = []
        warnings = []
        total_deducted = 0.0
        total_cost = 0.0
        job_id = f"job_{int(now_ts)}_{fname}"
        purge_applied = False

        for f_item in plate_data["filaments"]:
            slicer_g = float(f_item.get("used_g", 0.0))
            if slicer_g <= 0:
                continue

            sp, target_slot, match_by = resolve_spool(
                spools_data, f_item, use_ams=use_ams, ams_mapping=ams_mapping, ams_units=ams_units
            )
            if match_by == "skipped_by_ams_mapping":
                continue

            item_purge = eff_purge if not purge_applied else 0.0
            purge_applied = True
            used_total = round(slicer_g + item_purge, 2)

            if sp is None:
                warnings.append(
                    f"Слот {target_slot} ({f_item.get('type')} {f_item.get('color')}) не привязан к катушке FIL-XX "
                    f"(нужно списать {used_total:.1f} г). Выполни filament_tracker.py mount."
                )
                continue

            old_rem = float(sp["remaining_g"])
            new_rem = max(0.0, round(old_rem - used_total, 2))
            sp["remaining_g"] = new_rem
            if new_rem <= 0.5:
                sp["status"] = "empty"
            elif sp.get("status") == "sealed":
                sp["status"] = "in_ams" if isinstance(target_slot, int) else "open"

            # Keep concise rolling note on spool
            short_name = Path(fname).stem.replace(".gcode", "")
            sp["notes"] = f"посл. печать: -{used_total:.1f} г ({short_name})"

            init_g = float(sp.get("initial_g") or 1000.0)
            price = float(sp.get("price_rub") or 0.0)
            cost_rub = round(used_total * price / init_g, 2) if init_g > 0 else 0.0

            total_deducted += used_total
            total_cost += cost_rub

            entry = {
                "ts": _now_iso(),
                "event": "print_start",
                "job_id": job_id,
                "spool_id": sp["id"],
                "delta_g": -used_total,
                "slicer_g": slicer_g,
                "purge_g": item_purge,
                "remaining_g": new_rem,
                "cost_rub": cost_rub,
                "file": fname,
                "plate": int(plate),
                "ams_slot": target_slot,
                "match_by": match_by,
                "reason": f"Печать {fname} (слайсер {slicer_g:.2f} г + прайм {item_purge:.1f} г)",
                "source": source,
            }
            append_ledger(entry)

            low_alert = bool(sp.get("reorder_threshold_g") and new_rem < float(sp["reorder_threshold_g"]))
            if low_alert:
                warnings.append(
                    f"ПОРА ДОЗАКАЗАТЬ {sp['id']} ({sp['brand']} {sp['color']}): осталось {new_rem:.1f} г "
                    f"(порог < {sp['reorder_threshold_g']:.0f} г)"
                )

            deductions.append({
                "spool_id": sp["id"],
                "brand": sp["brand"],
                "color": sp["color"],
                "ams_slot": target_slot,
                "match_by": match_by,
                "slicer_g": slicer_g,
                "purge_g": item_purge,
                "total_g": used_total,
                "cost_rub": cost_rub,
                "remaining_before_g": old_rem,
                "remaining_after_g": new_rem,
                "low_stock": low_alert,
            })

        cache["processed_keys"].append({
            "key": idempotency_key or job_id,
            "filename": fname,
            "plate": int(plate),
            "ts": now_ts,
        })
        cache["active_print"] = {
            "job_id": job_id,
            "filename": fname,
            "plate": int(plate),
            "started_at": _now_iso(),
            "status": "running",
            "deductions": deductions,
        }

        save_spools(spools_data)
        save_cache(cache)

        commit_res = {"committed": False, "reason": "no_deductions"}
        if deductions:
            parts = [f"-{d['total_g']:.1f} г {d['spool_id']} ({d['color']})" for d in deductions]
            rem_parts = [f"{d['spool_id']}: {d['remaining_after_g']:.0f} г" for d in deductions]
            last_note = f"{_now_iso()[:16].replace('T', ' ')} · {', '.join(parts)} — печать `{fname}`"
            sync_inventory_md(spools_data, last_event_note=last_note)

            if auto_commit:
                subject = f"inventory: {', '.join(parts)} — печать {fname} [{', '.join(rem_parts)}]"
                body_lines = [
                    f"Файл: {fname} (plate {plate})",
                    f"Источник хука: {source}",
                    f"Суммарный расход: {total_deducted:.2f} г (~{total_cost:.2f} ₽)",
                ]
                for d in deductions:
                    body_lines.append(
                        f"- {d['spool_id']} ({d['brand']} {d['color']}, слот {d['ams_slot']}): "
                        f"-{d['total_g']:.2f} г (модель {d['slicer_g']:.2f} г + прайм {d['purge_g']:.1f} г), "
                        f"остаток {d['remaining_before_g']:.1f} -> {d['remaining_after_g']:.1f} г"
                    )
                if rfid_changes:
                    body_lines.append("RFID-синхронизация слотов: " + "; ".join(rfid_changes))
                commit_res = git_commit_inventory(subject, "\n".join(body_lines))

        return {
            "status": "deducted" if deductions else "no_matching_spool",
            "job_id": job_id,
            "filename": fname,
            "total_deducted_g": round(total_deducted, 2),
            "total_cost_rub": round(total_cost, 2),
            "deductions": deductions,
            "rfid_slot_updates": rfid_changes,
            "warnings": warnings,
            "git_commit": commit_res,
        }


def record_print_stop(
    filename: str = None,
    progress_pct: float = None,
    reason: str = "Остановлена пользователем",
    source: str = "mcp",
    auto_commit: bool = True,
) -> dict:
    """Возвращает неизрасходованный пластик при досрочной остановке печати."""
    with state_lock():
        spools_data = load_spools()
        cache = load_cache()
        active = cache.get("active_print")

        if not active or active.get("status") != "running":
            return {"status": "no_active_print"}

        if filename and os.path.basename(filename.lstrip("/")) != active.get("filename"):
            return {"status": "filename_mismatch", "active": active.get("filename"), "got": filename}

        pct = float(progress_pct) if progress_pct is not None else 0.0
        pct = max(0.0, min(100.0, pct))
        remaining_frac = max(0.0, (100.0 - pct) / 100.0)

        refunds = []
        if pct < 98.0:
            spools_by_id = {sp["id"]: sp for sp in spools_data["spools"]}
            for d in active.get("deductions", []):
                sp = spools_by_id.get(d["spool_id"])
                if not sp:
                    continue
                # Стартовая продувка уже потрачена, возвращаем только недопечатанную долю слайса
                refund_g = round(float(d.get("slicer_g", 0.0)) * remaining_frac, 2)
                if refund_g <= 0.1:
                    continue
                old_rem = float(sp["remaining_g"])
                new_rem = min(float(sp["initial_g"]), round(old_rem + refund_g, 2))
                sp["remaining_g"] = new_rem
                if sp.get("status") == "empty" and new_rem > 0.5:
                    sp["status"] = "in_ams" if isinstance(sp.get("ams_slot"), int) else "open"
                sp["notes"] = f"возврат +{refund_g:.1f} г (стоп на {pct:.0f}%)"

                init_g = float(sp.get("initial_g") or 1000.0)
                price = float(sp.get("price_rub") or 0.0)
                refund_rub = round(refund_g * price / init_g, 2) if init_g > 0 else 0.0

                append_ledger({
                    "ts": _now_iso(),
                    "event": "print_stop_refund",
                    "job_id": active.get("job_id"),
                    "spool_id": sp["id"],
                    "delta_g": refund_g,
                    "remaining_g": new_rem,
                    "cost_rub": -refund_rub,
                    "file": active.get("filename"),
                    "progress_pct": pct,
                    "reason": f"Возврат при стопе {active.get('filename')} на {pct:.0f}% ({reason})",
                    "source": source,
                })
                refunds.append({
                    "spool_id": sp["id"],
                    "color": sp["color"],
                    "refund_g": refund_g,
                    "remaining_after_g": new_rem,
                })

        active["status"] = "stopped"
        active["stopped_at"] = _now_iso()
        active["progress_pct"] = pct
        save_spools(spools_data)
        save_cache(cache)

        commit_res = {"committed": False, "reason": "no_refund"}
        if refunds:
            parts = [f"+{r['refund_g']:.1f} г {r['spool_id']}" for r in refunds]
            last_note = f"{_now_iso()[:16].replace('T', ' ')} · {', '.join(parts)} — стоп `{active.get('filename')}` на {pct:.0f}%"
            sync_inventory_md(spools_data, last_event_note=last_note)
            if auto_commit:
                subject = f"inventory: {', '.join(parts)} — возврат (стоп {active.get('filename')} на {pct:.0f}%)"
                commit_res = git_commit_inventory(subject, f"Причина: {reason}\nПрогресс в момент стопа: {pct:.0f}%")

        return {
            "status": "refunded" if refunds else "stopped_no_refund",
            "filename": active.get("filename"),
            "progress_pct": pct,
            "refunds": refunds,
            "git_commit": commit_res,
        }


def record_print_completion(
    filename: str,
    outcome: str = "finished",
    progress_pct: float = 100.0,
    plate: int = 1,
    observed_trays: list = None,
    ams_units: list = None,
    slice_info: dict = None,
    purge_g: float = None,
    source: str = "observer",
    idempotency_key: str = None,
    auto_commit: bool = True,
) -> dict:
    """
    Фиксирует фактический расход пластика по завершению или остановке печати (основной метод для bambu_observer.py).
    - Если печать уже была списана при старте (через bambu_mcp / agy_hook), на finish не дублирует списание,
      а на stopped делает корректный возврат неизрасходованной доли!
    - Если печать запускалась мимо MCP (Bambu Studio / Bambu Handy / экран P1S) или при активном observer'е,
      списывает точный фактический вес: slicer_g * (progress_pct / 100) + startup_purge_g.
    """
    fname = os.path.basename((filename or "").lstrip("/"))
    pct = 100.0 if outcome == "finished" else max(0.0, min(100.0, float(progress_pct or 0.0)))
    ratio = 1.0 if outcome == "finished" else (pct / 100.0)
    now_ts = time.time()

    with state_lock():
        spools_data = load_spools()
        cache = load_cache()

        # Защита от повторной обработки того же события
        for rec in reversed(cache.get("processed_keys", [])):
            if idempotency_key and rec.get("key") == idempotency_key:
                return {"status": "duplicate_skipped", "reason": "same_idempotency_key", "filename": fname}

        # Проверяем, не списала ли эту печать ранее связка bambu_start_print (когда observer был выключен)
        active = cache.get("active_print")
        if active and active.get("status") == "running" and active.get("filename") == fname:
            if outcome == "finished":
                active["status"] = "finished"
                active["ended_at"] = _now_iso()
                cache["processed_keys"].append({"key": idempotency_key or f"fin_{int(now_ts)}_{fname}", "filename": fname, "plate": int(plate), "ts": now_ts})
                save_cache(cache)
                return {"status": "already_deducted_at_start", "filename": fname}
            else:
                # Закроем через возврат недопечатанной доли (вне state_lock нельзя рекурсивно брать lock, поэтому обработаем здесь)
                remaining_frac = max(0.0, (100.0 - pct) / 100.0)
                refunds = []
                if pct < 98.0:
                    spools_by_id = {sp["id"]: sp for sp in spools_data["spools"]}
                    for d in active.get("deductions", []):
                        sp = spools_by_id.get(d["spool_id"])
                        if not sp:
                            continue
                        refund_g = round(float(d.get("slicer_g", 0.0)) * remaining_frac, 2)
                        if refund_g <= 0.1:
                            continue
                        new_rem = min(float(sp["initial_g"]), round(float(sp["remaining_g"]) + refund_g, 2))
                        sp["remaining_g"] = new_rem
                        if sp.get("status") == "empty" and new_rem > 0.5:
                            sp["status"] = "in_ams" if isinstance(sp.get("ams_slot"), int) else "open"
                        sp["notes"] = f"возврат +{refund_g:.1f} г (стоп на {pct:.0f}%)"
                        append_ledger({
                            "ts": _now_iso(),
                            "event": "print_stop_refund",
                            "job_id": active.get("job_id"),
                            "spool_id": sp["id"],
                            "delta_g": refund_g,
                            "remaining_g": new_rem,
                            "file": fname,
                            "progress_pct": pct,
                            "reason": f"Observer: возврат при стопе {fname} на {pct:.0f}%",
                            "source": source,
                        })
                        refunds.append({"spool_id": sp["id"], "color": sp["color"], "refund_g": refund_g, "remaining_after_g": new_rem})
                active["status"] = "stopped"
                active["stopped_at"] = _now_iso()
                active["progress_pct"] = pct
                cache["processed_keys"].append({"key": idempotency_key or f"stp_{int(now_ts)}_{fname}", "filename": fname, "plate": int(plate), "ts": now_ts})
                save_spools(spools_data)
                save_cache(cache)
                commit_res = {"committed": False}
                if refunds:
                    parts = [f"+{r['refund_g']:.1f} г {r['spool_id']}" for r in refunds]
                    sync_inventory_md(spools_data, last_event_note=f"{_now_iso()[:16].replace('T', ' ')} · {', '.join(parts)} — стоп `{fname}` на {pct:.0f}%")
                    if auto_commit:
                        commit_res = git_commit_inventory(f"inventory: {', '.join(parts)} — возврат (стоп {fname} на {pct:.0f}%)")
                return {"status": "refunded_started_print", "filename": fname, "progress_pct": pct, "refunds": refunds, "git_commit": commit_res}

        # Синхронизируем RFID-слоты по живой телеметрии
        rfid_changes = sync_ams_rfid(spools_data, ams_units)

        # Берём метаданные слайса
        plate_data = None
        if slice_info and slice_info.get("plates"):
            plate_data = slice_info["plates"].get(str(plate)) or next(iter(slice_info["plates"].values()), None)
            cache["files"][fname] = slice_info
        if not plate_data:
            _, plate_data = _find_slice_info(fname, plate=plate, cache=cache)

        if not plate_data or not plate_data.get("filaments"):
            save_cache(cache)
            return {
                "status": "metadata_not_found",
                "filename": fname,
                "outcome": outcome,
                "progress_pct": pct,
                "warning": f"Не удалось получить вес пластика для '{fname}' ни локально, ни с SD-карты P1S.",
            }

        # Подбираем маппинг слотов: приоритет 1 = свежая подсказка от bambu_start_print, 2 = реально наблюдавшиеся tray_now
        use_ams = True
        ams_mapping = None
        hint = (cache.get("mapping_hints") or {}).get(fname)
        if hint and (now_ts - float(hint.get("ts", 0))) < 48 * 3600:
            use_ams = bool(hint.get("use_ams", True))
            ams_mapping = hint.get("ams_mapping")

        obs = [int(x) for x in (observed_trays or []) if str(x).isdigit() and int(x) in (0, 1, 2, 3, 254)]
        active_fils = [f for f in plate_data["filaments"] if float(f.get("used_g", 0.0)) > 0]

        if ams_mapping is None and obs:
            if obs == [254]:
                use_ams = False
            elif len(active_fils) == 1:
                # Одноцветная печать: точно знаем физический лоток, который принтер загрузил!
                max_fid = max(int(f.get("id", 1)) for f in active_fils)
                ams_mapping = [-1] * max_fid
                ams_mapping[int(active_fils[0].get("id", 1)) - 1] = obs[0]
            elif len(obs) == len(active_fils):
                # Многоцветная печать: сначала пробуем сопоставить по цвету+типу среди наблюдавшихся лотков
                trays = _extract_ams_trays(ams_units or [])
                max_fid = max(int(f.get("id", 1)) for f in active_fils)
                mapped = [-1] * max_fid
                remaining_obs = list(obs)
                for f_item in active_fils:
                    fid = int(f_item.get("id", 1))
                    ftype = (f_item.get("type") or "").upper()
                    fcol = _norm_hex(f_item.get("color") or "")
                    chosen = None
                    for t_idx in remaining_obs:
                        t_info = trays.get(t_idx + 1) or {}
                        if (t_info.get("type") or "").upper() == ftype and (not fcol or _norm_hex(t_info.get("color_rgba") or "") == fcol):
                            chosen = t_idx
                            break
                    if chosen is None and remaining_obs:
                        chosen = remaining_obs[0]
                    if chosen is not None:
                        mapped[fid - 1] = chosen
                        remaining_obs.remove(chosen)
                ams_mapping = mapped

        eff_purge = float(spools_data.get("startup_purge_g", DEFAULT_PURGE_G) if purge_g is None else purge_g)
        deductions = []
        warnings = []
        total_deducted = 0.0
        total_cost = 0.0
        job_id = idempotency_key or f"obs_{int(now_ts)}_{fname}"
        purge_applied = False

        for f_item in active_fils:
            full_slicer_g = float(f_item.get("used_g", 0.0))
            actual_model_g = round(full_slicer_g * ratio, 2)

            sp, target_slot, match_by = resolve_spool(
                spools_data, f_item, use_ams=use_ams, ams_mapping=ams_mapping, ams_units=ams_units
            )
            if match_by == "skipped_by_ams_mapping":
                continue

            item_purge = eff_purge if not purge_applied else 0.0
            purge_applied = True
            used_total = round(actual_model_g + item_purge, 2)
            if used_total <= 0.05:
                continue

            if sp is None:
                warnings.append(
                    f"Слот {target_slot} ({f_item.get('type')} {f_item.get('color')}) не привязан к катушке FIL-XX "
                    f"(потрачено {used_total:.1f} г). Привяжи через filament_tracker.py mount."
                )
                continue

            old_rem = float(sp["remaining_g"])
            new_rem = max(0.0, round(old_rem - used_total, 2))
            sp["remaining_g"] = new_rem
            if new_rem <= 0.5:
                sp["status"] = "empty"
            elif sp.get("status") == "sealed":
                sp["status"] = "in_ams" if isinstance(target_slot, int) else "open"

            short_name = Path(fname).stem.replace(".gcode", "")
            pct_note = "" if outcome == "finished" else f", стоп {pct:.0f}%"
            sp["notes"] = f"посл. печать: -{used_total:.1f} г ({short_name}{pct_note})"

            init_g = float(sp.get("initial_g") or 1000.0)
            price = float(sp.get("price_rub") or 0.0)
            cost_rub = round(used_total * price / init_g, 2) if init_g > 0 else 0.0

            total_deducted += used_total
            total_cost += cost_rub

            reason = (
                f"Завершена печать {fname} (слайсер {full_slicer_g:.2f} г + прайм {item_purge:.1f} г)"
                if outcome == "finished"
                else f"Остановлена печать {fname} на {pct:.0f}% ({actual_model_g:.2f} из {full_slicer_g:.2f} г + прайм {item_purge:.1f} г)"
            )
            append_ledger({
                "ts": _now_iso(),
                "event": "print_finish" if outcome == "finished" else "print_stopped",
                "job_id": job_id,
                "spool_id": sp["id"],
                "delta_g": -used_total,
                "slicer_g": actual_model_g,
                "full_slicer_g": full_slicer_g,
                "purge_g": item_purge,
                "progress_pct": pct,
                "remaining_g": new_rem,
                "cost_rub": cost_rub,
                "file": fname,
                "plate": int(plate),
                "ams_slot": target_slot,
                "match_by": match_by,
                "reason": reason,
                "source": source,
            })

            low_alert = bool(sp.get("reorder_threshold_g") and new_rem < float(sp["reorder_threshold_g"]))
            if low_alert:
                warnings.append(
                    f"ПОРА ДОЗАКАЗАТЬ {sp['id']} ({sp['brand']} {sp['color']}): осталось {new_rem:.1f} г "
                    f"(порог < {sp['reorder_threshold_g']:.0f} г)"
                )

            deductions.append({
                "spool_id": sp["id"],
                "brand": sp["brand"],
                "color": sp["color"],
                "ams_slot": target_slot,
                "match_by": match_by,
                "slicer_g": actual_model_g,
                "purge_g": item_purge,
                "total_g": used_total,
                "cost_rub": cost_rub,
                "remaining_before_g": old_rem,
                "remaining_after_g": new_rem,
                "low_stock": low_alert,
            })

        cache["processed_keys"].append({"key": job_id, "filename": fname, "plate": int(plate), "ts": now_ts})
        cache["active_print"] = {
            "job_id": job_id,
            "filename": fname,
            "plate": int(plate),
            "ended_at": _now_iso(),
            "status": outcome,
            "progress_pct": pct,
            "deductions": deductions,
        }
        save_spools(spools_data)
        save_cache(cache)

        commit_res = {"committed": False, "reason": "no_deductions"}
        if deductions:
            parts = [f"-{d['total_g']:.1f} г {d['spool_id']} ({d['color']})" for d in deductions]
            rem_parts = [f"{d['spool_id']}: {d['remaining_after_g']:.0f} г" for d in deductions]
            action_txt = f"завершена печать {fname}" if outcome == "finished" else f"печать {fname} остановлена на {pct:.0f}%"
            last_note = f"{_now_iso()[:16].replace('T', ' ')} · {', '.join(parts)} — {action_txt}"
            sync_inventory_md(spools_data, last_event_note=last_note)

            if auto_commit:
                subject = f"inventory: {', '.join(parts)} — {action_txt} [{', '.join(rem_parts)}]"
                body_lines = [
                    f"Файл: {fname} (plate {plate})",
                    f"Статус: {outcome} ({pct:.0f}%)",
                    f"Источник: {source}",
                    f"Суммарный расход: {total_deducted:.2f} г (~{total_cost:.2f} ₽)",
                ]
                for d in deductions:
                    body_lines.append(
                        f"- {d['spool_id']} ({d['brand']} {d['color']}, слот {d['ams_slot']}): "
                        f"-{d['total_g']:.2f} г (модель {d['slicer_g']:.2f} г + прайм {d['purge_g']:.1f} г), "
                        f"остаток {d['remaining_before_g']:.1f} -> {d['remaining_after_g']:.1f} г"
                    )
                if rfid_changes:
                    body_lines.append("RFID-синхронизация слотов: " + "; ".join(rfid_changes))
                commit_res = git_commit_inventory(subject, "\n".join(body_lines))

        return {
            "status": "deducted" if deductions else "no_matching_spool",
            "job_id": job_id,
            "filename": fname,
            "outcome": outcome,
            "progress_pct": pct,
            "total_deducted_g": round(total_deducted, 2),
            "total_cost_rub": round(total_cost, 2),
            "deductions": deductions,
            "rfid_slot_updates": rfid_changes,
            "warnings": warnings,
            "git_commit": commit_res,
        }


def sync_rfid_slots_commit(ams_units: list, auto_commit: bool = True) -> dict:
    """Если пользователь переставил RFID-катушку в другой слот AMS — обновляет spools.json, inventory.md и коммитит."""
    with state_lock():
        spools_data = load_spools()
        changes = sync_ams_rfid(spools_data, ams_units)
        if not changes:
            return {"changed": False, "updates": []}
        save_spools(spools_data)
        note = f"{_now_iso()[:16].replace('T', ' ')} · авто-сверка RFID: {'; '.join(changes)}"
        sync_inventory_md(spools_data, last_event_note=note)
        commit_res = {"committed": False}
        if auto_commit:
            commit_res = git_commit_inventory(f"inventory: RFID перестановка в AMS ({'; '.join(changes)})")
        return {"changed": True, "updates": changes, "git_commit": commit_res}


def check_status_sync(gcode_state: str, current_file: str, ams_units: list) -> dict:
    """Лёгкая сверка при вызове bambu_status: обновляет RFID-слоты, закрывает завершённую печать и ловит печать вне MCP."""
    out = {}
    with state_lock():
        spools_data = load_spools()
        cache = load_cache()
        rfid_changes = sync_ams_rfid(spools_data, ams_units)
        if rfid_changes:
            save_spools(spools_data)
            sync_inventory_md(spools_data)
            out["rfid_slot_updates"] = rfid_changes

        active = cache.get("active_print")
        cur_base = os.path.basename((current_file or "").lstrip("/"))

        if active and active.get("status") == "running" and gcode_state in ("FINISH", "IDLE", "FAILED"):
            active["status"] = "finished" if gcode_state == "FINISH" else gcode_state.lower()
            active["ended_at"] = _now_iso()
            save_cache(cache)
            out["active_print_closed"] = {"filename": active.get("filename"), "final_state": gcode_state}

        if gcode_state == "RUNNING" and cur_base:
            tracked = active and active.get("status") == "running" and active.get("filename") == cur_base
            if not tracked:
                _, pdata = _find_slice_info(cur_base, plate=1, cache=cache)
                est_g = pdata.get("total_weight_g") if pdata else None
                out["untracked_print_warning"] = {
                    "filename": cur_base,
                    "estimated_weight_g": est_g,
                    "message": (
                        f"Обнаружена активная печать '{cur_base}', запущенная вне MCP (вероятно из Bambu Studio или с экрана P1S)."
                        + (f" Оценка веса: {est_g} г." if est_g else "")
                        + " После подтверждения спиши её через scripts/filament_tracker.py print-start или use."
                    ),
                }
    return out


def add_spool(
    brand: str,
    material: str,
    color: str,
    weight_g: float,
    price_rub: float,
    color_hex: str = "",
    tare_g: float = None,
    dried: str = "Нет",
    ams_slot=None,
    rfid_uid: str = None,
    reorder_threshold_g: float = None,
    note: str = "",
    auto_commit: bool = True,
) -> dict:
    with state_lock():
        spools_data = load_spools()
        max_num = 0
        for sp in spools_data["spools"]:
            m = re.match(r"FIL-(\d+)", sp.get("id", ""))
            if m:
                max_num = max(max_num, int(m.group(1)))
        new_id = f"FIL-{max_num + 1:02d}"

        if ams_slot == "external":
            status = "external"
            slot_val = "external"
        elif ams_slot is not None:
            slot_val = int(ams_slot)
            status = "in_ams"
            # Free the slot on any previous spool
            for sp in spools_data["spools"]:
                if sp.get("ams_slot") == slot_val:
                    sp["ams_slot"] = None
                    if sp.get("status") == "in_ams":
                        sp["status"] = "open"
        else:
            slot_val = None
            status = "sealed" if tare_g is None else "open"

        thresh = float(reorder_threshold_g) if reorder_threshold_g is not None else (400.0 if weight_g >= 500 else 50.0)
        spool = {
            "id": new_id,
            "brand": brand,
            "material": material.upper(),
            "color": color,
            "color_hex": _norm_hex(color_hex),
            "price_rub": float(price_rub),
            "initial_g": float(weight_g),
            "remaining_g": float(weight_g),
            "tare_g": float(tare_g) if tare_g is not None else None,
            "dried": dried,
            "status": status,
            "ams_slot": slot_val,
            "rfid_uid": rfid_uid.strip().upper() if _is_valid_rfid(rfid_uid) else None,
            "reorder_threshold_g": thresh,
            "notes": note,
        }
        spools_data["spools"].append(spool)
        save_spools(spools_data)

        reason = note or f"Покупка {brand} {color} ({_fmt_g(weight_g)}, {_fmt_rub(price_rub)})"
        append_ledger({
            "ts": _now_iso(),
            "event": "purchase",
            "spool_id": new_id,
            "delta_g": float(weight_g),
            "remaining_g": float(weight_g),
            "cost_rub": float(price_rub),
            "reason": reason,
            "source": "cli",
        })

        last_note = f"{_now_iso()[:16].replace('T', ' ')} · +{weight_g:.0f} г `{new_id}` ({brand} {color}, {_fmt_rub(price_rub)})"
        sync_inventory_md(spools_data, last_event_note=last_note)

        commit_res = {"committed": False}
        if auto_commit:
            subject = f"inventory: +{weight_g:.0f} г {new_id} {brand} {color} (покупка, {_fmt_rub(price_rub)})"
            body = f"Причина: {reason}\nКатушка: {new_id}\nВес нетто: {weight_g:.0f} г\nЦена: {_fmt_rub(price_rub)}"
            commit_res = git_commit_inventory(subject, body)

        return {"spool": spool, "git_commit": commit_res}


def manual_use(spool_id: str, grams: float, reason: str, auto_commit: bool = True) -> dict:
    with state_lock():
        spools_data = load_spools()
        sp = next((s for s in spools_data["spools"] if s["id"].upper() == spool_id.upper()), None)
        if not sp:
            raise ValueError(f"Катушка '{spool_id}' не найдена")

        used = round(abs(float(grams)), 2)
        old_rem = float(sp["remaining_g"])
        new_rem = max(0.0, round(old_rem - used, 2))
        sp["remaining_g"] = new_rem
        if new_rem <= 0.5:
            sp["status"] = "empty"
        elif sp.get("status") == "sealed":
            sp["status"] = "open"
        sp["notes"] = f"-{used:.1f} г ({reason})"
        save_spools(spools_data)

        init_g = float(sp.get("initial_g") or 1000.0)
        price = float(sp.get("price_rub") or 0.0)
        cost_rub = round(used * price / init_g, 2) if init_g > 0 else 0.0

        append_ledger({
            "ts": _now_iso(),
            "event": "manual_use",
            "spool_id": sp["id"],
            "delta_g": -used,
            "remaining_g": new_rem,
            "cost_rub": cost_rub,
            "reason": reason,
            "source": "cli",
        })

        last_note = f"{_now_iso()[:16].replace('T', ' ')} · -{used:.1f} г `{sp['id']}` — {reason}"
        sync_inventory_md(spools_data, last_event_note=last_note)

        commit_res = {"committed": False}
        if auto_commit:
            subject = f"inventory: -{used:.1f} г {sp['id']} ({sp['color']}) — {reason} [остаток {new_rem:.0f} г]"
            body = f"Катушка: {sp['id']} ({sp['brand']} {sp['color']})\nБыло: {old_rem:.1f} г -> Стало: {new_rem:.1f} г\nСебестоимость пластика: ~{cost_rub:.2f} ₽"
            commit_res = git_commit_inventory(subject, body)

        return {"spool_id": sp["id"], "delta_g": -used, "remaining_g": new_rem, "cost_rub": cost_rub, "git_commit": commit_res}


def calibrate_spool(
    spool_id: str,
    actual_g: float = None,
    gross_g: float = None,
    tare_g: float = None,
    reason: str = "Контрольное взвешивание на весах",
    auto_commit: bool = True,
) -> dict:
    with state_lock():
        spools_data = load_spools()
        sp = next((s for s in spools_data["spools"] if s["id"].upper() == spool_id.upper()), None)
        if not sp:
            raise ValueError(f"Катушка '{spool_id}' не найдена")

        if tare_g is not None:
            sp["tare_g"] = float(tare_g)

        if actual_g is not None:
            new_rem = max(0.0, round(float(actual_g), 2))
        elif gross_g is not None:
            eff_tare = sp.get("tare_g")
            if eff_tare is None:
                raise ValueError("Укажи --tare (вес пустой катушки) или передай сразу --actual (нетто)")
            new_rem = max(0.0, round(float(gross_g) - float(eff_tare), 2))
        else:
            raise ValueError("Нужно указать --actual или --gross (с --tare)")

        old_rem = float(sp["remaining_g"])
        delta = round(new_rem - old_rem, 2)
        sp["remaining_g"] = new_rem
        if new_rem <= 0.5:
            sp["status"] = "empty"
        elif sp.get("status") == "sealed":
            sp["status"] = "open"
        sign = "+" if delta > 0 else ""
        sp["notes"] = f"по весам {new_rem:.0f} г (дельта {sign}{delta:.1f} г)"
        save_spools(spools_data)

        append_ledger({
            "ts": _now_iso(),
            "event": "scale_calibration",
            "spool_id": sp["id"],
            "delta_g": delta,
            "remaining_g": new_rem,
            "gross_g": gross_g,
            "tare_g": sp.get("tare_g"),
            "reason": reason,
            "source": "cli",
        })

        last_note = f"{_now_iso()[:16].replace('T', ' ')} · калибровка `{sp['id']}`: факт {new_rem:.0f} г ({sign}{delta:.1f} г)"
        sync_inventory_md(spools_data, last_event_note=last_note)

        commit_res = {"committed": False}
        if auto_commit:
            subject = f"inventory: калибровка весов {sp['id']} — факт {new_rem:.0f} г (дельта {sign}{delta:.1f} г)"
            body = f"Катушка: {sp['id']} ({sp['brand']} {sp['color']})\nРасчётный остаток: {old_rem:.1f} г\nФакт по весам: {new_rem:.1f} г\nТара: {sp.get('tare_g')} г\nПричина: {reason}"
            commit_res = git_commit_inventory(subject, body)

        return {"spool_id": sp["id"], "old_g": old_rem, "new_g": new_rem, "delta_g": delta, "git_commit": commit_res}


def mount_spool(
    spool_id: str,
    slot: int = None,
    external: bool = False,
    unmount: bool = False,
    dried: str = None,
    tare_g: float = None,
    rfid_uid: str = None,
    auto_commit: bool = True,
) -> dict:
    with state_lock():
        spools_data = load_spools()
        sp = next((s for s in spools_data["spools"] if s["id"].upper() == spool_id.upper()), None)
        if not sp:
            raise ValueError(f"Катушка '{spool_id}' не найдена")

        if dried is not None:
            sp["dried"] = dried
        if tare_g is not None:
            sp["tare_g"] = float(tare_g)
        if rfid_uid is not None and _is_valid_rfid(rfid_uid):
            sp["rfid_uid"] = rfid_uid.strip().upper()

        action_desc = ""
        if unmount:
            old = sp.get("ams_slot")
            sp["ams_slot"] = None
            if sp.get("status") in ("in_ams", "external"):
                sp["status"] = "open"
            action_desc = f"снята со слота {old}"
        elif external:
            for other in spools_data["spools"]:
                if other["id"] != sp["id"] and other.get("ams_slot") == "external":
                    other["ams_slot"] = None
                    if other.get("status") == "external":
                        other["status"] = "open"
            sp["ams_slot"] = "external"
            sp["status"] = "external"
            action_desc = "установлена на внешний держатель"
        elif slot is not None:
            s = int(slot)
            if not (1 <= s <= 4):
                raise ValueError("Слот AMS должен быть от 1 до 4")
            for other in spools_data["spools"]:
                if other["id"] != sp["id"] and other.get("ams_slot") == s:
                    other["ams_slot"] = None
                    if other.get("status") == "in_ams":
                        other["status"] = "open"
            sp["ams_slot"] = s
            sp["status"] = "in_ams"
            action_desc = f"установлена в AMS Слот {s}"
        else:
            action_desc = "обновлены параметры"

        save_spools(spools_data)
        append_ledger({
            "ts": _now_iso(),
            "event": "mount",
            "spool_id": sp["id"],
            "delta_g": 0.0,
            "remaining_g": float(sp["remaining_g"]),
            "ams_slot": sp.get("ams_slot"),
            "reason": f"{sp['id']} {action_desc}" + (f" (сушка: {dried})" if dried else ""),
            "source": "cli",
        })

        last_note = f"{_now_iso()[:16].replace('T', ' ')} · `{sp['id']}` {action_desc}"
        sync_inventory_md(spools_data, last_event_note=last_note)

        commit_res = {"committed": False}
        if auto_commit:
            subject = f"inventory: {sp['id']} ({sp['color']}) {action_desc}"
            commit_res = git_commit_inventory(subject)

        return {"spool": sp, "action": action_desc, "git_commit": commit_res}


def build_report(limit: int = 10) -> dict:
    spools_data = load_spools()
    cache = load_cache()
    ledger = read_ledger(limit=limit)

    by_mat = {}
    low = []
    for sp in spools_data["spools"]:
        m = sp.get("material", "?")
        by_mat[m] = round(by_mat.get(m, 0.0) + float(sp.get("remaining_g", 0.0)), 1)
        th = float(sp.get("reorder_threshold_g") or 0.0)
        if th > 0 and float(sp.get("remaining_g", 0.0)) < th:
            low.append({"id": sp["id"], "brand": sp["brand"], "color": sp["color"], "remaining_g": sp["remaining_g"], "threshold_g": th})

    return {
        "total_remaining_g": round(sum(by_mat.values()), 1),
        "by_material_g": by_mat,
        "low_stock": low,
        "active_print": cache.get("active_print"),
        "spools": spools_data["spools"],
        "recent_events": ledger,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Bambu P1S — учёт филамента и синхронизация inventory.md + Git")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Показать текущие остатки, слоты AMS и последние операции")
    p_st.add_argument("--json", action="store_true")
    p_st.add_argument("--limit", type=int, default=8)

    p_ins = sub.add_parser("inspect", help="Разобрать вес пластика из .gcode.3mf или .gcode")
    p_ins.add_argument("path")
    p_ins.add_argument("--plate", type=int, default=1)
    p_ins.add_argument("--index", action="store_true", help="Сохранить в кэш data/print_cache.json")

    sub.add_parser("scan-models", help="Проиндексировать все .gcode.3mf/.gcode в models/")

    p_add = sub.add_parser("add", help="Добавить купленную катушку в склад")
    p_add.add_argument("--brand", required=True)
    p_add.add_argument("--material", required=True)
    p_add.add_argument("--color", required=True)
    p_add.add_argument("--hex", default="")
    p_add.add_argument("--weight", type=float, default=1000.0)
    p_add.add_argument("--price", type=float, required=True)
    p_add.add_argument("--tare", type=float, default=None)
    p_add.add_argument("--dried", default="Нет")
    p_add.add_argument("--slot", default=None, help="1..4 или external")
    p_add.add_argument("--rfid", default=None)
    p_add.add_argument("--threshold", type=float, default=None)
    p_add.add_argument("--note", default="")
    p_add.add_argument("--no-commit", action="store_true")

    p_use = sub.add_parser("use", help="Ручное списание пластика (например, печать из Bambu Studio)")
    p_use.add_argument("--spool", required=True)
    p_use.add_argument("--grams", type=float, required=True)
    p_use.add_argument("--reason", required=True)
    p_use.add_argument("--no-commit", action="store_true")

    p_cal = sub.add_parser("calibrate", help="Откалибровать остаток катушки по кухонным весам")
    p_cal.add_argument("--spool", required=True)
    p_cal.add_argument("--actual", type=float, default=None, help="Фактический вес пластика (нетто), г")
    p_cal.add_argument("--gross", type=float, default=None, help="Вес катушки целиком (брутто), г")
    p_cal.add_argument("--tare", type=float, default=None, help="Вес пустой катушки (тара), г")
    p_cal.add_argument("--reason", default="Контрольное взвешивание на весах")
    p_cal.add_argument("--no-commit", action="store_true")

    p_mnt = sub.add_parser("mount", help="Привязать катушку к слоту AMS (1..4) или внешнему держателю")
    p_mnt.add_argument("--spool", required=True)
    p_mnt.add_argument("--slot", type=int, default=None)
    p_mnt.add_argument("--external", action="store_true")
    p_mnt.add_argument("--unmount", action="store_true")
    p_mnt.add_argument("--dried", default=None)
    p_mnt.add_argument("--tare", type=float, default=None)
    p_mnt.add_argument("--rfid", default=None)
    p_mnt.add_argument("--no-commit", action="store_true")

    p_ps = sub.add_parser("print-start", help="Списать пластик по старту печати .gcode.3mf")
    p_ps.add_argument("--file", required=True)
    p_ps.add_argument("--plate", type=int, default=1)
    p_ps.add_argument("--ams-mapping", default=None, help="JSON массив, например '[1]' или '[0,-1,-1,-1]'")
    p_ps.add_argument("--no-ams", action="store_true")
    p_ps.add_argument("--local-path", default=None)
    p_ps.add_argument("--purge", type=float, default=None)
    p_ps.add_argument("--source", default="cli")
    p_ps.add_argument("--no-commit", action="store_true")

    p_st_stop = sub.add_parser("print-stop", help="Вернуть недопечатанный пластик при остановке печати")
    p_st_stop.add_argument("--file", default=None)
    p_st_stop.add_argument("--progress", type=float, required=True, help="Процент прогресса в момент стопа (0..100)")
    p_st_stop.add_argument("--reason", default="Остановлена пользователем")
    p_st_stop.add_argument("--no-commit", action="store_true")

    p_sync = sub.add_parser("sync-md", help="Пересобрать таблицу филамента в inventory.md из data/spools.json")
    p_sync.add_argument("--commit", action="store_true")

    args = ap.parse_args()

    if args.cmd == "status":
        rep = build_report(limit=args.limit)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            print(f"=== Склад филамента (итого: {rep['total_remaining_g']:.1f} г) ===")
            for sp in rep["spools"]:
                slot = f"AMS #{sp['ams_slot']}" if isinstance(sp.get("ams_slot"), int) else (sp.get("ams_slot") or "склад")
                print(
                    f"  {sp['id']:<6} | {sp['remaining_g']:6.1f} / {sp['initial_g']:6.0f} г | "
                    f"{slot:<8} | {sp['material']:<5} | {sp['color']:<10} | {sp['brand']}"
                )
            if rep["low_stock"]:
                print("\n⚠️  Пора дозаказать:")
                for item in rep["low_stock"]:
                    print(f"  - {item['id']} {item['brand']} {item['color']}: осталось {item['remaining_g']:.1f} г (< {item['threshold_g']:.0f} г)")
            if rep["recent_events"]:
                print("\nПоследние операции:")
                for ev in rep["recent_events"]:
                    d = ev.get("delta_g", 0.0)
                    sign = "+" if d > 0 else ""
                    print(f"  {ev.get('ts', '')[:16].replace('T', ' ')} | {ev.get('spool_id'):<6} | {sign}{d:6.1f} г -> {ev.get('remaining_g', 0):6.1f} г | {ev.get('reason')}")
        return

    if args.cmd == "inspect":
        res = index_3mf(args.path) if args.index else parse_3mf_filament(args.path, plate=args.plate)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.cmd == "scan-models":
        items = scan_models()
        print(json.dumps({"indexed_count": len(items), "files": [x["basename"] for x in items]}, ensure_ascii=False, indent=2))
        return

    if args.cmd == "add":
        slot = args.slot
        if slot is not None and slot != "external":
            slot = int(slot)
        res = add_spool(
            brand=args.brand,
            material=args.material,
            color=args.color,
            weight_g=args.weight,
            price_rub=args.price,
            color_hex=args.hex,
            tare_g=args.tare,
            dried=args.dried,
            ams_slot=slot,
            rfid_uid=args.rfid,
            reorder_threshold_g=args.threshold,
            note=args.note,
            auto_commit=not args.no_commit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.cmd == "use":
        res = manual_use(args.spool, args.grams, args.reason, auto_commit=not args.no_commit)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.cmd == "calibrate":
        res = calibrate_spool(
            args.spool,
            actual_g=args.actual,
            gross_g=args.gross,
            tare_g=args.tare,
            reason=args.reason,
            auto_commit=not args.no_commit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.cmd == "mount":
        res = mount_spool(
            args.spool,
            slot=args.slot,
            external=args.external,
            unmount=args.unmount,
            dried=args.dried,
            tare_g=args.tare,
            rfid_uid=args.rfid,
            auto_commit=not args.no_commit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.cmd == "print-start":
        ams_map = json.loads(args.ams_mapping) if args.ams_mapping else None
        res = record_print_start(
            filename=args.file,
            plate=args.plate,
            use_ams=not args.no_ams,
            ams_mapping=ams_map,
            local_path=args.local_path,
            purge_g=args.purge,
            source=args.source,
            auto_commit=not args.no_commit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.cmd == "print-stop":
        res = record_print_stop(
            filename=args.file,
            progress_pct=args.progress,
            reason=args.reason,
            source="cli",
            auto_commit=not args.no_commit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.cmd == "sync-md":
        changed = sync_inventory_md()
        commit_res = git_commit_inventory("inventory: синхронизация таблицы филамента с data/spools.json") if args.commit else {"committed": False}
        print(json.dumps({"inventory_md_updated": changed, "git_commit": commit_res}, ensure_ascii=False, indent=2))
        return


if __name__ == "__main__":
    main()
