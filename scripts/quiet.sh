# For the jobs here that run the site's code. Their logs are public and that
# code is not: quiet runs a command and keeps of its error output only file
# names, line numbers, kinds of error (with a code such as LEASE_BUSY) and plain
# sentences: no line of code and no message that may quote one.
#   source ../scripts/quiet.sh
#   quiet python scripts/site_data.py ...
quiet() {
  local log code=0
  log=$(mktemp)
  "$@" 2> "$log" || code=$?
  grep -aE '^ +File "[^"]+", line [0-9]+|^ +at .*:[0-9]+:[0-9]+\)?$|^([A-Za-z_][A-Za-z0-9_.]*)?(Error|Exception)( \[[A-Z_]+\])?(:|$)|^::(warning|error|notice)|^[A-Z][^{}()=;]*\.$' "$log" \
    | sed -E 's/^([A-Za-z0-9_.]*(Error|Exception)( \[[A-Z_]+\])?):( [A-Z0-9_]+$)?.*$/\1\4/' >&2 || true
  rm -f "$log"
  return "$code"
}
