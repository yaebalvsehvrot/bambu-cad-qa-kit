---
name: blender-stl-studio
description: Фотореалистичный headless-рендер 3D CAD-моделей (.stl) и взрыв-схем (exploded view) в Blender 5.x Cycles (CPU + OpenImageDenoise + AgX): физический Shadow Catcher без шва горизонта, откалиброванные шейдеры PETG-CF / PETG / PLA / TPU / нержавейки, авто-масштабируемый 4-точечный свет, авто-кадрирование и сборка 2×2 студийного контакт-листа через `scripts/blender_stl_studio.py`. Использовать всегда, когда нужно сделать чистые студийные превью, рендеры сборки или взрыв-схему 3D-деталей.
---

# Скилл: Студийный рендер STL и взрыв-схем в Blender Cycles (`blender-stl-studio`)

Стандарт получения чистых индустриальных студийных рендеров 3D-печатных деталей и многокомпонентных сборок (включая **взрыв-схему / exploded view**) в headless Blender 5.x одной командой без ручной настройки камер, света и швов горизонта.

---

## 1. Штатный запуск (`scripts/blender_stl_studio.py`)

Скрипт работает на встроенном Python + NumPy самого Blender (внешние пакеты не нужны), автоматически:
* включает **Cycles CPU + OpenImageDenoise + AgX (`AgX - Punchy`, `exposure = -0.22`)**;
* ставит физический пол **Shadow Catcher (`Z = 0`)** и заземляет сборку по нижней вершине;
* масштабирует 4-точечную схему света (Key + Fill + 2 холодных контровых Rim-стрипа для рельефа тёмного карбона) и дистанцию камеры под реальный bounding box детали;
* сохраняет прозрачные `out/rgba/*.png`, композитит их на бесшовный студийный градиент (`#FAF9F5 → #E8E5DD`, 0 швов горизонта) и склеивает `studio_overview.png` (`2×2`).

### Быстрый рендер одной детали (4 ракурса + контакт-лист)
```bash
/Applications/Blender.app/Contents/MacOS/Blender --factory-startup --background \
  --python scripts/blender_stl_studio.py -- \
  --stl models/<part>/part.stl \
  --material petg_cf \
  --samples 48 --res 1400x1050 \
  --out models/<part>/renders
```

### Сборка из нескольких STL + взрыв-схема (через JSON-манифест — основной режим)
Создай `models/<part>/render_manifest.json` и запусти:
```bash
/Applications/Blender.app/Contents/MacOS/Blender --factory-startup --background \
  --python scripts/blender_stl_studio.py -- \
  --manifest models/<part>/render_manifest.json
```

*(На Linux/Windows замени путь к бинарнику `blender`; для быстрого прогона используй `--samples 32 --res 1200x900`, для финального — `--samples 64 --res 1600x1200`; отдельные виды можно перерендерить через `--only 04_exploded`.)*

---

## 2. Шаблон манифеста для сборки и взрыв-схемы (`render_manifest.json`)

```json
{
  "out_dir": "renders",
  "samples": 64,
  "res": "1600x1200",
  "backdrop": "paper",
  "exposure": -0.22,
  "parts": [
    {
      "name": "main_shell",
      "stl": "shell.stl",
      "material": "petg_cf",
      "offset": [0, 0, 0],
      "explode_offset": [0, 0, 0]
    },
    {
      "name": "tpu_liner",
      "stl": "tpu_liner.stl",
      "material": "tpu_orange",
      "offset": [0, 0, 0],
      "explode_offset": [0, 0, 60]
    },
    {
      "name": "front_visor",
      "stl": "visor.stl",
      "material": "petg_cf",
      "offset": [0, 0, 0],
      "explode_offset": [0, 16, 115]
    },
    {
      "name": "side_clip",
      "stl": "clip.stl",
      "material": "tpu_orange",
      "offset": [0, 0, 0],
      "explode_offset": [-42, 0, 0]
    },
    {
      "name": "bolts_m4",
      "stl": "bolts.stl",
      "material": "stainless",
      "offset": [0, 0, 0],
      "explode_offset": [0, 0, 26]
    },
    {
      "name": "hex_tool",
      "stl": "hex_driver.stl",
      "material": "petg_cf",
      "in_views": ["04_exploded"],
      "offset": [46, -54, 135],
      "rot_deg": [0, -90, 0],
      "explode_offset": [0, 0, 0]
    }
  ],
  "views": [
    {
      "name": "01_hero_front_left",
      "azimuth_deg": -28,
      "elevation_deg": 14,
      "lens": 68,
      "root_rot_deg": [82, 0, 0],
      "exploded": false
    },
    {
      "name": "02_hero_front_right",
      "azimuth_deg": 32,
      "elevation_deg": 15,
      "lens": 68,
      "root_rot_deg": [82, 0, 0],
      "exploded": false
    },
    {
      "name": "03_rear_3q",
      "azimuth_deg": 152,
      "elevation_deg": 14,
      "lens": 68,
      "root_rot_deg": [94, 0, 0],
      "exploded": false
    },
    {
      "name": "04_exploded",
      "azimuth_deg": -34,
      "elevation_deg": 21,
      "lens": 62,
      "root_rot_deg": [85, 0, 0],
      "exploded": true,
      "explode_guides": false
    }
  ]
}
```

### Полезные опции манифеста
* **`backdrop`:** `"paper"` (тёплая студийная бумага `#FAF9F5 → #E8E5DD`, по умолчанию), `"white"`, `"dark"` (графит `#202329 → #0F1115`, хорош для светлых/ярких деталей).
* **`in_views`:** ограничивает, на каких видах видна деталь (например, скрыть референсный прибор на виде «пустой корпус» или показать ключ/фурнитуру только на `04_exploded`).
* **`explode_guides: true`:** добавляет тонкие направляющие оси между собранной и разнесённой позицией деталей (удобно, когда нужно показать соосность болтов/гаек).
* **`auto_explode: true`:** если у деталей не задан `explode_offset`, разносит их автоматически от центра сборки (подходит для быстрого черновика, для чистовой подачи лучше задавать реальные оси сборки вручную).

---

## 3. Откалиброванные шейдеры материалов (под AgX)

Все пресеты настроены под `AgX - Punchy` и низкий ambient (`0.16`), чтобы чёрный карбон не превращался в мыльно-серый, а оранжевый TPU не выгорал в бледный «персик»:

| Пресет `material` | Внешний вид | Поддержка кастомного `"color": "#RRGGBB"` |
| :--- | :--- | :---: |
| `petg_cf` | Глубокий матовый карбон с микро-фактурой и вариацией roughness (`0.42–0.59`) | Да |
| `tpu_orange` | Насыщенный сигнально-оранжевый TPU 95A с лёгкой матовой шагренью | Да (`tpu` + `#RRGGBB`) |
| `tpu_black` | Матовая чёрная резина / TPU 95A | Да |
| `petg_black` | Полуглянцевый сатиновый чёрный PETG с чётким бликом | Да (`petg` + `#RRGGBB`) |
| `petg_white` | Чистый тёплый белый PETG/PLA | Да |
| `pla_matte` | Матовый PLA (универсальный под любой цвет) | Да |
| `pla_silk` | Шёлковый PLA с металлическим отливом | Да |
| `stainless` | Шлифованная нержавейка A2 (болты, гайки, штифты) | Да |
| `brass` | Сатиновая латунь (вплавляемые гайки, втулки) | Да |
| `anodized_dark` | Тёмный анодированный алюминий | Да |
| `nylon_blue` | Синее нейлоновое кольцо гайки DIN 985 | Да |

---

## 4. Правила хорошей «взрыв-схемы» (Exploded View)

1. **Якорь в центре:** основная несущая деталь (`shell` / `base` / `frame`) всегда остаётся в `explode_offset: [0, 0, 0]`.
2. **Только реальные оси сборки:** каждая деталь отъезжает строго по тому направлению, по которому реально вставляется в жизни (`±X`, `±Y`, `±Z`), в логическом порядке слоёв:
   * крепёж (болты/гайки/шайбы) между корпусом и ответкой: `22–35 мм`;
   * внутренние вставки / лайнеры: `50–70 мм`;
   * внешние крышки / козырьки: `95–130 мм`;
   * боковые клипсы / заглушки: в сторону `-X / +X` на `35–50 мм`;
   * симметричные половинки / парные уши: дополнительно развести на `±12–16 мм`, чтобы в зазоре читался замок (`shiplap` / паз-шип) и гайки.
3. **Камера для взрыва:** чуть выше и шире обычного hero-ракурса (`elevation_deg: 20–24`, `lens: 60–64`, `azimuth_deg: -32..-38`), чтобы слои читались каскадом и не наезжали друг на друга.
4. **Ориентация корпуса (`root_rot_deg`):** если деталь в STL лежит на спине (в печатной ориентации `Z = 0`), поставь её на торец через `root_rot_deg` (например `[82, 0, 0]` — лёгкий естественный наклон назад как на витрине). Скрипт сам опустит нижнюю точку на пол Shadow Catcher (`Z = 0`).

---

## 5. Обязательный визуальный контроль + нюансы Blender 5.x

* **Всегда открывай результат через `read_file`** (`studio_overview.png` и проблемные кадры) и проверяй:
  1. Ни одна деталь не обрезана краем кадра (если тесно — поставь `fill_ratio: 0.68` или `dist_mult: 1.15` во view).
  2. На взрыв-схеме нет перекрывающихся/слипшихся деталей и понятно, куда что вставляется.
  3. Тени на полу мягкие и заземляют деталь (объект не висит в воздухе).
* **Нюансы Blender 5.x (уже учтены в скрипте, но важно при кастомных правках):**
  * на Apple Silicon в headless-режиме (`--background`) всегда используй `CYCLES` + `CPU` + `OPENIMAGEDENOISE` (Metal в фоне может зависнуть);
  * импорт STL в Blender 4/5 делается через `bpy.ops.wm.stl_import(filepath=...)` (старый `import_mesh.stl` удалён);
  * STL-координаты идут в миллиметрах — поэтому `clip_end >= 8000` и энергия AREA-источников масштабируется пропорционально квадрату дистанции.
