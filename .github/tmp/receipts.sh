# Temporary: a second `up`, another directory's `down`, and busy standard ports.
set -euo pipefail
tk() { "$GITHUB_WORKSPACE/.venv/bin/python" -m infra2_sdk.testkit "$@"; }
note() { echo "::notice title=$1::$2"; }
python3 -m http.server 5432 --bind 127.0.0.1 >/dev/null 2>&1 & first=$!
python3 -m http.server 6379 --bind 127.0.0.1 >/dev/null 2>&1 & second=$!
trap 'kill "$first" "$second"' EXIT
received() { curl -fsS http://127.0.0.1:24400/received; }
signals() { curl -fsS http://127.0.0.1:24319/signals; }
mkdir -p "$RUNNER_TEMP/a" "$RUNNER_TEMP/b"
cd "$RUNNER_TEMP/a"
tk up postgres redis openpanel otlp
note "standard ports busy" "postgres and redis started with 5432 and 6379 taken"
curl -fsS -X POST http://127.0.0.1:24400/track -H 'openpanel-client-id: testkit-client' \
  -d '{"type":"track","payload":{"name":"first-run"}}'
curl -fsS -X POST http://127.0.0.1:24318/v1/traces -H 'Content-Type: application/json' \
  -d '{"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"first-run"}}]},"scopeSpans":[{"spans":[{"traceId":"5b8efff798038103d269b633813fc60c","spanId":"eee19b7ec3c1b174","name":"s","kind":1,"startTimeUnixNano":"1","endTimeUnixNano":"2"}]}]}]}'
sleep 3
note "first run" "$(received) $(signals)"
received | grep -q first-run
signals | grep -q first-run
(cd "$RUNNER_TEMP/b" && tk down)
note "after down in another directory" "$(docker ps --format '{{.Names}}' | sort | tr '\n' ' ')"
received | grep -q first-run
tk up postgres redis openpanel otlp
sleep 3
note "second up" "$(received) $(signals)"
test "$(signals)" = "{}"
received | grep -q '"accepted": \[\]'
tk down
note "after down" "containers left: $(docker ps -aq | wc -l)"
