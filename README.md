# Bambu Lab P1S · AI CAD Design, Multi-Agent Review & Print Automation Kit

Набор скриптов, инженерных скиллов и многоагентных пайплайнов для **проектирования, автоматического ревью, headless-слайсинга, калибровки и печати 3D-деталей** на **Bambu Lab P1S** вместе с AI-агентом (Antigravity / MCP).

---

## Зачем это нужно

AI-агенты умеют писать параметрический CAD на Python (`manifold3d` / `trimesh`), но без инженерных проверок регулярно допускают 6 типовых ошибок:
1. **Хрупкие детали по межслойке Z («на глаз выглядит крепко»):** LLM оценивает прочность по коду или картинке и пропускает вертикальные ушки/консоли, которые на `PETG-CF` или морозе `-20°C` отламываются пальцами поперёк слоёв за `3–5 кгс`.
2. **«0 коллизий в CAD» ≠ рабочая сборка:** print-in-place механизм рассыпается в руках под наклоном (6-DOF побег), клинит в замкнутом кольце, люфтит на длинном рычаге или имеет отрицательный зазор против ответной детали.
3. **Перевёрнутые пирамиды на PEI:** высокая деталь на узкой ножке отрывается от стола в середине печати даже с бримом.
4. **Тихие правки после ревью:** мелкая правка фаски перед слайсом случайно зашивает flex-слот или создаёт нависание в воздухе.
5. **Самопроверка одним агентом:** агент, написавший CAD, склонен пропускать собственные ошибки в геометрии и G-code.
6. **Рутина вокруг принтера:** ручная перекладка `.3mf`, калибровка PA/Flow и ручной учёт остатков филамента в AMS.

Этот репозиторий закрывает все 6 задач: **детерминированный физический QA-харнес** (ортотропный Voxel-FEA + 6-DOF SDF/RRT взломщик сборок + правда G-code) + дисциплинарные скиллы + многоагентное ревью (где *проектировщик CAD* и *независимые проверяющие / Прокурор* — разные изолированные агенты) + управление Bambu Lab P1S по LAN.

---

## Что есть, что даёт и какие ограничения

| Компонент | Что это | Что даёт | Ограничения и требования |
| :--- | :--- | :--- | :--- |
| **`scripts/cad_physics_qa/`** (`run_qa.py`, `weakness_map.py`, `kinematics_qa.py`, `print_truth_qa.py`, `materials.py`) | **Физический QA-харнес (3 движка без угадывания LLM)** | 1) **Ортотропная Карта хрупкости (Voxel-FEA, `scipy.sparse`)**: без ручного задания сил прогоняет пары «подушечек пальцев» и выдаёт Топ-5 способов сломать деталь руками (`кгс`, `Z_DELAMINATION` по Цаю–Хиллу vs `XY_FRACTURE`, `-25°C` мороз) + 3D тепловые карты PNG + режим `--bonded` для скручиваемых/склеиваемых сборок и `run_scenario_fea(...)`.<br>2) **6-DOF SDF+RRT взломщик сборок**: точные зазоры (`manifold3d.min_gap`), люфты, 6-DOF поиск побега с усадкой `-0.16 мм` и наклонами `±12°` (+ 3-кадровая раскадровка), детектор кольцевого клина (`RING_DEADLOCK_JAM`) и коллизии чехлов с устройством.<br>3) **Правда печати + G-code**: PEI-устойчивость, послойный скан плавающих островов и реальный `--gcode` через Bambu Studio CLI с проверкой доли стенок в красных очагах FEA. | Voxel-FEA (`0.8–2.0 мм` шаг) работает за `2–7 сек` на любой сетке и даёт точную относительную картину (`2–5×` слабых зон и Z-расслоения), но на тонких криволинейных галтелях имеет ~15–25% погрешности относительно тетраэдрального МКЭ (`CalculiX`). Покрыто встроенным `pytest` (`tests/test_cad_physics_qa.py`). |
| **`.agents/skills/cad-strength-audit/SKILL.md`** | Однострочный скилл аудита на слом/прочность + авто-доработки CAD | По короткому запросу (*«проверь на прочность `<file.stl>` и поправь если надо»*) заставляет агента запустить `run_qa.py`, глазами разобрать тепловые карты, учесть граничные условия (`--bonded` / `run_scenario_fea` / посадку в чехол), доработать CAD за ≤4–5 билдов с сохранением посадок и сдать отчёт «Было → Стало». | Автономная доработка требует наличия исходного параметрического скрипта (`.py`/`.scad`); по голому STL агент выдаст точный диагноз и рецепт правок. |
| **`scripts/workflows/cad_audit_pipeline.py`** | Независимый **LLM-Прокурор** поверх физического QA | Запускает детерминированный `run_qa.py` → отдаёт JSON + тепловые карты/раскадровки изолированному read-only Прокурору (не имеет права перебить красный физический `FAIL` словами «вроде норм») → при необходимости гоняет целевой `run_scenario_fea`. | Написан под `run_workflow` в **Antigravity**. Для локального запуска без LLM используй напрямую `scripts/cad_physics_qa/run_qa.py`. |
| **`scripts/cad_qa.py`** | Быстрый авто-гейт STL на PEI (`trimesh` + `numpy`) | За 1 секунду ловит дырки/non-manifold, «перевёрнутые пирамиды» на PEI (отношение верха к подошве + площадь контакта), вылет центра масс за опору и нависания `>55°/60°` (отделяя плоские мосты `>85°`). | Лайт-проверка только стола PEI и нависаний; для прочности и сборок используй `scripts/cad_physics_qa/run_qa.py`. |
| **`.agents/skills/cad-dfam-qa/SKILL.md`** | 6 обязательных DFAM-гейтов для агента | Заставляет сначала печатать быстрый 1:1 тест-купон (`10–35 г`), считать рычажный люфт и усадку материала, делать 6-осевой escape-sweep для вставных деталей, проверять 2D-сечения flex-слотов и запрещает правки без повторного QA. | Это правила для LLM: сильные модели соблюдают их стабильно, слабые могут срезать углы. Для критичных деталей используй многоагентный workflow. |
| **`.agents/skills/synth-stand-engineering/SKILL.md`** | Референсный стандарт `v1.2.2` для жёстких модульных стоек | Проверенные допуски под `PETG-CF` / `PETG` без поддержек (2-слойные Voron-мосты под болты M4, 45° teardrop-отверстия, 60° V-карман под гайку DIN 934, 45° паз под демпферную ленту, запретные зоны стола P1S). | Заточен под настольные стойки/подставки (синтезаторы, микшеры, аудиоинтерфейсы), но узлы (Voron-мосты, teardrop, карманы гаек) применимы к любым деталям. |
| **`scripts/workflows/part_design_audit_pipeline.py`** | Многоагентный Pre-CAD аудит + апгрейд детали | Параллельно запускает **2 независимых read-only аудиторов** (*Fit/Ergonomics* + *Physics/DfAM*), затем *CAD-инженер* чинит все найденные проблемы и обязан пройти `cad_qa.py` с `0 FAIL`. | Написан под `run_workflow` в **Antigravity** (`agent`, `parallel`, `phase`, `schema`). В Claude Code / Cursor промпты и JSON-схемы переносятся 1-в-1, но раннер нужно адаптировать. |
| **`scripts/workflows/cad_review_loop_pipeline.py`** | Самокорректирующийся цикл CAD + послойный G-code + Visual QA | 3 параллельных форензика (геометрия + **парсинг КАЖДОГО слоя G-code** по всем типам линий + физика/трение) → цикл `CAD-инженер ↔ 3 независимых валидатора (включая визуального критика по Blender-рендерам)` до `3/3 PASS`. | Расходует заметно больше токенов (6–12 субагентов за прогон) — оправдан для сложных механизмов, print-in-place, защёлок и разбора брака, а не для простых деталей. Для 3D-рендеров нужен Blender (опционально, отключается флагом). |
| **`scripts/blender_stl_studio.py`** + **`.agents/skills/blender-stl-studio/SKILL.md`** | Headless студийный рендер STL и взрыв-схем (Blender 5.x Cycles) | Одной командой делает чистые студийные рендеры сборки и **взрыв-схему (exploded view)** с физическим Shadow Catcher (без шва горизонта), 4-точечным авто-светом, авто-кадрированием, шейдерами `PETG-CF`/`TPU`/`PLA`/`PETG`/нержавейки под `AgX` и `2×2` контакт-листом без Pillow. | Требует установленный **Blender 4/5** (протестировано на 5.1.2, Cycles CPU + OpenImageDenoise). Для взрыв-схемы сложной сборки лучше явно задать вектора `explode_offset` в `render_manifest.json`. |
| **`scripts/bambu_mcp.py`** (+ `find_bambu.py`, `bambu_probe.py`) | Zero-dependency MCP-сервер для Bambu Lab P1S | Агент напрямую видит статус/AMS/RFID/ошибки HMS, делает живой снимок с камеры стола (с отбрасыванием кэш-кадра ESP32-S3), управляет светом/температурой/паузой/стопом, грузит `.gcode.3mf` по FTPS и запускает печать. | Нужен **LAN Only Mode + Developer Mode** на принтере. Вживую откатан на **P1S + AMS** (для X1 в коде учтён `file:///sdcard/`, но на A1/X1 живых тестов не было). |
| **`scripts/bambu_slice.py`** | Headless CLI-слайсер поверх Bambu Studio | Режет STL/3MF без GUI, полностью разворачивает цепочки `inherits + include` (обычный CLI без этого теряет стартовый G-code), инжектит `M900` (Pressure Advance) и проверяет G-code до возврата. | Требует установленного **Bambu Studio**. Пути по умолчанию под **macOS** (`/Applications/BambuStudio.app/...`), на Linux/Win переопределяются через `BAMBU_STUDIO_BIN` и `BAMBU_PROFILES_ROOT`. |
| **`scripts/bambu_calibrate.py`** | CLI-автоматизация калибровки PA + Flow Rate | Одной командой режет официальные тесты Bambu (`PA Pattern`, `Flow Pass 1/2`), грузит на P1S, запускает и сохраняет итоговые `K` и `Flow Ratio` прямо в JSON-профиль. | Выбор лучшей плитки/угла остаётся за человеком — оценки по фото здесь нет. |
| **`scripts/bambu_observer.py`** + `filament_tracker.py` + `observer_ctl.sh` + `.agents/hooks.json` | 24/7 фоновый учёт пластика + хуки агента | Слушает MQTT принтера 24/7 и ловит **любые** печати (включая Bambu Handy и экран P1S), вытаскивает вес с SD-карты по FTPS, списывает фактический `%` при финише/стопе, обновляет `inventory.md`, коммитит и шлёт уведомление. | Автозапуск `observer_ctl.sh` сделан под **macOS LaunchAgent** (под Linux нужен `systemd`). Для катушек без RFID слот в `spools.json` надо обновлять командой `mount`. |

---

## 🤖 Инструкция для AI-агента (если тебе передали этот репозиторий)

При запросе спроектировать, проверить, нарезать или напечатать 3D-деталь действуй в следующем порядке:

1. **Прочитай правила проекта до первого CAD-скрипта:**
   * `AGENTS.md` — ограничения P1S, материалы, запретные зоны стола (`cutter [0..25, 0..35]`, полоса продувки `Y < 12 мм`).
   * `.agents/skills/cad-dfam-qa/SKILL.md` — 6 обязательных гейтов перед слайсингом и печатью.
   * `.agents/skills/cad-strength-audit/SKILL.md` — силовой аудит на слом/межслойку Z, развал механизмов, посадку в чехол и замкнутая авто-доработка CAD.
   * Для стоек/подставок под оборудование — также `.agents/skills/synth-stand-engineering/SKILL.md`.
   * Для студийных рендеров и взрыв-схем — `.agents/skills/blender-stl-studio/SKILL.md` + `scripts/blender_stl_studio.py`.
2. **Куда класть модели:** каждый проект в отдельную папку `models/<part_name>/` (параметрический скрипт `.py`/`.scad`, `*_spec.json`, превью `.png`). Бинарники `.stl` / `.3mf` / `.gcode` исключены в `.gitignore`.
3. **Обязательный физический QA-гейт перед любым слайсом:**
   ```bash
   PYTHONPATH=. .venv_cad/bin/python scripts/cad_physics_qa/run_qa.py models/<part>/<file>.stl \
     --material PETG-CF --cold --out-dir /tmp/qa_out
   # Составные скручиваемые/склеиваемые узлы:
   PYTHONPATH=. .venv_cad/bin/python scripts/cad_physics_qa/run_qa.py partA.stl partB.stl --bonded --material PETG-CF
   # Быстрый лайт-чек только стола PEI:
   .venv_cad/bin/python scripts/cad_qa.py --plate models/<part>/*plate*.stl
   ```
   Любой `FAIL` (`Z_DELAMINATION < 8 кгс` на силовом узле, `KINEMATIC_ESCAPE`, `RING_DEADLOCK_JAM`, `STATIC_COLLISION`, `PEI_INSTABILITY`, непреднамеренный `OV60 > 0`) исправлять до слайсинга. Любая правка CAD-кода после проверки обнуляет `PASS` и требует повторного прогона.
4. **Когда запускать многоагентные воркфлоу (`run_workflow`):**
   * Независимый силовой/кинематический аудит готового STL с LLM-Прокурором → `scripts/workflows/cad_audit_pipeline.py`.
   * Новая деталь под реальный прибор/объект или аудит пачки деталей → `scripts/workflows/part_design_audit_pipeline.py` (пример: `scripts/workflows/examples/stand_audit_pipeline.py`).
   * Print-in-place механизм, проблемная посадка, разбор реального брака после печати, сложная кинематика → `scripts/workflows/cad_review_loop_pipeline.py` (пример: `scripts/workflows/examples/print_in_place_qa_pipeline.py`).
5. **5 жёстких запретов:**
   * ❌ Не вызывать `bambu_start_print` без свежего снимка камеры (`bambu_camera_snapshot`) и подтверждения человека, что стол пустой.
   * ❌ Не запускать долгую печать (`>1.5 ч` / `>50 г`) с новыми разъёмными узлами без 1:1 тест-купона (`10–35 г`) на быстром R&D-профиле.
   * ❌ Не масштабировать деталь (напр. 50%) для теста посадки — зазоры не масштабируются линейно.
   * ❌ Не подавать `TPU 95A` через AMS (`use_ams=False`) и не резать `PETG-CF` / абразивы без подтверждения закалённого сопла (`Hardened Steel`).
   * ❌ Не принимать нарезку без проверки реального `.gcode.3mf` (вес, время, `;===== machine: P1S-0.4`, нагрев `M140`/`M109`, зазоры по слоям).

---

## Структура репозитория

```text
.
├── AGENTS.md                                      # Инструкции для AI-агента (3D-печать и CAD QA)
├── .agents/
│   ├── hooks.json                                 # Хуки Antigravity: автоучёт пластика + контроль git-коммитов
│   └── skills/
│       ├── cad-dfam-qa/SKILL.md                   # 6 жёстких инженерных QA-гейтов перед слайсом и печатью
│       ├── cad-strength-audit/SKILL.md            # Силовой аудит на слом/Z-расслоение/сборки и цикл доработки CAD
│       ├── blender-stl-studio/SKILL.md            # Студийный Cycles-рендер STL и взрыв-схем (exploded view)
│       └── synth-stand-engineering/SKILL.md       # Референсный стандарт v1.2.2 (узкая база, Voron-мосты, M4)
├── scripts/
│   ├── cad_physics_qa/                            # Детерминированный физический QA-харнес (FEA + 6-DOF + G-code)
│   │   ├── run_qa.py                              # Единый CLI (одиночные детали, --bonded сборки, --gcode, PNG)
│   │   ├── weakness_map.py                        # Ортотропный Voxel-FEA (Карта хрупкости + run_scenario_fea)
│   │   ├── kinematics_qa.py                       # 6-DOF SDF+RRT взломщик сборок, зазоры min_gap, RING_DEADLOCK
│   │   ├── print_truth_qa.py                      # PEI + плавающие острова + реальный Bambu CLI G-code аудит
│   │   └── materials.py                           # Ортотропные карты PETG-CF / PETG / PLA / TPU (+ мороз -25°C)
│   ├── cad_qa.py                                  # Быстрый QA-гейт STL на PEI (устойчивость, CoM, OV60)
│   ├── blender_stl_studio.py                      # Headless Blender 5.x Cycles студийный рендер + взрыв-схема + 2×2 лист
│   ├── bambu_mcp.py                               # Zero-dep MCP-сервер для Bambu Lab P1S (MQTT/FTPS/Cam/CLI)
│   ├── bambu_slice.py                             # Headless CLI-слайсер (inherits + include + M900 PA + verify)
│   ├── bambu_calibrate.py                         # Автоматизация PA Pattern + Flow Rate Pass 1 / 2
│   ├── bambu_observer.py                          # 24/7 фоновый MQTT+FTPS демон автоучёта пластика
│   ├── observer_ctl.sh                            # Установка/управление observer как macOS LaunchAgent
│   ├── filament_tracker.py                        # Zero-dep трекер катушек (spools.json + ledger + inventory.md)
│   ├── find_bambu.py / bambu_probe.py             # Поиск P1S в локальной сети и быстрая телеметрия
│   ├── agy_hook.py                                # Обработчик хуков Antigravity
│   └── workflows/
│       ├── cad_audit_pipeline.py                  # Независимый LLM-Прокурор поверх физического QA + тепловых карт
│       ├── part_design_audit_pipeline.py          # Универсальный Pre-CAD аудит (2 агента) → CAD → cad_qa.py
│       ├── cad_review_loop_pipeline.py            # Универсальный цикл (3 форензика → CAD ↔ 3 валидатора)
│       └── examples/
│           ├── stand_audit_pipeline.py            # Пример: аудит и апгрейд модульных стоек
│           └── print_in_place_qa_pipeline.py      # Пример: форензик и доводка print-in-place механизма
├── tests/
│   └── test_cad_physics_qa.py                     # Автономный pytest физического харнеса (0 внешних STL)
├── profiles/
│   ├── filament/                                  # Откалиброванные JSON-профили PETG-CF / PETG под P1S 0.4 мм
│   └── process/                                   # Профиль 0.20 мм (4 стенки, Gyroid 20%, Arachne)
├── data/spools.example.json                       # Пример базы катушек для filament_tracker.py
├── inventory.md                                   # Таблица остатков пластика (синхронизируется автоматически)
├── .env.bambu.example                             # Шаблон подключения к принтеру
├── mcp.example.json                               # Шаблон подключения MCP-сервера bambu-p1s
└── requirements-cad.txt                           # Python-зависимости для CAD/QA (trimesh, manifold3d, numpy...)
```

---

## Быстрый старт (5 минут)

### 1. Окружение для CAD, физического QA и самотестирование
Сетевые скрипты (`bambu_mcp.py`, `bambu_observer.py`, `filament_tracker.py`) работают на стандартном Python 3 без зависимостей. Для физического QA (`scripts/cad_physics_qa/`), `cad_qa.py` и 3D-генерации:

```bash
python3 -m venv .venv_cad
.venv_cad/bin/pip install -r requirements-cad.txt

# Проверка работы всех 3 физических движков (кантилевер, Z-расслоение, --bonded, 6-DOF RRT, PEI):
PYTHONPATH=. .venv_cad/bin/pytest -v tests/test_cad_physics_qa.py

# Силовой + PEI + G-code аудит одиночной детали (выдаст JSON + тепловую карту PNG):
PYTHONPATH=. .venv_cad/bin/python scripts/cad_physics_qa/run_qa.py models/my_part/part.stl \
  --material PETG-CF --cold --gcode --out-dir /tmp/qa_out

# Составной скручиваемый/склеиваемый узел (PEI по каждой детали отдельно + FEA в сборе):
PYTHONPATH=. .venv_cad/bin/python scripts/cad_physics_qa/run_qa.py partA.stl partB.stl \
  --bonded --material PETG-CF --out-dir /tmp/qa_out

# Проверка развала print-in-place механизма или посадки чехла против мокапа устройства:
PYTHONPATH=. .venv_cad/bin/python scripts/cad_physics_qa/kinematics_qa.py case.stl device_mockup.stl \
  --png /tmp/qa_out/escape.png
```

### 2. Подключение Bambu Lab P1S (LAN Only + Developer Mode)
1. На экране P1S включи **LAN Only Mode** и **Developer Mode** (на прошивках `01.08.02+` без Developer Mode принтер отклоняет команды записи по MQTT).
2. Найди принтер в сети и создай `.env.bambu` (он в `.gitignore`, в Git не попадёт):
   ```bash
   python3 scripts/find_bambu.py
   cp .env.bambu.example .env.bambu
   # пропиши BAMBU_IP и 8-значный BAMBU_ACCESS_CODE (серийник автоопределится из TLS-сертификата)
   ```
3. Проверь связь, камеру, свет и FTPS:
   ```bash
   python3 scripts/bambu_mcp.py --self-test
   ```

### 3. Подключение MCP-сервера к AI-агенту
Скопируй `mcp.example.json` в конфиг MCP твоей IDE/агента и подставь абсолютный путь к `scripts/bambu_mcp.py`.
Агент получит 9 инструментов: `bambu_status`, `bambu_camera_snapshot`, `bambu_light`, `bambu_control`, `bambu_set_temp`, `bambu_list_files`, `bambu_upload_file`, `bambu_start_print`, `bambu_slice_cli`.

### 4. Запуск многоагентных пайплайнов (`run_workflow`)

**Вариант A — Независимый LLM-Прокурор поверх физического QA (Карта хрупкости + 6-DOF + G-code):**
```json
{
  "ScriptPath": "/abs/path/to/bambu-cad-qa-kit/scripts/workflows/cad_audit_pipeline.py",
  "Description": "Физический аудит детали с независимым LLM-Прокурором",
  "Args": {
    "stls": ["/abs/path/to/models/my_bracket/part.stl"],
    "product_brief": "Кронштейн на грудь под прибор 300 г, зима -20°C, печать без поддержек",
    "material": "PETG-CF",
    "cold_weather": true,
    "run_gcode": true,
    "out_dir": "/tmp/cad_audit_out"
  }
}
```

**Вариант B — Pre-CAD аудит и апгрейд новой детали:**
```json
{
  "ScriptPath": "/abs/path/to/bambu-cad-qa-kit/scripts/workflows/part_design_audit_pipeline.py",
  "Description": "Pre-CAD аудит и доводка детали",
  "Args": {
    "parts": ["my_bracket"],
    "mode": "audit_and_update",
    "material": "PETG-CF",
    "target_device": "Описание прибора/узла, к которому крепится деталь"
  }
}
```

**Вариант C — Разбор брака / сложного print-in-place механизма в цикле до `3/3 PASS`:**
```json
{
  "ScriptPath": "/abs/path/to/bambu-cad-qa-kit/scripts/workflows/cad_review_loop_pipeline.py",
  "Description": "Самокорректирующийся CAD + G-code + Visual QA цикл",
  "Args": {
    "part": "my_mechanism",
    "problem_statement": "После печати заедает шарнир на нижних слоях",
    "material": "PLA",
    "max_iters": 3,
    "enable_blender_renders": true,
    "printed_3mf": "my_mechanism_v1.gcode.3mf"
  }
}
```

### 5. Headless-слайсинг, калибровка и 24/7 трекер пластика

```bash
# Headless-слайс через Bambu Studio + проверка G-code
python3 scripts/bambu_slice.py models/my_part/part.stl \
  --output-dir models/my_part \
  --output-name part_p1s.gcode.3mf \
  --process "P1S Commercial 0.20mm PETG" \
  --filament "P1S Bestfilament PETG"

# Калибровка нового пластика: PA -> Flow Pass 1 -> запись в профиль
python3 scripts/bambu_calibrate.py pa --filament "P1S Bestfilament PETG" --slot 4 --tag petg_black --upload
python3 scripts/bambu_calibrate.py flow1 --filament "P1S Bestfilament PETG" --slot 4 --tag petg_black --k 0.038 --upload
python3 scripts/bambu_calibrate.py apply --filament "P1S Bestfilament PETG" --k 0.038 --flow 0.95

# Учёт катушек + 24/7 фоновый демон на macOS
cp data/spools.example.json data/spools.json
python3 scripts/filament_tracker.py sync-md
bash scripts/observer_ctl.sh install
bash scripts/observer_ctl.sh status
```

### 6. Студийные рендеры и взрыв-схема (Blender Cycles)

```bash
# Быстрый 4-ракурсный студийный рендер одного STL (0 внешних зависимостей)
/Applications/Blender.app/Contents/MacOS/Blender --factory-startup --background \
  --python scripts/blender_stl_studio.py -- \
  --stl models/my_part/part.stl --material petg_cf --samples 48 --out models/my_part/renders

# Сборка из нескольких STL + взрыв-схема (exploded view) по JSON-манифесту
/Applications/Blender.app/Contents/MacOS/Blender --factory-startup --background \
  --python scripts/blender_stl_studio.py -- \
  --manifest models/my_part/render_manifest.json
```

Формат `render_manifest.json`, список пресетов материалов (`petg_cf`, `tpu_orange`, `pla_matte`, `stainless`, кастомные `#RRGGBB`) и правила раскладки взрыв-схемы описаны в `.agents/skills/blender-stl-studio/SKILL.md`.
