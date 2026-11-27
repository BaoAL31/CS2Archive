#!/usr/bin/env bash
# Rebuild cs-demo-analyzer with the "fixed8" decoder backport and install it into
# cs-demo-manager. Re-run after ANY csdm update: csdm ships resources/static/csda.exe
# and overwrites it on update, which silently reintroduces the bug.
#
# Why: the CS2 update of 2026-11-11 added uint8 fields with the `fixed8` encoder to
# CCSPlayerController (m_recentKillQueue, m_nFirstKill, m_nKillCount). demoinfocs v4
# read them as varints, so any value >= 128 ate an extra byte and desynced the packet:
#   Error analyzing demo: ...: nextByte: insufficient buffer (697 of 697)
# `csdm analyze` then exits 0 having stored nothing, and `csdm json` says
# "No demos to export" - every BLAST Rivals 2026 demo died at pipeline step 1.
#
# Why not just install cs-demo-analyzer v1.14.1 (which has the upstream fix)? Its
# bulk-import column layout no longer matches csdm 3.20.1's embedded schema:
#   ERROR: invalid input syntax for type integer: "Glock-18"  CONTEXT: COPY shots, line 1, column round_number
# So we keep csda v1.10.5 (the revision csdm 3.20.1 ships) and backport ONLY the
# decoder change from demoinfocs PRs #764/#765.
#
# Requires: Go >= 1.27 (auto-downloaded via GOTOOLCHAIN).
set -euo pipefail

CSDM_STATIC="${CSDM_STATIC:-C:/Users/jembo/AppData/Local/Programs/cs-demo-manager/resources/static}"
WORK="${WORK:-$(cd "$(dirname "$0")/.." && pwd)/.tmp/csda-build}"
CSDA_TAG="${CSDA_TAG:-v1.10.5}"

echo "==> building csda $CSDA_TAG + fixed8 backport in $WORK"
rm -rf "$WORK"
git clone -q --depth 1 --branch "$CSDA_TAG" https://github.com/akiver/cs-demo-analyzer.git "$WORK"
cd "$WORK"
export GOTOOLCHAIN=go1.27.0
go mod vendor

VD="vendor/github.com/markus-wa/demoinfocs-golang/v4/pkg/demoinfocs/sendtables2/field_decoder.go"
python - "$VD" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
if "fixedWidthDecoder" in s:
    print("already patched")
    raise SystemExit(0)

helper = '''
// fixedWidthDecoder handles the fixedN encoders of integers: N raw bits instead of
// a varint. Since the CS2 update of 2026-11-11 most 8-bit fields are sent with
// "fixed8" (CCSPlayerController.m_recentKillQueue, m_nFirstKill, m_nKillCount).
// Read as a varint, any value >= 128 consumed an extra byte and desynced the rest
// of the packet -> "nextByte: insufficient buffer" / ErrDecodeFailed.
//
// Backport of markus-wa/demoinfocs-golang#764 / #765 onto the v4 sendtables2
// decoder, so cs-demo-analyzer keeps the database schema csdm 3.20.1 expects.
func fixedWidthDecoder(f *field, baseType string) (fieldDecoder, bool) {
	var n uint32

	switch f.encoder {
	case "fixed8":
		n = 8
	case "fixed16":
		n = 16
	case "fixed32":
		n = 32
	default:
		return nil, false
	}

	switch baseType {
	case "int8", "int16", "int32", "HSequence":
		shift := 32 - n

		return func(r *reader) interface{} {
			return int32(r.readBits(n)<<shift) >> shift
		}, true
	}

	return func(r *reader) interface{} {
		return uint64(r.readBits(n))
	}, true
}

func findDecoder(f *field) fieldDecoder {
	if d, ok := fixedWidthDecoder(f, f.fieldType.baseType); ok {
		return d
	}

'''
s = s.replace("func findDecoder(f *field) fieldDecoder {\n", helper, 1)
s = s.replace(
    "func findDecoderByBaseType(f *field) fieldDecoder {\n",
    "func findDecoderByBaseType(f *field) fieldDecoder {\n"
    "\tif d, ok := fixedWidthDecoder(f, f.fieldType.genericType.baseType); ok {\n"
    "\t\treturn d\n"
    "\t}\n\n",
    1,
)
p.write_text(s, encoding="utf-8")
print("patched", p)
PY

go build -mod=vendor -o csda_fixed.exe ./cmd/cli
echo "==> built $(stat -c%s csda_fixed.exe) bytes"

STAMP="$(date +%Y%m%d-%H%M%S)"
if [ -f "$CSDM_STATIC/csda.exe" ]; then
    cp "$CSDM_STATIC/csda.exe" "$CSDM_STATIC/csda.exe.bak-$STAMP"
    echo "==> backed up previous csda.exe as csda.exe.bak-$STAMP"
fi
cp csda_fixed.exe "$CSDM_STATIC/csda.exe"
echo "==> installed patched csda.exe into $CSDM_STATIC"
echo "==> verify: csdm analyze <demo recorded after 2026-11-11> must not print 'nextByte: insufficient buffer'"
