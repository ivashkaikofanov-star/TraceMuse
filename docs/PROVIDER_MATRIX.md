# Провайдеры TraceMuse

API поиска возвращает кандидатов. Для установления условий TraceMuse сверяет опубликованное изображение и привязку к записи, а для универсальных результатов читает карточку источника. Публичные API и ключи для поиска дают доступ к каталогу, условия на файлы проверяются отдельно.

| Провайдер | Доступ и возможности | Проверка и ограничения |
| --- | --- | --- |
| [Wikimedia Commons](https://www.mediawiki.org/wiki/API:Main_page) | Без ключа. SHA-1, текст, карточка, метаданные и превью | API ответил в Cloud. Лицензия относится к файлу, совпадение подтверждается хешем или изображением |
| [Яндекс.Картинки](https://yandex.ru/images/) | Обратный поиск без ключа в существующей интеграции | Живой синтетический запрос вернул 40 кандидатов. Поставщик может ограничить частоту и автоматизацию |
| [Google Lens](https://lens.google.com/) | Опциональный Chromium, отдельный SDK. Обратный поиск | Chromium 156 и SDK 0.2.0 в текущей Cloud-среде остановились на TLS. Аудиты №37 и №38 также не получили пригодных результатов |
| [Openverse](https://api.openverse.org/v1/) | Публичный текстовый индекс. Переход к карточке провайдера | Запрос текущего Cloud получил HTTP 403. Публичный API почти без настройки, действуют квоты. Результат из индекса требует сверки |
| [Cleveland Museum of Art](https://www.clevelandart.org/open-access-api) | Без ключа. Текст, ID, автор, привязанное к записи превью, явный CC0 | Живой контроль: Water Lilies (Agapanthus), accession 1960.81, совпадение SHA-256, решение CC0 |
| [The Met](https://metmuseum.github.io/) | Без ключа. Постраничный поиск v1.1, карточка по ID, автор и превью Open Access | Живой контроль Washington Crossing the Delaware №11417 подтвердил SHA-256 и CC0 |
| [Art Institute of Chicago](https://api.artic.edu/docs/) | Без ключа. Текст, открытая запись, изображение IIIF | Контракт реализован. API Cloud ответил HTTP 403 |
| [SearXNG](https://docs.searxng.org/dev/search_api.html) | Необязательный свой экземпляр с включённым JSON. Текст и операторы сайта | Протестирован контракт. Доступ и квоты определяют владелец экземпляра и включённые системы |
| [Pixabay](https://pixabay.com/api/docs/) | Необязательный ключ. Официальное превью, карточка и поиск | Требует суточного кеша запросов. Пропускается при отключении кеша. Проверен на fixtures |
| [Pexels](https://www.pexels.com/api/documentation/) | Необязательный бесплатный ключ. Текст, карточка по ID, превью и автор | Живой тест требует ключа. Условия API требуют ссылки на Pexels. Лимиты опубликованы в документации |
| [Adobe Stock](https://developer.adobe.com/stock/docs/) | Необязательный ключ приложения. Текст, ID, автор, превью, опциональный поиск по изображению | Контракт ID проверен. Живой тест требует ключа. Без OAuth API не сообщает приобретённый статус. Некоторые редакционные и бесплатные материалы скрыты из API |
| Bright Data | Существующая необязательная коммерческая настройка | Не входит в бесплатный маршрут |
| [Bing Visual Search](https://learn.microsoft.com/lifecycle/announcements/bing-search-api-retirement) | Прежний API выведен из эксплуатации | Действующей интеграции нет |
| [SauceNAO](https://saucenao.com/status.html) | Опциональный ключ, обратный поиск, специализированные индексы иллюстраций и аниме | Контракт протестирован. Живой тест требует ключа. Ссылки проверяет обычный верификатор |
| [IQDB](https://iqdb.org/), [Ascii2D](https://ascii2d.net/) | Индексы иллюстраций и аниме | Нет интеграции и измерения добавочной полноты на контрольном наборе |
| [TinEye](https://services.tineye.com/TinEyeAPI), Baidu Images, Copyseeker | Веб-поиск. Программный доступ к TinEye через коммерческий API | Нет интеграции. Для Baidu и Copyseeker условия актуального программного доступа требуют отдельной проверки |

## Проверка опубликованных карточек

| Источник | Поддержка и доказательство |
| --- | --- |
| [РИА Новости Медиабанк](https://riamediabank.ru/docs/about/license.html) | Карточка по ID, превью того же ID, автор из карточки, договорная лицензия. Побайтовый контроль I16 пройден |
| [iStock](https://www.istockphoto.com/legal/license-agreement) | Локализованные карточки дедуплицируются по ID. ID официального CDN привязывает превью к карточке. Официальная карточка просмотрена через веб-поиск, автоматический запрос в Cloud ограничен. API/SQLite/PDF проверены на fixtures |
| [Getty Images](https://www.gettyimages.com/eula) | Карточка и официальный CDN по ID. Отдельный редакционный результат для карточки новостного фото. Проверено на fixtures |
| [Adobe Stock](https://stock.adobe.com/license-terms) | Карточка и официальный CDN по ID. Договорные условия и отдельная явная редакционная отметка |
| [Freepik](https://www.freepik.com/legal/terms-of-use), [Magnific](https://www.magnific.com/ai/docs/licenses-attribution) | Существующая проверка ID карточки и CDN. Отдельные правила для бесплатных материалов и премиум-лицензии |
| [Unsplash](https://unsplash.com/license), [Pexels](https://www.pexels.com/license/), [Pixabay](https://pixabay.com/service/license-summary/) | Правила карточки и связанного изображения, для Unsplash есть разделение free/Plus |
| [Flickr](https://www.flickr.com/services/api/), [Backiee](https://backiee.com/terms-and-conditions) | Flickr: структурированная лицензия основного изображения. Backiee: сверка фото и опубликованных условий личного использования |
| [Лори](https://lori.ru/show/licenses), [ТАСС](https://tassphoto.com/ru/user/faq), [PressFoto](https://www.pressfoto.ru/help/licensing), Photogenica, Россконгресс, Reuters Connect | Универсальная проверка доступных карточек. Явная лицензия и автор извлекаются только при привязке к изображению. Для Лори и ТАСС предоставленная диагностика показывает сброс/403. Специализированные правила и контрольные сверки ещё нужны |

## Очередь исследования и интеграции

| Группа | Проверяемые направления |
| --- | --- |
| Официальные API | [Europeana](https://api.europeana.eu/en), [Smithsonian](https://www.si.edu/openaccess/devtools), [Library of Congress](https://www.loc.gov/apis/), [NASA](https://images.nasa.gov/docs/images.nasa.gov_api_docs.pdf), [Unsplash](https://unsplash.com/documentation), Flickr и [Harvard Art Museums](https://github.com/harvardartmuseums/api-docs). Проверить доступность, ключи и связь прав с конкретным изображением при интеграции |
| Профессиональные фотобанки | Shutterstock, Alamy, Depositphotos, Dreamstime, 123RF, agefotostock, Stocksy, Pond5, Envato Elements, Storyblocks, Bigstock, Can Stock Photo, Westend61, Cavan Images, Image Source, Science Photo Library, Bridgeman Images, Magnum Photos, Robert Harding, EyeEm, Foap, Offset, StockFood, Nature Picture Library, Minden Pictures. Пока только универсальный проверяющий механизм для доступной карточки |
| Агентства и архивы | Агентство Москва, Интерпресс, Коммерсантъ Фото, AP Images, AFP Forum, EPA Images, picture alliance, dpa, Anadolu Agency, Xinhua, Zuma Press, SIPA Press и Newscom. Проверить действующие сервисы, условия API и типы редакционных материалов |
| Бесплатные каталоги | PxHere, StockSnap, Burst, Kaboompics, Picjumbo, Reshot, Gratisography, Life of Pix, ISO Republic, Negative Space, Rawpixel, PublicDomainPictures, FreeImages, Morguefile, Freerange Stock, Foodiesfeed, SplitShire, Skitterphoto, Picography. Карточки можно проверять универсальным механизмом при наличии доказательств |
| Иллюстрации, значки и обои | Vecteezy, Flaticon, SVG Repo, Openclipart, Open Doodles, unDraw, The Noun Project, Icons8, Iconmonstr, Font Awesome, Heroicons, Lucide, Tabler Icons, Material Symbols, GoodFon, Wallhaven, Wallpaper Abyss, WallpapersWide, UHDpaper и PixelStalk. Нужна проверка границ отдельных лицензий и вариантов файла |
| Музейные и публичные коллекции | Rijksmuseum, Getty Open Content, NYPL, DPLA, British Library, Wellcome, Digital Museum of Sweden, Internet Archive, ESA, NOAA, USGS, National Archives, CDC PHIL, World Bank, ООН и UNESCO. Нужна проверка прав на отдельные файлы, в том числе с материалами сторонних авторов |
| Портфолио, анимации и логотипы | 500px, Behance, DeviantArt, ArtStation, Dribbble, GIPHY, Tenor, GIFER, Simple Icons, Worldvectorlogo и Brands of the World. Доступность каталога сама по себе не подтверждает право использовать изображение или товарный знак |

Для источников в очереди нет подтверждённых результатов специализированного поиска. Обнаруженная публичная карточка может пройти общую сверку, когда доступна и содержит привязанные к изображению сведения.
