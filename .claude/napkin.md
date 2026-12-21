# Napkin Runbook

## Curation Rules
- Re-prioritize on every read.
- Keep recurring, high-value notes only.
- Max 10 items per category.
- Each item includes date + "Do instead".

## Execution & Validation (Highest Priority)
1. **[2026-12-21] Tests need the aiohttp plugin**
   Do instead: `pip install -r requirements.txt pytest pytest-aiohttp && python -m pytest -q` before saying done.
2. **[2026-12-21] UI change without screenshots is unfinished**
   Do instead: shoot `/tg?demo` light and dark at 320px into `screenshots/`.

## Domain Behavior Guardrails
1. **[2026-12-21] Queries leaking across couples**
   Do instead: scope every SQL query on tasks, projects, steps and chat by the user's `couple_id` from their DB record, never from the request body.
2. **[2026-12-21] Model output trusted as-is**
   Do instead: YandexGPT only proposes; validate in `parser.py`, and keep the rules-only path working without keys.
3. **[2026-12-21] User text rendered raw**
   Do instead: `esc()` in the mini app, `html.escape` in the bot (`parse_mode=HTML`).

## User Directives
1. **[2026-12-21] No DB schema change, Amvera data, token or store release without asking**
   Do instead: prepare a snapshot + rollback plan and ask the owner first.
2. **[2026-12-21] Texts for people are Russian, lively, with jokes from `jokes.py`**
   Do instead: no bureaucratic tone; reuse `jokes.py`.
