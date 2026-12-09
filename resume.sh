#!/usr/bin/env bash
cd /data/Projects/CS2Archive || exit 1
for p in $(ps -eo pid=,cmd= | grep -E "cs2archive\.listener\.daemon|cs2archive\.pov\.pipeline|render_pov\.py|csdm video|gamescope -w" | grep -v grep | grep -v resume.sh | awk '{print $1}'); do kill "$p" 2>/dev/null || true; done
sleep 2
.venv/bin/python - <<'PY'
import json, pathlib
p=pathlib.Path('.listener/hltv.json')
d=json.loads(p.read_text())
d['last_error']=None; d['consecutive_poll_failures']=0
p.write_text(json.dumps(d, indent=2))
PY
nohup .venv/bin/python -u -m cs2archive.pov.pipeline --backlog 'backlog/faceit/2026-12-09/high/frozen-inferno-team-slukiix-vs-team-duk-dig-inferno.json' --step 4 --until 6 --no-upload > /tmp/frozen-resume.log 2>&1 &
echo "resume pid $!"
