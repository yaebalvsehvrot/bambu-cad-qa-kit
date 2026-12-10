# AGENTS.md — Инженерные правила работы с 3D-печатью (Bambu Lab P1S)

Этот файл задаёт AI-агенту стандарты проектирования CAD, обязательного DFAM QA, слайсинга и безопасного управления 3D-принтером **Bambu Lab P1S**.

---

## 1. Железо и физические ограничения

* **Принтер:** **Bambu Lab P1S** (область печати `256 × 256 × 256 мм`, закрытый корпус, AMS опционально).
* **Запретные зоны стола P1S (`--arrange 0`):**
  * зона резака филамента: `X ∈ [0, 25]`, `Y ∈ [0, 35]`;
  * стартовая полоса продувки: **`Y < 12.0 мм`** (всю геометрию ставить строго с `Y >= 13.0 мм`).
* **Материалы:**
  * абразивные (`PETG-CF`, `PLA-CF`, `GF`) — **только** при наличии закалённого сопла и шестерён (`Hardened Steel`);
  * мягкий `TPU 95A` **нельзя подавать через AMS** — только с внешней задней катушки (`use_ams=False`);
  * без активной вытяжки наружу печатать только безопасными материалами (`PLA`, `PETG`, `PETG-CF`, `TPU`; без `ABS`/`ASA` в жилом помещении).
* **Базовая прочность функциональных деталей:** 4 периметра, заполнение `20–30%` паттерном **Gyroid**, ориентация на столе так, чтобы основная нагрузка шла вдоль слоёв.

---

## 2. Обязательный CAD/DFAM и силовой QA-пайплайн

1. **Базовые QA-скиллы:**
   * при проектировании, правке, аудите и подготовке к печати любой 3D-модели обязательно читай и соблюдай `.agents/skills/cad-dfam-qa/SKILL.md`;
   * при проверке детали на прочность, слом, межслойное расслоение Z, развал механизма или посадку в чехол применяй `.agents/skills/cad-strength-audit/SKILL.md`.
2. **Физический QA-харнес перед слайсингом (обязательно вместо гадания на глаз):**
   ```bash
   PYTHONPATH=. .venv_cad/bin/python scripts/cad_physics_qa/run_qa.py models/<part>/<file>.stl \
     --material PETG-CF --cold --out-dir /tmp/qa_out
   # Для составных скручиваемых/склеиваемых узлов:
   PYTHONPATH=. .venv_cad/bin/python scripts/cad_physics_qa/run_qa.py partA.stl partB.stl --bonded --material PETG-CF
   ```
   Харнес считает ортотропную Карту хрупкости (Voxel-FEA с учётом слабости Z-слоёв и мороза `-25°C`), 6-DOF SDF+RRT проверку развала/клина сборок и правду печати (PEI + нависания + опционально `--gcode` через Bambu Studio CLI). Быстрый лайт-чек только стола PEI по-прежнему доступен через `.venv_cad/bin/python scripts/cad_qa.py <stl>`.
3. **1:1 тест-купон до долгой печати:** новые/изменённые разъёмные узлы (рельсы, защёлки, клипсы, резьбы, print-in-place механизмы) сначала проверять 1:1 тест-купоном (`10–35 г`, быстрый R&D-профиль на слое `0.20 мм`, `outer_wall 150–170 мм/с`). Масштабировать модель для теста посадки запрещено.
4. **Нулевая «тихая» правка после QA:** любая правка CAD-кода после аудита сбрасывает статус PASS — обязательно перепроверить `run_qa.py` и затронутые 2D-сечения/коллизии.
5. **Многоагентные конвейеры (`run_workflow`):**
   * Независимый LLM-Прокурор поверх физического QA (JSON + тепловые карты + опциональный `run_scenario_fea`): `scripts/workflows/cad_audit_pipeline.py`.
   * Pre-CAD аудит (Fit + Physics/DfAM) и доводка детали: `scripts/workflows/part_design_audit_pipeline.py` (для стоек — `scripts/workflows/examples/stand_audit_pipeline.py` + `.agents/skills/synth-stand-engineering/SKILL.md`).
   * Глубокий разбор дефектов печати и самокорректирующийся цикл `CAD ↔ 3 независимых валидатора (Geometry + Full-Layer G-Code + Visual)`: `scripts/workflows/cad_review_loop_pipeline.py`.
6. **Студийные рендеры и взрыв-схемы:** для превью 3D-деталей и разнесённых сборок (exploded view) используй `.agents/skills/blender-stl-studio/SKILL.md` и `scripts/blender_stl_studio.py` (Cycles CPU + OpenImageDenoise + AgX + Shadow Catcher).

---

## 3. Слайсинг, калибровка и безопасный старт печати

* **Headless-слайсинг:** `scripts/bambu_slice.py` (или MCP `bambu_slice_cli`) — всегда проверять итоговый вес, время, профили из `profiles/` и наличие genuine P1S start G-code.
* **Калибровка нового пластика:** `scripts/bambu_calibrate.py` (`pa` → `flow1` → `flow2` → `apply`).
* **Предполётная проверка перед `bambu_start_print`:**
  1. Сверить материал и слот AMS с `inventory.md` / `bambu_status`.
  2. Сделать свежий снимок камеры (`bambu_camera_snapshot`) и визуально убедиться, что стол пустой.
  3. Не запускать печать без явного подтверждения пользователя.

---

## 4. Учёт пластика и Git

* Автоучёт катушек ведётся через `scripts/filament_tracker.py` (`data/spools.json`, `data/filament_ledger.jsonl`, `inventory.md`) + 24/7 фоновый демон `scripts/bambu_observer.py` (`bash scripts/observer_ctl.sh status`) и страховочные хуки `.agents/hooks.json`.
* Тяжёлые бинарники (`.stl`, `.3mf`, `.gcode`, `.step`) исключены в `.gitignore` — в Git хранятся воспроизводимые параметрические CAD-скрипты, профили, спецификации и отчёты QA.
