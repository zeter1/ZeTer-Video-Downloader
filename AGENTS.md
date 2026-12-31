# ZeTer Video Downloader — стартовая карта Codex

Цель: менять минимальный owner-scope и не загружать проект целиком.

## Старт
1. `python scripts/codex_scope.py "<задача>"`.
2. Если route не определён — `docs/CODE_MAP.md`.
3. Читать owner + прямой caller + релевантный test; не весь `src/`.
4. Полный список методов нужен редко: `docs/CODE_INDEX.md`.

## Главные инварианты
- Запуск: `ZeTer Video Downloader .py` → `src/bootstrap.py` → `src/application.py`.
- 1080p: максимум и цель задаются в `src/core/constants.py`.
- Порядок загрузок и фоновых MP3 задаёт `src/downloads/pipeline.py`. Контракты докачки и разбивки находятся в `docs/ARCHITECTURE.md`.
- Для диагностики очереди сверяйте `download_batches`, `events.jsonl`, `incidents.jsonl` и записи о готовых файлах. Текст справки генерирует `src/diagnostics/schema_manifest.py`. Итоги расследований находятся в `Логи проблем/Исправления.md`.
- `src/core/runtime.py` — compatibility facade; новый код его не импортирует.
- Wildcard imports запрещены.
- Логи/история/настройки/пользовательские файлы не удалять без явного запроса.

## После правки
1. релевантный test;
2. `python scripts/check_codex_efficiency.py`;
3. `python -m unittest discover -s tests`.

Подробный workflow: `docs/CODEX_WORKFLOW.md`.

## Обязательный CHANGELOG

- Единственный журнал — `CHANGELOG.md`. Перед изменениями прочитайте [правила](docs/CHANGELOG_GUIDE.md) и [шаблон](docs/CHANGELOG_TEMPLATE.md).
- Каждую принятую значимую правку опишите на русском: причина, результат и польза, детали, совместимость, фактические проверки и ограничения. Сохраняйте технические имена на английском и действующие правила версий.
- Обновляйте журнал вместе с правкой, сверяйте с diff, не придумывайте факты. Выполните `python tools/check_changelog_contract.py`. Не меняйте README и версию приложения только ради журнала.
