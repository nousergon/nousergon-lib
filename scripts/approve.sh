#!/usr/bin/env bash
# Usage: scripts/approve.sh [--repo OWNER/NAME] [--reviewer LOGIN]
#   [--timeout SECONDS] [--poll SECONDS] PR[,PR...] ...
# A PR is OWNER/NAME#N, a GitHub pull URL, or N when --repo is given. PRs joined
# by a comma form one group: if one stops, those after it in that group are held up.
# Arguments separated by spaces are independent. Needs only gh; never changes a
# branch or decides whether checks are green; asks GitHub to merge the exact commit shown.
set -f
REPO="${APPROVE_REPO:-${REPO:-${GITHUB_REPOSITORY:-}}}"
TIMEOUT="${APPROVE_TIMEOUT_SECONDS:-${APPROVE_TIMEOUT:-${MERGE_TIMEOUT_SECONDS:-1800}}}"
POLL="${APPROVE_POLL_SECONDS:-${APPROVE_POLL:-${MERGE_POLL_SECONDS:-10}}}"
die() { printf 'approve: %s\n' "$1" >&2; exit 1; }
trim() {
  local s=$1
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}
clean() {
  local LC_ALL=C
  local s=$1 out= i=0 n=${#1} c
  while [ "$i" -lt "$n" ]; do
    case "${s:$i:3}" in
      $'\342\200'[$'\213'-$'\217']|$'\342\200'[$'\250'-$'\257']|$'\342\201'[$'\240'-$'\251']|$'\357\273\277')
        out="${out} "; i=$((i+3)); continue ;;
    esac
    case "${s:$i:2}" in
      $'\330\234'|$'\302'[$'\200'-$'\237']|$'\302\255')
        out="${out} "; i=$((i+2)); continue ;;
    esac
    c=${s:$i:1}
    case "$c" in
      [[:cntrl:]]) out="${out} "; i=$((i+1)); continue ;;
    esac
    out="${out}${c}"; i=$((i+1))
  done
  printf '%s' "$out"
}
REVIEWER="${APPROVE_REVIEWER:-${REVIEWER:-}}"
if [ -z "$REVIEWER" ]; then
  d=${0%/*}
  [ "$d" = "$0" ] && c=".github/workflows/principles.yml" || c="$d/../.github/workflows/principles.yml"
  [ -r "$c" ] || c=".github/workflows/principles.yml"
  if [ -r "$c" ]; then
    while IFS= read -r l; do
      case "$l" in
        *reviewer:*) [ -n "$REVIEWER" ] || REVIEWER=$(trim "${l#*reviewer:}") ;;
      esac
    done < "$c"
  fi
fi
print_log() {
  local text=$1 line
  [ -n "$text" ] || return 0
  while IFS= read -r line; do
    printf '%s\n' "$(clean "$line")"
  done <<EOF
$text
EOF
}
filter_output() { # expr, output (fake gh may ignore --jq and return raw JSON)
  local expr=$1 out=$2
  case "$out" in
    @@*) printf '%s' "${out#@@}"; return 0 ;;
  esac
  case "$out" in
    \{*|\[*)
      if command -v jq >/dev/null 2>&1; then
        printf '%s' "$out" | jq -r "$expr" 2>/dev/null
        return $?
      fi ;;
  esac
  printf '%s' "$out"
}
api_jq() { # path, jq expression returning a string
  local path=$1 expr=$2 out
  out=$(gh api "$path" --jq "\"@@\" + (($expr) | tostring)" 2>/dev/null) || return $?
  filter_output "$expr" "$out"
}
api_first() { # expr, path...
  local expr=$1 p out ok=1
  shift
  for p in "$@"; do
    if out=$(api_jq "$p" "$expr"); then
      if [ -n "$out" ]; then printf '%s' "$out"; return 0; fi
      ok=0
    fi
  done
  [ "$ok" -eq 0 ] && return 0
  return 1
}
# The pull fields are: title, head sha, base ref, waiting lines, waiting labels,
# why text, state, merged, draft.
PULL_JQ='(.title // "") as $t |
([.labels[]?.name | select(test("^(gate|ask):"; "i"))] | join(",")) as $l |
(.body // "") as $b |
($b | split("\n") | map(select(
  test("^[ \\t]*Red-line:"; "i")
  or (test("Merge:"; "i") and (test("Merge:[ \\t]*(auto|agent)\\b"; "i") | not))
  or (test("Operator:"; "i") and (test("Operator:[ \\t]*none\\b"; "i") | not))
)) | join("; ")) as $w |
($b | split("\n")) as $lines |
($lines | to_entries | map(select(.value | test("^##[ \\t]+Why[ \\t]*$"; "i"))) | .[0].key) as $wi |
(if $wi != null then ($lines[$wi+1:] | reduce .[] as $ln ({stop: false, out: []};
  if .stop then . elif ($ln | test("^[ \\t]*$")) or ($ln | test("^#{1,6}[ \\t]")) then .stop = true
  else .out += [$ln] end) | .out | join(" ") | .[0:600]) else "" end) as $why |
[($t | gsub("[[:cntrl:]]"; " ")),
 ((.head.sha // "") | gsub("[[:cntrl:]]"; " ")),
 ((.base.ref // "") | gsub("[[:cntrl:]]"; " ")),
 ($w | gsub("[[:cntrl:]]"; " ")),
 ($l | gsub("[[:cntrl:]]"; " ")),
 ($why | gsub("[[:cntrl:]]"; " ")),
 (((.state // "open") | tostring) | ascii_downcase),
 ((.merged // false) | tostring),
 ((.draft // false) | tostring)] | join("\u001f")'
VIEW_JQ='(.title // "") as $t |
([.labels[]?.name | select(test("^(gate|ask):"; "i"))] | join(",")) as $l |
(.body // "") as $b |
($b | split("\n") | map(select(
  test("^[ \\t]*Red-line:"; "i")
  or (test("Merge:"; "i") and (test("Merge:[ \\t]*(auto|agent)\\b"; "i") | not))
  or (test("Operator:"; "i") and (test("Operator:[ \\t]*none\\b"; "i") | not))
)) | join("; ")) as $w |
($b | split("\n")) as $lines |
($lines | to_entries | map(select(.value | test("^##[ \\t]+Why[ \\t]*$"; "i"))) | .[0].key) as $wi |
(if $wi != null then ($lines[$wi+1:] | reduce .[] as $ln ({stop: false, out: []};
  if .stop then . elif ($ln | test("^[ \\t]*$")) or ($ln | test("^#{1,6}[ \\t]")) then .stop = true
  else .out += [$ln] end) | .out | join(" ") | .[0:600]) else "" end) as $why |
(.headRefOid // "") as $sha |
(([.reviews[]? | select((.author.login // .user.login // "") == "'"$REVIEWER"'"
  and ((.commit.oid // .commit_id // "") == $sha)
  and (((.state // "") | ascii_upcase) == "APPROVED"
       or ((.state // "") | ascii_upcase) == "CHANGES_REQUESTED"
       or ((.state // "") | ascii_upcase) == "DISMISSED"))]
 | last | .state // "") | ascii_upcase) as $v |
(if $v == "" then "none" else $v end) as $vote |
[($t | gsub("[[:cntrl:]]"; " ")),
 ($sha | gsub("[[:cntrl:]]"; " ")),
 ((.baseRefName // "") | gsub("[[:cntrl:]]"; " ")),
 ($w | gsub("[[:cntrl:]]"; " ")),
 ($l | gsub("[[:cntrl:]]"; " ")),
 ($why | gsub("[[:cntrl:]]"; " ")),
 (((.state // "open") | tostring) | ascii_downcase),
 (((.mergedAt // null) != null or ((.state // "") == "MERGED")) | tostring),
 ((.isDraft // false) | tostring),
 ($vote | tostring)] | join("\u001f")'
snapshot_api() {
  local repo=$1 num=$2 base pfields vote expr
  local _t sha _b _w _l _why _s _m _d
  base="repos/$repo/pulls/$num"
  pfields=$(api_jq "$base" "$PULL_JQ") || return 1
  IFS=$'\037' read -r _t sha _b _w _l _why _s _m _d <<EOF
$pfields
EOF
  case "$sha" in ''|*[!0-9a-f]*) return 1 ;; esac
  [ "${#sha}" -eq 40 ] || return 1
  expr="([.[]? | select((.user.login // \"\") == \"$REVIEWER\" and (.commit_id // \"\") == \"$sha\") | ((.state // \"\") | ascii_upcase) | select(. == \"APPROVED\" or . == \"CHANGES_REQUESTED\" or . == \"DISMISSED\")] | last) // \"none\""
  vote=$(api_first "$expr" "$base/reviews?per_page=100" "$base/reviews") || return 1
  [ -n "$vote" ] || vote=none
  printf '%s\037%s' "$pfields" "$vote"
}
snapshot_view() {
  local repo=$1 num=$2 out
  out=$(gh pr view "$num" --repo "$repo" --json title,headRefOid,baseRefName,body,labels,reviews,state,isDraft --jq "\"@@\" + (($VIEW_JQ) | tostring)" 2>/dev/null) || return 1
  out=$(filter_output "$VIEW_JQ" "$out") || return 1
  printf '%s' "$out"
}
read_snapshot() {
  local repo=$1 num=$2 snap
  if snap=$(snapshot_api "$repo" "$num"); then printf '%s' "$snap"; return 0; fi
  snapshot_view "$repo" "$num"
}
CHECK_JQ='([.check_runs[]? | select((.name // "") == "principles" and (.conclusion // "") != "skipped")] | max_by(.id // 0) // null) as $r |
if $r != null and (($r.conclusion // "") == "failure") then
  ((($r.details_url // $r.html_url // "") | split("/actions/runs/")) as $p |
   if ($p | length) > 1 then (($p[1] | split("/")[0]) // "") else "" end)
else "" end'
failed_principles() {
  local repo=$1 sha=$2 path out expr
  path="repos/$repo/commits/$sha/check-runs"
  out=''
  if out=$(api_first "$CHECK_JQ" "$path?filter=all&per_page=100" "$path?per_page=100" "$path"); then
    case "$out" in ''|*[!0-9]*) out='' ;; *) printf '%s' "$out"; return 0 ;; esac
  fi
  expr='(.[0].databaseId // "") | tostring'
  if out=$(gh run list --repo "$repo" --commit "$sha" --workflow principles.yml --status failure --limit 1 --json databaseId --jq "\"@@\" + ($expr)" 2>/dev/null); then
    out=$(filter_output "$expr" "$out") || return 0
    case "$out" in ''|*[!0-9]*) printf '' ;; *) printf '%s' "$out" ;; esac
  fi
  return 0
}
stop_pr() { # index, reason
  local idx=$1 reason=$2 g=${PR_GROUP[$1]}
  GROUP_STOP[$g]=1
  FAILED=1
  printf 'stopped %s#%s: %s\n' "$(clean "${PR_REPO[$idx]}")" "${PR_NUM[$idx]}" "$reason"
}
parse_ref() { # ref -> P_REPO, P_NUM
  local ref=$1 repo= num=
  case "$ref" in
    http://github.com/*/pull/*|https://github.com/*/pull/*|github.com/*/pull/*)
      ref=${ref#http://}; ref=${ref#https://}; ref=${ref#github.com/}
      repo=${ref%%/pull/*}
      num=${ref#*/pull/}; num=${num%%[/?#]*} ;;
    *'#'*)
      repo=${ref%%#*}; num=${ref#*#} ;;
    *)
      if [[ "$ref" =~ ^[0-9]+$ ]] && [ -n "$REPO" ]; then
        repo=$REPO; num=$ref
      elif [[ "$ref" =~ ^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/([0-9]+)$ ]]; then
        repo=${BASH_REMATCH[1]}; num=${BASH_REMATCH[2]}
      else
        return 1
      fi ;;
  esac
  [[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || return 1
  [[ "$num" =~ ^[1-9][0-9]*$ ]] || return 1
  P_REPO=$repo; P_NUM=$num
}
PR_REPO=(); PR_NUM=(); PR_GROUP=(); PR_SHA=(); PR_BASE=(); PR_VOTE=()
PR_DRAFT=()
COUNT=0; GROUP_COUNT=0; SEEN=' '
add_ref() { # ref, group
  local ref=$1 g=$2 key
  ref=$(trim "$ref")
  [ -n "$ref" ] || die "empty pull request name"
  parse_ref "$ref" || die "not a pull request"
  key=$(printf '%s#%s' "$P_REPO" "$P_NUM" | tr '[:upper:]' '[:lower:]')
  case "$SEEN" in *" $key "*) die "a pull request was named twice; nothing approved" ;; esac
  SEEN="${SEEN}${key} "
  PR_REPO[$COUNT]=$P_REPO
  PR_NUM[$COUNT]=$P_NUM
  PR_GROUP[$COUNT]=$g
  COUNT=$((COUNT+1))
}
add_arg() { # one argument, one comma group
  local arg=$1 rest item
  local g=$GROUP_COUNT
  GROUP_COUNT=$((GROUP_COUNT+1))
  rest=$arg
  while :; do
    case "$rest" in
      *,*) item=${rest%%,*}; rest=${rest#*,}; add_ref "$item" "$g" ;;
      *) add_ref "$rest" "$g"; break ;;
    esac
  done
}
add_file() { # lines from file, each line one comma group
  local file=$1 line
  [ -r "$file" ] || die "cannot read list"
  while IFS= read -r line || [ -n "$line" ]; do
    line=$(trim "$line")
    case "$line" in ''|'#'*) continue ;; esac
    add_arg "$line"
  done < "$file"
}
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) [ $# -ge 2 ] || die "--repo needs a value"; REPO=$2; shift 2 ;;
    --repo=*) REPO=${1#--repo=}; shift ;;
    --reviewer) [ $# -ge 2 ] || die "--reviewer needs a value"; REVIEWER=$2; shift 2 ;;
    --reviewer=*) REVIEWER=${1#--reviewer=}; shift ;;
    --timeout) [ $# -ge 2 ] || die "--timeout needs a value"; TIMEOUT=$2; shift 2 ;;
    --timeout=*) TIMEOUT=${1#--timeout=}; shift ;;
    --poll) [ $# -ge 2 ] || die "--poll needs a value"; POLL=$2; shift 2 ;;
    --poll=*) POLL=${1#--poll=}; shift ;;
    --file) [ $# -ge 2 ] || die "--file needs a value"; add_file "$2"; shift 2 ;;
    --file=*) add_file "${1#--file=}"; shift ;;
    --) shift; while [ $# -gt 0 ]; do add_arg "$1"; shift; done ;;
    -*) die "unknown option" ;;
    *) if [ -f "$1" ] && [ "$COUNT" -eq 0 ]; then add_file "$1"; else add_arg "$1"; fi; shift ;;
  esac
done
[ "$COUNT" -gt 0 ] || die "no pull requests named"
[ -n "$REPO" ] || REPO=""
case "$TIMEOUT" in ''|*[!0-9]*) die "timeout must be a whole number of seconds" ;; esac
case "$POLL" in ''|*[!0-9]*) die "poll must be a whole number of seconds" ;; esac
[[ "$REVIEWER" =~ ^[A-Za-z0-9_.-]+(\[bot\])?$ ]] || die "reviewer login is not valid"
# List once, with the snapshot we will compare against after the answer.
i=0
while [ "$i" -lt "$COUNT" ]; do
  repo=${PR_REPO[$i]}; num=${PR_NUM[$i]}
  snap=$(read_snapshot "$repo" "$num") || die "could not read $(clean "$repo")#$num; nothing approved"
  local_t=''; local_b=''; local_w=''; local_l=''; local_why=''; local_s=''; local_m=''; local_d=''; local_v=''
  IFS=$'\037' read -r local_t sha local_b local_w local_l local_why local_s local_m local_d local_v <<EOF
$snap
EOF
  case "$sha" in ''|*[!0-9a-f]*) die "could not read the commit for $(clean "$repo")#$num; nothing approved" ;; esac
  [ "${#sha}" -eq 40 ] || die "could not read the commit for $(clean "$repo")#$num; nothing approved"
  reason=$local_w
  if [ -n "$local_l" ]; then if [ -n "$reason" ]; then reason="$reason; $local_l"; else reason=$local_l; fi; fi
  if [ -n "$local_why" ]; then if [ -n "$reason" ]; then reason="$reason; $local_why"; else reason=$local_why; fi; fi
  [ -n "$reason" ] || reason="waiting for a person"
  PR_SHA[$i]=$sha
  PR_BASE[$i]=$local_b
  PR_VOTE[$i]=$local_v
  PR_DRAFT[$i]=$local_d
  printf '%s. %s#%s %s [%s] %s | reviewer: %s\n' \
    "$((i+1))" "$(clean "$repo")" "$num" "$(clean "$local_t")" "${sha:0:10}" \
    "$(clean "$reason")" "$(clean "$local_v")"
  i=$((i+1))
done
printf 'Approve all, numbers to leave out, or none: '
IFS= read -r answer || answer=""
answer=$(printf '%s' "$(trim "$answer")" | tr '[:upper:]' '[:lower:]')
OMIT=' '
case "$answer" in
  all) ;;
  none) printf 'nothing approved\n'; exit 0 ;;
  '') die "answer not understood; nothing approved" ;;
  *)
    norm=$(printf '%s' "$answer" | tr ',' ' ')
    for tok in $norm; do
      [[ "$tok" =~ ^[0-9]+$ ]] || die "answer not understood; nothing approved"
      n=$((10#$tok))
      if [ "$n" -lt 1 ] || [ "$n" -gt "$COUNT" ]; then
        die "answer not understood; nothing approved"
      fi
      case "$OMIT" in *" $n "*) die "answer named $n twice; nothing approved" ;; esac
      OMIT="${OMIT}${n} "
    done
    [ "$OMIT" != ' ' ] || die "answer not understood; nothing approved"
    ;;
esac
GROUP_STOP=()
g=0; while [ "$g" -lt "$GROUP_COUNT" ]; do GROUP_STOP[$g]=0; g=$((g+1)); done
FAILED=0
i=0
while [ "$i" -lt "$COUNT" ]; do
  g=${PR_GROUP[$i]}; repo=${PR_REPO[$i]}; num=${PR_NUM[$i]}
  if [ "${GROUP_STOP[$g]}" -eq 1 ]; then
    printf 'held up by an earlier pull request in its comma group: %s#%s\n' "$(clean "$repo")" "$num"
    FAILED=1
    i=$((i+1)); continue
  fi
  if case "$OMIT" in *" $((i+1)) "*) true ;; *) false ;; esac; then
    printf 'left out: %s#%s\n' "$(clean "$repo")" "$num"
    GROUP_STOP[$g]=1
    i=$((i+1)); continue
  fi
  snap=$(read_snapshot "$repo" "$num") || { stop_pr "$i" "could not read it again"; i=$((i+1)); continue; }
  local_t=''; local_b=''; local_w=''; local_l=''; local_why=''; local_s=''; local_m=''; local_d=''; local_v=''
  IFS=$'\037' read -r local_t sha local_b local_w local_l local_why local_s local_m local_d local_v <<EOF
$snap
EOF
  case "$sha" in ''|*[!0-9a-f]*) stop_pr "$i" "could not read the commit again"; i=$((i+1)); continue ;; esac
  if [ "$sha" != "${PR_SHA[$i]}" ]; then
    stop_pr "$i" "a new commit appeared since the list was shown"
  elif [ "$local_b" != "${PR_BASE[$i]}" ]; then
    stop_pr "$i" "a new base branch appeared since the list was shown"
  elif [ "$local_v" = "CHANGES_REQUESTED" ] && [ "${PR_VOTE[$i]}" != "CHANGES_REQUESTED" ]; then
    stop_pr "$i" "a new refusal appeared since the list was shown"
  elif [ "$local_s" != "open" ] || [ "$local_m" = "true" ]; then
    stop_pr "$i" "it is no longer open"
  elif [ "${PR_DRAFT[$i]}" = "false" ] && [ "$local_d" = "true" ]; then
    stop_pr "$i" "it became a draft"
  fi
  if [ "${GROUP_STOP[$g]}" -eq 1 ]; then i=$((i+1)); continue; fi
  if ! out=$(gh pr comment "$num" --repo "$repo" --body "approve $sha" 2>&1); then
    stop_pr "$i" "the approval comment failed"
    print_log "$out"
    i=$((i+1)); continue
  fi
  printf 'approved %s#%s at %s\n' "$(clean "$repo")" "$num" "${sha:0:10}"
  run_id=$(failed_principles "$repo" "$sha")
  if [ -n "$run_id" ]; then
    if ! out=$(gh run rerun "$run_id" --repo "$repo" --failed 2>&1); then
      stop_pr "$i" "rerunning the failed principles job failed"
      print_log "$out"
      i=$((i+1)); continue
    fi
    printf 'rerunning principles run %s for %s#%s\n' "$run_id" "$(clean "$repo")" "$num"
  fi
  deadline=$((SECONDS + TIMEOUT))
  if [ "$POLL" -gt 0 ]; then MAX_ATTEMPTS=$((TIMEOUT / POLL + 1)); else MAX_ATTEMPTS=1000; fi
  attempt=0
  while :; do
    attempt=$((attempt+1))
    if out=$(gh pr merge "$num" --repo "$repo" --match-head-commit "$sha" 2>&1); then
      printf 'merged %s#%s at %s\n' "$(clean "$repo")" "$num" "${sha:0:10}"
      break
    fi
    print_log "$out"
    snap=$(read_snapshot "$repo" "$num") || { stop_pr "$i" "could not read it while waiting to merge"; break; }
    local_t=''; local_b=''; local_w=''; local_l=''; local_why=''; local_s=''; local_m=''; local_d=''; local_v=''
    IFS=$'\037' read -r local_t sha local_b local_w local_l local_why local_s local_m local_d local_v <<EOF
$snap
EOF
    if [ "$sha" != "${PR_SHA[$i]}" ]; then
      stop_pr "$i" "a new commit appeared while waiting to merge"; break
    elif [ "$local_b" != "${PR_BASE[$i]}" ]; then
      stop_pr "$i" "a new base branch appeared while waiting to merge"; break
    elif [ "$local_v" = "CHANGES_REQUESTED" ] && [ "${PR_VOTE[$i]}" != "CHANGES_REQUESTED" ]; then
      stop_pr "$i" "a new refusal appeared while waiting to merge"; break
    elif [ "$local_s" != "open" ] || [ "$local_m" = "true" ]; then
      stop_pr "$i" "it is no longer open"; break
    fi
    if [ "$SECONDS" -ge "$deadline" ] || [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
      stop_pr "$i" "GitHub did not accept the merge within $TIMEOUT seconds"
      break
    fi
    printf 'waiting for GitHub to accept the merge of %s#%s at %s\n' "$(clean "$repo")" "$num" "${PR_SHA[$i]:0:10}"
    sleep "$POLL" || true
  done
  i=$((i+1))
done
exit "$FAILED"
