#!/usr/bin/env python3
"""
Bambu P1S — Фоновый MQTT + FTPS Observer-демон для Bambu Lab P1S.

Слушает локальный MQTT принтера (порт 8883) 24/7 и полностью автоматически ведёт учёт пластика,
НЕЗАВИСИМО от того, откуда запущена печать (Bambu Studio, Bambu Handy с телефона, экран P1S или Antigravity):

  1. Старт печати (PREPARE / RUNNING):
     - Запоминает сессию и сразу вытаскивает точный вес пластика (из локального кэша, models/
       или напрямую с SD-карты P1S по локальному FTPS — /.gcode.3mf или /cache/*_plate_*.gcode).
  2. Ход печати (RUNNING / PAUSE):
     - Отслеживает реальные физические слоты AMS (`ams.tray_now`), макс. % прогресса и слои.
  3. Завершение / стоп (FINISH / FAILED / IDLE):
     - На FINISH списывает 100% веса из слайсера (+1 г прайм/продувка) с нужной катушки FIL-XX.
     - На FAILED/стопе списывает ровно фактический % печати (+1 г прайм).
     - Обновляет data/spools.json, data/filament_ledger.jsonl, inventory.md и делает атомарный Git-коммит.
     - Шлёт нативное macOS-уведомление с расходом, остатком и предупреждением при остатке < 400 г.
  4. Перестановка катушек с RFID в AMS:
     - Автоматически обновляет номера слотов в spools.json и inventory.md.

Конфиг берётся из переменных окружения или gitignored-файла `.env.bambu`:
  BAMBU_IP=192.168.1.100
  BAMBU_ACCESS_CODE=12345678
  BAMBU_SERIAL=01P00A000000000  # опционально, авто-определяется из TLS-сертификата

Ноль внешних зависимостей (только стандартная библиотека Python 3).
"""
import argparse
import datetime as dt
import json
import logging
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

import bambu_mcp
import filament_tracker

ENV_FILE = ROOT / ".env.bambu"
STATE_PATH = ROOT / "data" / "observer_state.json"

PING_INTERVAL_SEC = 25.0
HEARTBEAT_INTERVAL_SEC = 25.0
DEAD_LINK_SEC = 75.0
MAX_3MF_DOWNLOAD_BYTES = 60 * 1024 * 1024  # 60 MB cap for full .3mf FTPS pull
GCODE_HEADER_BYTES = 65536                 # 64 KB enough for slicer summary header

log = logging.getLogger("bambu_observer")


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def load_env_file(path: Path = ENV_FILE):
    """Загружает KEY=VALUE из .env.bambu, не перезаписывая уже заданные env-переменные."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def _notify_macos(title: str, subtitle: str, message: str, enabled: bool = True):
    if not enabled or sys.platform != "darwin":
        return
    def _esc(s: str) -> str:
        return (s or "").replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{_esc(message)}" with title "{_esc(title)}" subtitle "{_esc(subtitle)}"'
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
    except Exception:
        pass


def _parse_plate_from_gcode_file(gcode_file: str) -> int:
    if not gcode_file:
        return 1
    m = re.search(r"plate[_-](\d+)", gcode_file, re.I)
    return int(m.group(1)) if m else 1


def _clean_filename(subtask_name: str, gcode_file: str) -> str:
    cand = (subtask_name or "").strip()
    if cand and cand.lower() not in ("", "unknown"):
        return os.path.basename(cand.lstrip("/"))
    gc = (gcode_file or "").strip()
    if gc:
        return os.path.basename(gc.lstrip("/"))
    return ""


def _parse_ftp_list_entries(lines: list) -> list:
    """Парсит строки LIST от FTPS в [(name, size_int)]."""
    entries = []
    for ln in lines:
        parts = ln.split(None, 8)
        if len(parts) >= 9 and not parts[0].startswith("d"):
            try:
                sz = int(parts[4])
            except ValueError:
                sz = 0
            entries.append((parts[8].strip(), sz))
    return entries


def fetch_slice_info_from_sd(client: bambu_mcp.BambuClient, filename: str, plate: int = 1) -> dict | None:
    """
    Вытаскивает метаданные веса пластика для файла `filename`:
      1) Локальный кэш data/print_cache.json или папка models/ (мгновенно)
      2) SD-карта P1S по Implicit FTPS:
         - .gcode.3mf из `/` или `/cache` (полный multi-color разбор Metadata/slice_info.config)
         - либо первые 64 КБ `/cache/<stem>_plate_<N>.gcode` (<50 мс)
    """
    fname = os.path.basename((filename or "").lstrip("/"))
    if not fname:
        return None

    # 1. Локальный кэш и папка models/
    info, pdata = filament_tracker._find_slice_info(fname, plate=plate)
    if info and pdata and pdata.get("filaments"):
        return info

    # 2. SD-карта принтера по FTPS
    stem = fname
    for suf in (".gcode.3mf", ".3mf", ".gcode"):
        if stem.lower().endswith(suf):
            stem = stem[:-len(suf)]
            break

    try:
        ftp = client._ftp_connect()
    except Exception as e:
        log.warning("FTPS connect failed while looking up %s: %s", fname, e)
        return None

    try:
        candidates_3mf = []
        candidates_gcode = []

        for rdir in ("/", "/cache"):
            lines = []
            try:
                ftp.cwd(rdir)
                ftp.retrlines("LIST", lines.append)
            except Exception:
                continue
            for name, sz in _parse_ftp_list_entries(lines):
                low = name.lower()
                full = f"{rdir.rstrip('/')}/{name}"
                if low == fname.lower() or (low.endswith(".3mf") and stem and stem.lower() in low):
                    candidates_3mf.append((0 if low == fname.lower() else 1, full, sz))
                elif low.endswith(".gcode") and stem and stem.lower() in low:
                    # Предпочитаем нужную пластину plate_N
                    prio = 0 if f"plate_{plate}" in low else 1
                    candidates_gcode.append((prio, full, sz))

        candidates_3mf.sort()
        candidates_gcode.sort()

        # 2a. Попробуем скачать .gcode.3mf (точный multi-color XML)
        for _, remote_path, sz in candidates_3mf:
            if sz > MAX_3MF_DOWNLOAD_BYTES:
                log.info("Skip full 3mf download (%s is %.1f MB > limit), falling back to gcode header", remote_path, sz / 1e6)
                continue
            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(prefix="bambu_sd_", suffix=".gcode.3mf", delete=False) as tf:
                    tmp_path = tf.name
                    log.info("Downloading %s (%.1f MB) from P1S SD to extract slice_info.config...", remote_path, sz / 1e6)
                    with ftp.transfercmd(f"RETR {remote_path}") as conn:
                        while True:
                            chunk = conn.recv(65536)
                            if not chunk:
                                break
                            tf.write(chunk)
                    try:
                        ftp.voidresp()
                    except Exception:
                        pass
                parsed = filament_tracker.parse_3mf_filament(tmp_path, plate=plate)
                parsed["local_path"] = ""
                parsed["sd_path"] = remote_path
                if parsed.get("plates"):
                    filament_tracker.cache_slice_info(fname, parsed)
                    log.info("Cached exact slice_info from SD %s: %s", remote_path, parsed["plates"].get(str(plate), {}).get("total_weight_g"))
                    return parsed
            except Exception as e:
                log.warning("Failed to pull 3mf %s via FTPS: %s", remote_path, e)
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        # 2b. Быстрый fallback: читаем только первые 64 КБ .gcode из /cache
        for _, remote_path, _ in candidates_gcode:
            try:
                buf = bytearray()
                with ftp.transfercmd(f"RETR {remote_path}") as conn:
                    while len(buf) < GCODE_HEADER_BYTES:
                        chunk = conn.recv(16384)
                        if not chunk:
                            break
                        buf.extend(chunk)
                text = buf.decode("utf-8", errors="ignore")
                parsed = filament_tracker.parse_gcode_header_text(text, basename=fname, plate=plate)
                if parsed.get("plates"):
                    parsed["sd_path"] = remote_path
                    filament_tracker.cache_slice_info(fname, parsed)
                    log.info("Cached gcode header weight from SD %s: %s g", remote_path, parsed["plates"].get(str(plate), {}).get("total_weight_g"))
                    return parsed
            except Exception as e:
                log.warning("Failed to pull gcode header %s: %s", remote_path, e)
    finally:
        try:
            ftp.close()
        except Exception:
            pass

    return None


class PrintObserver:
    """Детерминированный конечный автомат наблюдения за печатью P1S."""

    def __init__(
        self,
        client: bambu_mcp.BambuClient = None,
        state_path: Path = STATE_PATH,
        notify: bool = True,
        auto_commit: bool = True,
        sd_fetcher=None,
    ):
        self.client = client
        self.state_path = Path(state_path)
        self.notify = notify
        self.auto_commit = auto_commit
        self.sd_fetcher = sd_fetcher or (
            (lambda fn, pl: fetch_slice_info_from_sd(self.client, fn, pl)) if self.client else (lambda fn, pl: None)
        )

        self.merged: dict = {}
        self.connected: bool = False
        self.started_at: str = _now_iso()
        self.state = self._load_state()
        self.last_gcode_state: str | None = self.state.get("gcode_state")
        self._last_rfid_sig: str = ""
        self._last_persist_pct: int = -1
        self._last_report_ts: float = float(self.state.get("last_heartbeat") or 0.0)

    def _load_state(self) -> dict:
        if self.state_path.exists():
            try:
                d = json.loads(self.state_path.read_text(encoding="utf-8"))
                d.setdefault("active_session", None)
                d.setdefault("last_accounted", None)
                return d
            except Exception:
                pass
        return {
            "pid": os.getpid(),
            "started_at": self.started_at,
            "last_heartbeat": time.time(),
            "connected": False,
            "gcode_state": None,
            "active_session": None,
            "last_accounted": None,
        }

    def persist_state(self):
        self.state["pid"] = os.getpid()
        self.state["started_at"] = self.started_at
        self.state["last_heartbeat"] = time.time()
        self.state["connected"] = self.connected
        self.state["gcode_state"] = self.last_gcode_state
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _extract_formatted_ams(self) -> list:
        if self.client is not None:
            return self.client._format_status(self.merged).get("ams_units") or []
        dummy = bambu_mcp.BambuClient("0.0.0.0", "00000000")
        return dummy._format_status(self.merged).get("ams_units") or []

    def _extract_tray_now(self) -> int | None:
        ams = self.merged.get("ams")
        if not isinstance(ams, dict):
            return None
        raw = ams.get("tray_now")
        if raw is None or str(raw).strip() == "":
            return None
        try:
            v = int(str(raw).strip())
            return v if v in (0, 1, 2, 3, 254) else None
        except ValueError:
            return None

    def _ensure_slice_info(self, session: dict):
        if session.get("slice_info") and session["slice_info"].get("plates"):
            return
        fname = session.get("filename")
        if not fname:
            return
        now = time.time()
        if now - float(session.get("last_fetch_attempt", 0)) < 15.0:
            return
        session["last_fetch_attempt"] = now
        info = self.sd_fetcher(fname, int(session.get("plate", 1)))
        if info and info.get("plates"):
            session["slice_info"] = info
            log.info(
                "Loaded slice metadata for %s (plate %s): %s g",
                fname,
                session.get("plate", 1),
                info["plates"].get(str(session.get("plate", 1)), {}).get("total_weight_g"),
            )

    def _check_rfid_sync(self, ams_units: list):
        if not ams_units:
            return
        sig_parts = []
        for u in ams_units:
            for t in u.get("trays") or []:
                sig_parts.append(f"{t.get('slot_number')}:{t.get('tag_uid') or ''}")
        sig = "|".join(sig_parts)
        if sig == self._last_rfid_sig:
            return
        self._last_rfid_sig = sig
        try:
            res = filament_tracker.sync_rfid_slots_commit(ams_units, auto_commit=self.auto_commit)
            if res.get("changed"):
                log.info("RFID slot swap detected & synced: %s", res.get("updates"))
                _notify_macos(
                    "Bambu P1S · AMS RFID",
                    "Обновлены слоты катушек",
                    "; ".join(res.get("updates", [])),
                    enabled=self.notify,
                )
        except Exception as e:
            log.warning("RFID sync error: %s", e)

    def _finalize_session(self, session: dict, outcome: str, final_pct: float, ams_units: list) -> dict:
        fname = session.get("filename") or "unknown.gcode.3mf"
        plate = int(session.get("plate", 1))
        self._ensure_slice_info(session)

        # Защита от пустых отмен на этапе прогрева/калибровки до 1-го слоя
        if outcome != "finished" and final_pct <= 0.0 and int(session.get("max_layer", 0)) <= 0:
            log.info("Print %s stopped before first layer (0%%, layer 0) — skipping deduction.", fname)
            self.state["active_session"] = None
            self.state["last_accounted"] = {
                "filename": fname,
                "ended_at": _now_iso(),
                "outcome": "cancelled_before_start",
                "total_layers": int(session.get("total_layers", 0)),
                "task_id": session.get("task_id"),
            }
            self.persist_state()
            return {"status": "cancelled_before_extrusion", "filename": fname}

        res = filament_tracker.record_print_completion(
            filename=fname,
            outcome=outcome,
            progress_pct=final_pct,
            plate=plate,
            observed_trays=session.get("observed_trays") or [],
            ams_units=ams_units or session.get("ams_units") or [],
            slice_info=session.get("slice_info"),
            source="bambu_observer",
            idempotency_key=session.get("session_id"),
            auto_commit=self.auto_commit,
        )

        self.state["active_session"] = None
        self.state["last_accounted"] = {
            "filename": fname,
            "ended_at": _now_iso(),
            "outcome": outcome,
            "progress_pct": final_pct,
            "total_layers": int(session.get("total_layers", 0)),
            "task_id": session.get("task_id"),
            "result_status": res.get("status"),
        }
        self.persist_state()

        log.info("Finalized print %s (%s, %.0f%%) -> %s", fname, outcome, final_pct, json.dumps(res, ensure_ascii=False))

        # Уведомление на рабочий стол macOS
        if res.get("status") == "deducted":
            deds = res.get("deductions") or []
            parts = [f"-{d['total_g']:.1f} г {d['spool_id']} (ост. {d['remaining_after_g']:.0f} г)" for d in deds]
            subtitle = "Печать завершена" if outcome == "finished" else f"Печать остановлена ({final_pct:.0f}%)"
            msg = f"{fname}: " + ", ".join(parts)
            warns = res.get("warnings") or []
            if warns:
                msg += " · ⚠️ " + warns[0]
            _notify_macos("Bambu P1S · Учёт пластика", subtitle, msg, enabled=self.notify)
        elif res.get("status") == "metadata_not_found":
            _notify_macos(
                "Bambu P1S · Нет веса модели",
                fname,
                "Не удалось прочитать вес с SD-карты. Спиши вручную через filament_tracker.py use.",
                enabled=self.notify,
            )
        return res

    def handle_print_payload(self, delta: dict) -> dict | None:
        """Обрабатывает очередной MQTT JSON-пакет `data['print']`. Возвращает результат финализации (если произошла)."""
        if not isinstance(delta, dict) or not delta:
            return None

        # Глубокое обновление для вложенного объекта ams (чтобы не терять trays при дельтах)
        if isinstance(delta.get("ams"), dict) and isinstance(self.merged.get("ams"), dict):
            ams_copy = dict(self.merged["ams"])
            ams_copy.update(delta["ams"])
            delta_clean = dict(delta)
            delta_clean["ams"] = ams_copy
            self.merged.update(delta_clean)
        else:
            self.merged.update(delta)

        state = self.merged.get("gcode_state")
        if not state:
            return None

        now_ts = time.time()
        gap_sec = (now_ts - self._last_report_ts) if self._last_report_ts > 0 else 0.0
        self._last_report_ts = now_ts

        fname = _clean_filename(self.merged.get("subtask_name", ""), self.merged.get("gcode_file", ""))
        plate = _parse_plate_from_gcode_file(self.merged.get("gcode_file", ""))
        pct = float(self.merged.get("mc_percent") or 0.0)
        layer = int(self.merged.get("layer_num") or 0)
        total_layers = int(self.merged.get("total_layer_num") or 0)
        task_id = str(self.merged.get("task_id") or self.merged.get("subtask_id") or "")
        ams_units = self._extract_formatted_ams()
        tray_now = self._extract_tray_now()

        # Синхронизируем RFID-перестановки в AMS
        if ams_units:
            self._check_rfid_sync(ams_units)

        active = self.state.get("active_session")

        # 1. Инициализация на самом первом запуске: если принтер УЖЕ стоит в FINISH/IDLE/FAILED и сессии не было,
        #    просто запоминаем текущий файл как last_accounted, чтобы НЕ списать вчерашнюю печать повторно!
        if self.last_gcode_state is None and active is None and state in ("FINISH", "IDLE", "FAILED"):
            if self.state.get("last_accounted") is None and fname:
                self.state["last_accounted"] = {
                    "filename": fname,
                    "ended_at": _now_iso(),
                    "outcome": "preexisting_" + state.lower(),
                    "total_layers": total_layers,
                    "task_id": task_id,
                }
                log.info("Baseline printer state: %s (%s) — marked as pre-existing, waiting for new prints.", state, fname)
            self.last_gcode_state = state
            self.persist_state()
            return None

        # 2. Активная печать: PREPARE / RUNNING / PAUSE
        if state in ("PREPARE", "RUNNING", "PAUSE"):
            if active is None or (fname and active.get("filename") and fname != active.get("filename") and state == "PREPARE"):
                # Если вдруг прошлая активная сессия не закрылась (принтер сразу начал новую), закроем её по факту
                if active is not None and active.get("filename") and active.get("filename") != fname:
                    old_pct = float(active.get("max_percent", 0.0))
                    self._finalize_session(active, "finished" if old_pct >= 98 else "stopped", old_pct, ams_units)

                active = {
                    "session_id": f"obs_{int(time.time())}_{uuid.uuid4().hex[:8]}_{fname or 'pending'}",
                    "filename": fname,
                    "plate": plate,
                    "task_id": task_id,
                    "started_at": _now_iso(),
                    "max_percent": pct,
                    "max_layer": layer,
                    "total_layers": total_layers,
                    "observed_trays": [],
                    "ams_units": ams_units,
                    "slice_info": None,
                    "last_fetch_attempt": 0.0,
                }
                self.state["active_session"] = active
                self._last_persist_pct = -1
                log.info("Detected print start: state=%s file=%s plate=%d", state, fname or "(pending)", plate)

            # Обновляем данные текущей печати (включая случай, когда P1S на PREPARE первые секунды шлёт старое имя)
            if fname and (
                not active.get("filename")
                or (fname != active.get("filename") and float(active.get("max_percent", 0.0)) <= 1.0 and int(active.get("max_layer", 0)) <= 1)
            ):
                active["filename"] = fname
                active["session_id"] = f"obs_{int(time.time())}_{uuid.uuid4().hex[:8]}_{fname}"
                active["slice_info"] = None
                active["last_fetch_attempt"] = 0.0
            if plate and active.get("plate") != plate:
                active["plate"] = plate
            if task_id and not active.get("task_id"):
                active["task_id"] = task_id
            if pct > float(active.get("max_percent", 0.0)):
                active["max_percent"] = pct
            if layer > int(active.get("max_layer", 0)):
                active["max_layer"] = layer
            if total_layers > int(active.get("total_layers", 0)):
                active["total_layers"] = total_layers
            if ams_units:
                active["ams_units"] = ams_units

            tray_added = False
            if tray_now is not None and tray_now not in active["observed_trays"]:
                active["observed_trays"].append(tray_now)
                tray_added = True
                log.info("Print %s using physical tray %s (AMS slot %s)", active.get("filename"), tray_now, tray_now + 1 if tray_now <= 3 else "external")

            self._ensure_slice_info(active)

            # Сохраняем состояние на диск при смене лотка, смене статуса или каждые 5%
            pct_bucket = int(active["max_percent"] // 5)
            if tray_added or self.last_gcode_state != state or pct_bucket != self._last_persist_pct:
                self._last_persist_pct = pct_bucket
                self.last_gcode_state = state
                self.persist_state()
            else:
                self.last_gcode_state = state
            return None

        # 3. Завершение / остановка: FINISH / FAILED / IDLE
        if state in ("FINISH", "FAILED", "IDLE"):
            result = None
            if active is not None:
                if fname and not active.get("filename"):
                    active["filename"] = fname
                if state == "FINISH":
                    final_pct = 100.0
                    outcome = "finished"
                else:
                    # FAILED или IDLE после RUNNING
                    max_p = max(float(active.get("max_percent", 0.0)), pct if state == "FAILED" else 0.0)
                    tot_l = int(active.get("total_layers", 0))
                    max_l = int(active.get("max_layer", 0))
                    if max_p <= 0.0 and tot_l > 0 and max_l > 0:
                        max_p = round(100.0 * max_l / tot_l, 1)
                    final_pct = max_p
                    outcome = "finished" if (state == "IDLE" and final_pct >= 99.0) else "stopped"
                result = self._finalize_session(active, outcome, final_pct, ams_units)
            elif state == "FINISH" and fname:
                # Случай: Мак спал ВСЮ печать (gap >= 90с без пакетов), а теперь проснулся и увидел новый FINISH!
                # Важно: при живом соединении (gap < 90с) P1S на 1-2с при старте нового project_file шлёт новое имя
                # файла при старом state=FINISH до перехода в PREPARE — это НЕ финиш, игнорируем!
                last_acc = self.state.get("last_accounted") or {}
                is_new = (
                    fname != last_acc.get("filename")
                    or (task_id and task_id not in ("0", "") and task_id != last_acc.get("task_id"))
                )
                if is_new and self.last_gcode_state is not None and gap_sec >= 90.0 and pct >= 99.0:
                    log.info("Detected completed print finished while Mac slept (gap=%.0fs): %s", gap_sec, fname)
                    synthetic = {
                        "session_id": f"obs_wake_{int(time.time())}_{fname}",
                        "filename": fname,
                        "plate": plate,
                        "task_id": task_id,
                        "max_percent": 100.0,
                        "max_layer": total_layers,
                        "total_layers": total_layers,
                        "observed_trays": [tray_now] if tray_now is not None else [],
                        "ams_units": ams_units,
                        "slice_info": None,
                        "last_fetch_attempt": 0.0,
                    }
                    result = self._finalize_session(synthetic, "finished", 100.0, ams_units)

            self.last_gcode_state = state
            self.persist_state()
            return result

        self.last_gcode_state = state
        return None


def _mqtt_connect_long(client: bambu_mcp.BambuClient, keepalive: int = 60, timeout: float = 8.0):
    """Устанавливает постоянное TLS MQTT 3.1.1 соединение с keepalive=60с."""
    ctx = bambu_mcp._make_ssl_ctx()
    raw = socket.create_connection((client.ip, 8883), timeout=timeout)
    ssock = ctx.wrap_socket(raw, server_hostname=client.ip)
    ssock.settimeout(timeout)

    if not client.serial:
        client.serial = bambu_mcp._extract_serial_from_der(ssock.getpeercert(binary_form=True)) or ""

    cid = f"bambu_obs_{os.getpid() % 10000}"
    var_hdr = bambu_mcp._enc_str("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", keepalive)
    payload = bambu_mcp._enc_str(cid) + bambu_mcp._enc_str("bblp") + bambu_mcp._enc_str(client.code)
    body = var_hdr + payload
    ssock.sendall(bytes([0x10]) + bambu_mcp._enc_rem_len(len(body)) + body)

    hdr, pay = bambu_mcp._read_mqtt_packet(ssock)
    if (hdr >> 4) != 2 or len(pay) < 2 or pay[1] != 0:
        ssock.close()
        raise RuntimeError(f"MQTT auth failed (CONNACK rc={pay[1] if len(pay) > 1 else 'unknown'})")
    return ssock


def run_once(client: bambu_mcp.BambuClient, notify: bool = False):
    st = client.get_status(wait_sec=4.5)
    obs = PrintObserver(client=client, notify=notify)
    obs.connected = True
    # Прогоняем синхронизацию RFID / baseline без списания исторической печати
    if st.get("ams_units"):
        obs._check_rfid_sync(st["ams_units"])
    obs.last_gcode_state = st.get("gcode_state")
    obs.persist_state()
    print(json.dumps({
        "ok": True,
        "serial": st.get("serial"),
        "ip": st.get("ip"),
        "gcode_state": st.get("gcode_state"),
        "current_file": st.get("current_file"),
        "progress_pct": st.get("progress_pct"),
        "ams_slots": [
            {
                "slot": t.get("slot_number"),
                "type": t.get("type"),
                "color": t.get("color_rgba"),
                "tag_uid": t.get("tag_uid"),
            }
            for u in (st.get("ams_units") or [])
            for t in (u.get("trays") or [])
            if not t.get("empty")
        ],
    }, ensure_ascii=False, indent=2))


def run_daemon(client: bambu_mcp.BambuClient, notify: bool = True):
    stop_flag = {"stop": False}

    def _on_sig(signum, _frame):
        log.info("Received signal %s — shutting down cleanly...", signum)
        stop_flag["stop"] = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    observer = PrintObserver(client=client, notify=notify)
    backoff = 3.0

    log.info("Bambu P1S Observer started (PID=%d, IP=%s)", os.getpid(), client.ip)

    while not stop_flag["stop"]:
        ssock = None
        try:
            ssock = _mqtt_connect_long(client, keepalive=60, timeout=8.0)
            topic_sub = f"device/{client.serial}/report" if client.serial else "device/+/report"
            client._mqtt_subscribe(ssock, topic_sub)
            if client.serial:
                client._mqtt_publish(
                    ssock,
                    f"device/{client.serial}/request",
                    {"pushing": {"sequence_id": client._next_seq(), "command": "pushall"}},
                )

            observer.connected = True
            observer.persist_state()
            backoff = 3.0
            log.info("Connected to P1S MQTT (%s, serial=%s)", client.ip, client.serial)

            last_ping = time.time()
            last_rx = time.time()
            last_hb = time.time()
            ssock.settimeout(5.0)

            while not stop_flag["stop"]:
                now = time.time()
                if now - last_ping >= PING_INTERVAL_SEC:
                    ssock.sendall(b"\xc0\x00")  # MQTT PINGREQ
                    last_ping = now
                if now - last_hb >= HEARTBEAT_INTERVAL_SEC:
                    observer.persist_state()
                    last_hb = now
                if now - last_rx >= DEAD_LINK_SEC:
                    raise TimeoutError(f"No MQTT traffic from P1S for {DEAD_LINK_SEC:.0f}s — reconnecting")

                try:
                    hdr, pay = bambu_mcp._read_mqtt_packet(ssock)
                except socket.timeout:
                    continue

                last_rx = time.time()
                pkt_type = hdr >> 4

                if pkt_type == 13:  # PINGRESP
                    continue
                if pkt_type == 3:   # PUBLISH
                    tlen = struct.unpack("!H", pay[:2])[0]
                    topic = pay[2:2 + tlen].decode("utf-8", errors="ignore")
                    qos = (hdr & 0x06) >> 1
                    pos = 2 + tlen
                    if qos > 0:
                        pkt_id = pay[pos:pos + 2]
                        pos += 2
                        if qos == 1:
                            ssock.sendall(b"\x40\x02" + pkt_id)  # PUBACK
                    if not client.serial:
                        parts = topic.split("/")
                        if len(parts) >= 2:
                            client.serial = parts[1]
                    try:
                        data = json.loads(pay[pos:].decode("utf-8", errors="ignore"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(data.get("print"), dict):
                        observer.handle_print_payload(data["print"])

        except Exception as e:
            observer.connected = False
            observer.persist_state()
            if not stop_flag["stop"]:
                log.warning("MQTT connection lost (%s: %s). Reconnecting in %.0fs...", type(e).__name__, e, backoff)
        finally:
            if ssock is not None:
                try:
                    ssock.sendall(b"\xe0\x00")
                except OSError:
                    pass
                try:
                    ssock.close()
                except OSError:
                    pass

        if not stop_flag["stop"]:
            # Спим с шагом 0.5с, чтобы быстро реагировать на SIGTERM
            end_sleep = time.time() + backoff
            while not stop_flag["stop"] and time.time() < end_sleep:
                time.sleep(0.5)
            backoff = min(30.0, backoff * 2.0)

    observer.connected = False
    observer.persist_state()
    log.info("Bambu P1S Observer stopped cleanly.")


def main():
    load_env_file()

    ap = argparse.ArgumentParser(description="Bambu P1S — фоновый MQTT-наблюдатель за Bambu Lab P1S")
    ap.add_argument("--ip", default=os.environ.get("BAMBU_IP", "").strip())
    ap.add_argument("--code", default=os.environ.get("BAMBU_ACCESS_CODE", "").strip())
    ap.add_argument("--serial", default=os.environ.get("BAMBU_SERIAL", "").strip())
    ap.add_argument("--once", action="store_true", help="Разово проверить подключение, синхронизировать RFID и выйти")
    ap.add_argument("--no-notify", action="store_true", help="Отключить macOS-уведомления")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if not args.ip or not args.code:
        log.error(
            "Не заданы BAMBU_IP и BAMBU_ACCESS_CODE! Создай .env.bambu или запусти: bash scripts/observer_ctl.sh install"
        )
        sys.exit(1)

    client = bambu_mcp.BambuClient(args.ip, args.code, args.serial)
    if args.once:
        run_once(client, notify=not args.no_notify)
    else:
        run_daemon(client, notify=not args.no_notify)


if __name__ == "__main__":
    main()
