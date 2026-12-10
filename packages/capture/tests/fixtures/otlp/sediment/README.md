# sediment fixtures

This directory keeps the historical `sediment.tool_decision` OTLP shape.
First-party hooks post native JSON to `POST /v1/events`. `POST /v1/logs`
leaves these records untranslated.

- `tool_decision.json` — one batch, three `sediment.tool_decision`
  records: a `write` accept (implicit), an `edit` accept (implicit), and
  an `edit` reject (explicit, `file_path=""`). `user.id` rides the
  resource scope.
