#!/bin/bash
# K6, the last step: a deleted object is gone from the volumes of SeaweedFS too. One plain
# object is written, found in the volume files, deleted, and looked for after the vacuum.
set -euo pipefail
name=${1:-main}
value="zzzz-PLAIN-ERASE-$RANDOM$RANDOM"
here=$(cd "$(dirname "$0")" && pwd)
# grep of the image has no -a, so the volume files are read from outside the container
count() { docker cp "b0-s3-$name:/data" - | { grep -c -a -F "$value" || true; }; }
s3() {
  "${B0_PYTHON:-python}" -c "
import sys; sys.path.insert(0, '$here')
from b0lib import load_stand; from s3raw import call
s = load_stand(); print(call(s, s['s3']['admin_key'], s['s3']['admin_secret'], '$1', 'lake/plain.txt', None, b'$value ' * 2000 if '$1' == 'PUT' else b'')[0])"
}
s3 PUT
sleep 3
before=$(count)
s3 DELETE
sleep 5
deleted=$(count)
docker exec "b0-s3-$name" sh -c "printf 'lock\nvolume.vacuum -garbageThreshold=0.000001\nunlock\n' | weed shell -master=127.0.0.1:9333" | tail -3
sleep 10
after=$(count)
"${B0_PYTHON:-python}" -c "
import sys; sys.path.insert(0, '$here')
from b0lib import result
result('K6 volumes', passed=$before > 0 and $after == 0, matches_before=$before, matches_after_delete=$deleted, matches_after_vacuum=$after)"
[ "$before" -gt 0 ] && [ "$after" -eq 0 ]
