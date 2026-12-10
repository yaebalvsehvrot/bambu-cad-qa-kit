# Bambu Lab P1S · AI CAD Design, Multi-Agent Review & Print Automation Kit

Набор скриптов, инженерных скиллов и многоагентных пайплайнов для **проектирования, автоматического ревью, headless-слайсинга, калибровки и печати 3D-деталей** на **Bambu Lab P1S** вместе с AI-агентом (Antigravity / MCP).

---

## Зачем это нужно

AI-агенты умеют писать параметрический CAD на Python (`manifold3d` / `trimesh`), но без инженерных проверок регулярно допускают 5 типовых ошибок:
1. **«0 коллизий в CAD» ≠ рабочая посадка:** деталь люфтит на длинном рычаге, защёлка не держит из-за усадки PETG, либо print-in-place механизм сваривается на 1–2 слое.
2. **Перевёрнутые пирамиды на PEI:** высокая деталь на узкой ножке отрывается от стола в середине печати даже с бримом.
3. **Тихие правки после ревью:** мелкая правка фаски перед слайсом случайно зашивает flex-слот или создаёт нависание в воздухе.
4. **Самопроверка одним агентом:** агент, написавший CAD, склонен пропускать собственные ошибки в геометрии и G-code.
5. **Рутина вокруг принтера:** ручная перекладка `.3mf`, калибровка PA/Flow и ручной учёт остатков филамента в AMS.

Этот репозиторий закрывает все 5 задач: локальный QA-скрипт + дисциплинарные скиллы + многоагентное ревью (где *проектировщик CAD* и *независимые проверяющие* — разные изолированные агенты) + управление Bambu Lab P1S по LAN.

---

## Что есть, что даёт и какие ограничения

| Компонент | Что это | Что даёт | Ограничения и требования |
| :--- | :--- | :--- | :--- |
| **`scripts/cad_qa.py`** | Авто-гейт STL перед слайсом (`trimesh` + `numpy`) | За 1 секунду ловит дырки/non-manifold, «перевёрнутые пирамиды» на PEI (отношение верха к подошве + площадь контакта), вылет центра масс за опору и нависания `>55°/60°` (отделяя плоские мосты `>85°`). | Проверяет геометрию меша и устойчивость на столе, но не считает прочность по слоям и не заменяет проверку сопряжений. |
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
   * Для стоек/подставок под оборудование — также `.agents/skills/synth-stand-engineering/SKILL.md`.
   * Для студийных рендеров и взрыв-схем — `.agents/skills/blender-stl-studio/SKILL.md` + `scripts/blender_stl_studio.py`.
2. **Куда класть модели:** каждый проект в отдельную папку `models/<part_name>/` (параметрический скрипт `.py`/`.scad`, `*_spec.json`, превью `.png`). Бинарники `.stl` / `.3mf` / `.gcode` исключены в `.gitignore`.
3. **Обязательный локальный гейт перед любым слайсом:**
   ```bash
   .venv_cad/bin/python scripts/cad_qa.py models/<part>/*.stl
   .venv_cad/bin/python scripts/cad_qa.py --plate models/<part>/*plate*.stl
   ```
   Любой `FAIL` или непреднамеренный `OV60 > 0` исправлять до слайсинга. Любая правка CAD-кода после проверки обнуляет `PASS` и требует повторного прогона `cad_qa.py` и затронутых 2D-сечений.
4. **Когда запускать многоагентные воркфлоу (`run_workflow`):**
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
│       ├── blender-stl-studio/SKILL.md            # Студийный Cycles-рендер STL и взрыв-схем (exploded view)
│       └── synth-stand-engineering/SKILL.md       # Референсный стандарт v1.2.2 (узкая база, Voron-мосты, M4)
├── scripts/
│   ├── cad_qa.py                                  # Автоматический QA-гейт STL (PEI-устойчивость, CoM, OV60)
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
│       ├── part_design_audit_pipeline.py          # Универсальный Pre-CAD аудит (2 агента) → CAD → cad_qa.py
│       ├── cad_review_loop_pipeline.py            # Универсальный цикл (3 форензика → CAD ↔ 3 валидатора)
│       └── examples/
│           ├── stand_audit_pipeline.py            # Пример: аудит и апгрейд модульных стоек
│           └── print_in_place_qa_pipeline.py      # Пример: форензик и доводка print-in-place механизма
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

### 1. Окружение для CAD и `cad_qa.py`
Сетевые скрипты (`bambu_mcp.py`, `bambu_observer.py`, `filament_tracker.py`) работают на стандартном Python 3 без зависимостей. Для `cad_qa.py`, 3D-генерации и анализа G-code:

```bash
python3 -m venv .venv_cad
.venv_cad/bin/pip install -r requirements-cad.txt
.venv_cad/bin/python scripts/cad_qa.py --help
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

**Вариант A — Pre-CAD аудит и апгрейд новой детали:**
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

**Вариант B — Разбор брака / сложного print-in-place механизма в цикле до `3/3 PASS`:**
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
