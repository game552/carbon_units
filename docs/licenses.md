# Лицензии, данные и сторонние компоненты

Документ фиксирует проверку лицензионных требований проекта. Это не юридическое
заключение: перед публикацией или коммерческим использованием проверьте условия
первоисточников и выбранную лицензию на собственный код.

## Источники данных

| ID | Продукт | Лицензия / условия | Обязательная атрибуция |
| --- | --- | --- | --- |
| `CCI_V7` | ESA CCI Biomass — биомасса, неопределённость и изменение | [условия](https://artefacts.ceda.ac.uk/licences/specific_licences/esacci_biomass_terms_and_conditions_v2.pdf)<br>Использование для любых целей с указанием источника по условиям ESA CCI. Распространяются подготовленные вырезки продукта. | Santoro M.; Cartus O. (2026), ESA Biomass CCI, v7.0, NERC EDS CEDA. Acknowledge ESA Climate Change Initiative and Biomass CCI team; cite DOI. |
| `S2_L2A` | Copernicus Sentinel-2 L2A через каталог Earth Search | [условия](https://sentinels.copernicus.eu/documents/247904/690755/Sentinel_Data_Legal_Notice)<br>Условия Sentinel разрешают воспроизведение, распространение и изменение с указанием источника. | Contains modified Copernicus Sentinel data 2019–2024. Access via Element 84 Earth Search. |
| `GFC_2025_V113` | Hansen Global Forest Change — изменения древесного покрова | [условия](https://creativecommons.org/licenses/by/4.0/)<br>CC BY 4.0: распространение и изменение с указанием авторства и выполненной обработки. | Hansen et al. (2013), High-Resolution Global Maps of 21st-Century Forest Cover Change; data update 2025 v1.13, University of Maryland / GLAD. Native-grid crops and band stack. |
| `MODIS_MCD64A1_061` | MODIS MCD64A1 — месячный продукт гарей | [условия](https://developers.google.com/earth-engine/datasets/catalog/MODIS_061_MCD64A1)<br>Условия LP DAAC допускают последующее использование и распространение без ограничений. | Giglio L.; Justice C.; Boschetti L.; Roy D., MODIS/Terra+Aqua Burned Area Monthly L3 Global 500m SIN Grid V061. NASA LP DAAC. DOI 10.5067/MODIS/MCD64A1.061. Access via Microsoft Planetary Computer. |
| `IPCC_FOREST_2006` | Руководящие принципы МГЭИК 2006 — лесные земли | [условия](https://www.ipcc.ch/copyright/)<br>Приведены значение коэффициента 0,47 и библиографическая ссылка. | IPCC (2006), Guidelines for National Greenhouse Gas Inventories, Volume 4, Chapter 4, Table 4.3. |
| `IPCC_GENERIC_2006` | Руководящие принципы МГЭИК 2006 — общие методы | [условия](https://www.ipcc.ch/copyright/)<br>Приведены метод разности запасов и библиографическая ссылка. | IPCC (2006), Guidelines for National Greenhouse Gas Inventories, Volume 4, Chapter 2. |
| `MCHS_20210820` | Сообщение МЧС России о пожаре в Мордовском заповеднике | не указана — приведена ссылка на сообщение без перепечатки текста и изображений. | МЧС России, 20 августа 2021 года. |
| `CASE_RULES_V1` | Правила углеродного расчёта для кейса SR Data | не указана — геометрии, метаданные и сценарные таблицы доступны для использования с указанием кейса и сохранением пометки о сценарном характере. | Космохакатон, кейс SR Data. Базовая линия и параметры являются условиями сценарного расчёта. |

### Замечания по данным

- **ESA CCI Biomass (`CCI_V7`)**: использование разрешено при указании источника по
  условиям ESA CCI; `CCI_LICENSE_ACCEPTED=1` в `.env` означает, что вы приняли эти
  условия. Если согласия нет — установите `CCI_LICENSE_ACCEPTED=0`.
- **Copernicus Sentinel-2 (`S2_L2A`)**: обязательна строка
  «Contains modified Copernicus Sentinel data 2019–2024. Access via Element 84 Earth Search.»
  и ссылка на Sentinel Data Legal Notice.
- **Hansen GFC (`GFC_2025_V113`)**: CC BY 4.0 — при распространении укажите авторов,
  ссылку на лицензию и изменения (native-grid crops and band stack).
- **MODIS MCD64A1 (`MODIS_MCD64A1_061`)**: условия LP DAAC допускают распространение
  без ограничений; атрибуция/DOI приведены в таблице выше.
- **IPCC (`IPCC_FOREST_2006`, `IPCC_GENERIC_2006`)**: используются коэффициент и метод,
  в отчёте должна сохраняться библиографическая ссылка; ссылка на copyright IPCC.
- **МЧС России (`MCHS_20210820`)**: используется только ссылка на сообщение, без
  перепечатки текста/изображений; отдельная лицензия не указана.
- **CASE_RULES_V1**: `license_url` не указан, а `../case_statement.pdf` отсутствует в
  репозитории — получите и сохраните условия кейса/разрешение правообладателя.
- Файлы `app/data` не входят в git; при передаче данных третьим лицам проверьте
  `file_catalog.csv` (`license_source_ids`) и сохраняйте провенанс/атрибуцию.

## Карта

- Подложка Esri World Imagery (`server.arcgisonline.com`) используется с атрибуцией
  «Powered by Esri — Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community»
  в `web/src/components/MapView.tsx`. Для продакшена проверьте условия Esri World Imagery
  (включая ограничения на способ доступа/нагрузку) или замените подложку на лицензированную.

## Сторонние библиотеки

Прямые зависимости (все — разрешительные лицензии):

| Компонент | Лицензия |
| --- | --- |
| fastapi, pydantic, SQLAlchemy, alembic, pyproj, pytest, ruff | MIT |
| uvicorn, shapely, rasterio, httpx | BSD-3-Clause |
| numpy | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| maplibre-gl | BSD-3-Clause |
| react, react-dom, react-router-dom, vite, @vitejs/plugin-react | MIT |
| typescript | Apache-2.0 |
| nginx (образ web), Python (образ api) | BSD-2-Clause / PSF-2.0 |

Транзитивные зависимости Python включают, например, `certifi` (MPL-2.0), `anyio`,`httpcore`, `h11`, `idna`, `Mako`, `MarkupSafe`, `PyYAML`, `typing_extensions`(BSD/MIT/PSF). При распространении образа/сборки сохраните тексты лицензий иcopyright-уведомления из пакетов; для JS-бандла при необходимости добавьте`THIRD_PARTY_NOTICES` с лицензиями npm-пакетов.

## Собственный код

- В корне репозитория нет файла `LICENSE`: перед публикацией/передачей кода  выберите лицензию и добавьте её (или явно оставьте код закрытым).
- В отчёте/UI показываются провенанс-записи и блок атрибуции источников;  для внешних публикаций сохраняйте `docs/licenses.md` вместе с данными/отчётом.
