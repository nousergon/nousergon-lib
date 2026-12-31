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
WORKFLOW=".github/workflows/principles.yml"
die() { printf 'approve: %s\n' "$1" >&2; exit 1; }
trim() {
  local s=$1; s="${s#"${s%%[![:space:]]*}"}"; s="${s%"${s##*[![:space:]]}"}"; printf '%s' "$s"
}
clean() {
  local LC_ALL=C
  local s=$1 out= i=0 n=${#1} c
  while [ "$i" -lt "$n" ]; do
    case "${s:$i:3}" in $'\342\200'[$'\213'-$'\217']|$'\342\200'[$'\250'-$'\257']|$'\342\201'[$'\240'-$'\251']|$'\357\273\277') out="${out} "; i=$((i+3)); continue ;; esac
    case "${s:$i:2}" in $'\330\234'|$'\302'[$'\200'-$'\237']|$'\302\255') out="${out} "; i=$((i+2)); continue ;; esac
    c=${s:$i:1}; case "$c" in [[:cntrl:]]) out="${out} "; i=$((i+1)); continue ;; esac
    out="${out}${c}"; i=$((i+1))
  done
  printf '%s' "$out"
}
REVIEWER="${APPROVE_REVIEWER:-${REVIEWER:-}}"
if [ -z "$REVIEWER" ]; then
  d=${0%/*}; [ "$d" = "$0" ] && c="$WORKFLOW" || c="$d/../$WORKFLOW"
  [ -r "$c" ] || c="$WORKFLOW"
  if [ -r "$c" ]; then
    while IFS= read -r l; do case "$l" in *reviewer:*) [ -n "$REVIEWER" ] || REVIEWER=$(trim "${l#*reviewer:}") ;; esac; done < "$c"
  fi
fi
print_log() {
  local text=$1 line; [ -n "$text" ] || return 0
  while IFS= read -r line; do printf '%s\n' "$(clean "$line")"; done <<EOF
$text
EOF
}
filter_output() { # expr, output (fake gh may ignore --jq and return raw JSON)
  local expr=$1 out=$2
  case "$out" in @@*) printf '%s' "${out#@@}"; return 0 ;; esac
  case "$out" in \{*|\[*) if command -v jq >/dev/null 2>&1; then printf '%s' "$out" | jq -r "$expr" 2>/dev/null; return $?; fi ;; esac
  printf '%s' "$out"
}
api_jq() { # path, jq expression returning a string
  local path=$1 expr=$2 out
  out=$(gh api "$path" --jq "\"@@\" + (($expr) | tostring)" 2>/dev/null) || return $?
  filter_output "$expr" "$out"
}
api_pages() { # expr, path templates with %s for page
  local expr=$1 tmpl chosen='' out rawc page=1; shift
  for tmpl in "$@"; do if out=$(api_jq "$(printf "$tmpl" 1)" "$expr"); then chosen=$tmpl; break; fi; done
  [ -n "$chosen" ] || return 1
  while [ "$page" -le 10000 ]; do
    if [ "$page" -gt 1 ]; then out=$(api_jq "$(printf "$chosen" "$page")" "$expr") || return 1; fi
    rawc=${out%%$'\037'*}
    case "$rawc" in ''|*[!0-9]*) return 1 ;; esac
    if [ "$rawc" -eq 0 ]; then return 0; fi
    printf '%s\n' "$out"
    case "$chosen" in *%s*) ;; *) return 0 ;; esac
    page=$((page+1))
  done
  return 1
}
# Shared reason parser. Snapshot fields: title, head sha, base ref, waiting lines,
# waiting labels, why text, state, merged, draft, vote state, vote key, refusal key.
REASON_JQ='
((.body // "") | gsub("\r\n"; "\n") | gsub("<!--.*?(-->|$)"; ""; "m")) as $b |
($b | split("\n") | map(select(test("^[ \\t]*Red-line:"; "i") or (test("Merge:"; "i") and (test("Merge:[ \\t]*(auto|agent)\\b"; "i") | not)) or (test("Operator:"; "i") and (test("Operator:[ \\t]*none\\b"; "i") | not)))) | join("; ") | gsub("[[:cntrl:]]"; " ")) as $w |
($b | split("\n")) as $ls |
($ls | to_entries | map(select(.value | test("^##[ \\t]+Why[ \\t]*$"; "i"))) | .[0].key) as $wi |
(if $wi != null then ($ls[$wi+1:] | reduce .[] as $ln ({stop:false,out:[]}; if .stop then . elif ($ln | test("^#{1,2}[ \\t]")) then .stop=true else .out += [$ln] end) | .out | join("\n") | sub("^[ \\t\\r\\n]+"; "") | sub("[ \\t\\r\\n]+$"; "")) else "" end) as $sec |
($ls | map(select(test("^[ \\t]*_Requested by.*$") | not)) | reduce .[] as $ln ({started:false,stop:false,out:[]}; if .stop then . elif ($ln | test("^[ \\t]*$")) then (if .started then .stop=true else . end) else .started=true | .out += [$ln] end) | .out | join("\n")) as $fb |
(($sec | if length == 0 then $fb else . end) | gsub("[[:cntrl:]]"; " ") | .[0:600]) as $why |'
PULL_JQ="${REASON_JQ}"'
(.title // "") as $t | ([(.labels // [])[]? | .name // "" | select(test("^(gate|ask):"; "i"))] | join(",") | gsub("[[:cntrl:]]"; " ")) as $l |
[($t | gsub("[[:cntrl:]]"; " ")), (.head.sha | if type == "string" then gsub("[[:cntrl:]]"; " ") else "" end),
 (.base | if type == "object" and (.ref | type) == "string" then (.ref | gsub("[[:cntrl:]]"; " ")) else "" end),
 $w, $l, $why, (if (.state | type) == "string" then (.state | ascii_downcase) else "" end),
 (if (.merged | type) == "boolean" then (.merged | tostring) else "" end),
 (if (.draft | type) == "boolean" then (.draft | tostring) else "" end)] | join("\u001f")'
parse_snapshot() {
  S_TITLE=''; S_SHA=''; S_BASE=''; S_WAIT=''; S_LABELS=''; S_WHY=''; S_STATE=''; S_MERGED=''; S_DRAFT=''; S_VOTE=''; S_VKEY=''; S_RKEY=''
  IFS=$'\037' read -r S_TITLE S_SHA S_BASE S_WAIT S_LABELS S_WHY S_STATE S_MERGED S_DRAFT S_VOTE S_VKEY S_RKEY <<EOF
$1
EOF
  case "$S_SHA" in ''|*[!0-9a-f]*) return 1 ;; esac; [ "${#S_SHA}" -eq 40 ] || return 1; [ -n "$S_BASE" ] || return 1
  case "$S_STATE" in open|closed|merged) ;; *) return 1 ;; esac; case "$S_MERGED" in true|false) ;; *) return 1 ;; esac
  case "$S_DRAFT" in true|false) ;; *) return 1 ;; esac; case "$S_VOTE" in none|APPROVED|CHANGES_REQUESTED|DISMISSED) ;; *) return 1 ;; esac
  case "$S_VKEY" in *:*) ;; *) return 1 ;; esac; case "${S_VKEY%%:*}" in ''|*[!0-9]*) return 1 ;; esac
  case "$S_RKEY" in *:*) ;; *) return 1 ;; esac; case "${S_RKEY%%:*}" in ''|*[!0-9]*) return 1 ;; esac
  return 0
}
is_new_refusal() { # current refusal key, previous refusal key
  local cur=$1 prev=$2 cc pc
  cc=${cur%%:*}; pc=${prev%%:*}
  case "$cc" in ''|*[!0-9]*) return 0 ;; esac
  case "$pc" in ''|*[!0-9]*) return 0 ;; esac
  if [ "$cc" -gt "$pc" ]; then return 0; fi
  if [ "$cc" -eq "$pc" ] && [ "$cc" -gt 0 ] && [ "$cur" != "$prev" ]; then return 0; fi
  return 1
}
refusal_changed() { # index
  local i=$1
  is_new_refusal "$S_RKEY" "${PR_RKEY[$i]}" || { [ "$S_VOTE" = "CHANGES_REQUESTED" ] && { [ "$S_VOTE" != "${PR_VOTE[$i]}" ] || [ "$S_VKEY" != "${PR_VKEY[$i]}" ]; }; }
}
snapshot_api() { # repo num
  local repo=$1 num=$2 base="repos/$1/pulls/$2" fields sha expr all rawc mc st rid rc rrid sig total=0 state=none key='' ref_total=0 ref_key='' refkey
  fields=$(api_jq "$base" "$PULL_JQ") || return 1
  sha=${fields#*$'\037'}; sha=${sha%%$'\037'*}
  case "$sha" in ''|*[!0-9a-f]*) return 1 ;; esac
  [ "${#sha}" -eq 40 ] || return 1
  expr='(if type == "array" then . else error end) as $p | ([$p[]? | select((.user.login // "") == "'"$REVIEWER"'" and (((.state // "") | ascii_upcase) == "APPROVED" or ((.state // "") | ascii_upcase) == "CHANGES_REQUESTED" or ((.state // "") | ascii_upcase) == "DISMISSED"))]) as $m | ([$m[] | select(((.state // "") | ascii_upcase) == "CHANGES_REQUESTED")]) as $r | ($m | last) as $l | ($r | last) as $lr | [($p | length), ($m | length), (if $l == null then "none" elif (($l.state // "") | ascii_upcase) == "CHANGES_REQUESTED" then "CHANGES_REQUESTED" elif (($l.commit_id // "") == "'"$sha"'") then (($l.state // "") | ascii_upcase) else "none" end), (if $l == null then "" else (($l) | ((.id // "") | tostring) + "|" + ((.submitted_at // .submittedAt // "") | tostring)) end), ($r | length), (if $lr == null then "" else (($lr) | ((.id // "") | tostring) + "|" + ((.submitted_at // .submittedAt // "") | tostring)) end), ($p | tojson)] | join("\u001f")'
  all=$(api_pages "$expr" "$base/reviews?per_page=100&page=%s" "$base/reviews?page=%s" "$base/reviews") || return 1
  while IFS=$'\037' read -r rawc mc st rid rc rrid sig; do
    [ -n "$rawc" ] || continue
    case "$mc" in ''|*[!0-9]*) return 1 ;; esac
    case "$rc" in ''|*[!0-9]*) return 1 ;; esac
    total=$((total + mc)); ref_total=$((ref_total + rc))
    if [ "$mc" -gt 0 ]; then state=$st; key=$rid; fi
    if [ "$rc" -gt 0 ]; then ref_key=$rrid; fi
  done <<EOF
$all
EOF
  [ "$total" -eq 0 ] && state=none
  refkey="${ref_total}:${ref_key}"
  printf '%s\037%s\037%s:%s\037%s' "$fields" "$state" "$total" "$key" "$refkey"
}
snapshot_view() { # repo num
  local out
  out=$(gh pr view "$2" --repo "$1" --json title,headRefOid,baseRefName,body,labels,reviews,state,mergedAt,isDraft --jq "\"@@\" + (($VIEW_JQ) | tostring)" 2>/dev/null) || return 1
  filter_output "$VIEW_JQ" "$out"
}
read_snapshot() { snapshot_api "$1" "$2" || snapshot_view "$1" "$2"; }
owner_login() {
  if [ -z "$OWNER" ]; then
    OWNER=$(api_jq "user" '(if type == "object" then (.login // "") else "" end) | tostring') || return 1
    [ -n "$OWNER" ] || return 1
    case "$OWNER" in *[!A-Za-z0-9_.-]*) return 1 ;; esac
  fi
  printf '%s' "$OWNER"
}
has_owner_approval() { # repo num sha owner
  local repo=$1 num=$2 sha=$3 owner=$4 base="repos/$1/issues/$2/comments" all rawc mc sig expr
  expr='(if type == "array" then . else error end) as $p | ([$p[]? | select((.user.login // "") == "'"$owner"'" and (.performed_via_github_app == null) and ((.created_at // "") != "" and (.created_at // "") == (.updated_at // "")) and (((.body // "") | gsub("^[ \\t\\r\\n]+"; "") | gsub("[ \\t\\r\\n]+$"; "") | ascii_downcase) == "approve '"$sha"'"))]) as $m | [($p | length), ($m | length), ($p | tojson)] | join("\u001f")'
  all=$(api_pages "$expr" "$base?per_page=100&page=%s" "$base?page=%s" "$base") || return 2
  while IFS=$'\037' read -r rawc mc sig; do
    [ -n "$rawc" ] || continue
    case "$mc" in ''|*[!0-9]*) return 2 ;; esac
    [ "$mc" -gt 0 ] && return 0
  done <<EOF
$all
EOF
  return 1
}
failed_principles() { # repo sha -> run id, empty when none/latest not failed; 1 on read error
  local repo=$1 sha=$2 base="repos/$1/commits/$2/check-runs" all rawc cid conc url sig best_id=0 best_conc='' best_url='' rid rest prefix url_lc repo_lc meta path name expr
  expr='(if type == "array" then . elif type == "object" and (.check_runs | type) == "array" then .check_runs else error end) as $p | ([$p[]? | select((.name // "") == "principles" and (.conclusion // "") != "skipped")] | max_by(.id // 0)) as $r | [($p | length), (if $r == null then "" else (($r.id // 0) | tostring) end), (if $r == null then "" else (($r.conclusion // "") | tostring) end), (if $r == null then "" else (($r.details_url // $r.html_url // "") | tostring | gsub("[[:cntrl:]]"; "")) end), ($p | tojson)] | join("\u001f")'
  all=$(api_pages "$expr" "$base?filter=all&per_page=100&page=%s" "$base?per_page=100&page=%s" "$base?filter=all&page=%s" "$base?page=%s" "$base") || return 1
  while IFS=$'\037' read -r rawc cid conc url sig; do
    case "$cid" in ''|*[!0-9]*) continue ;; esac
    if [ "$cid" -gt "$best_id" ]; then best_id=$cid; best_conc=$conc; best_url=$url; fi
  done <<EOF
$all
EOF
  [ "$best_id" -gt 0 ] && [ "$best_conc" = "failure" ] || return 0
  repo_lc=$(printf '%s' "$repo" | tr '[:upper:]' '[:lower:]')
  url_lc=$(printf '%s' "$best_url" | tr '[:upper:]' '[:lower:]')
  prefix="https://github.com/${repo_lc}/actions/runs/"
  case "$url_lc" in "$prefix"*) rest=${url_lc#"$prefix"}; rid=${rest%%[/?#]*} ;; *) return 0 ;; esac
  case "$rid" in ''|*[!0-9]*|0*) return 0 ;; esac
  expr='(if type != "object" then error else . end) | (if ((.path // "") | type) != "string" then error else (.path // "") end) as $p | (if ((.name // .workflowName // .workflow_name // "") | type) != "string" then error else (.name // .workflowName // .workflow_name // "") end) as $n | [$p, $n] | join("\u001f")'
  if ! meta=$(api_jq "repos/$repo/actions/runs/$rid" "$expr"); then
    meta=$(gh run view "$rid" --repo "$repo" --json workflowName,path --jq "\"@@\" + ($expr)" 2>/dev/null) || return 1
    meta=$(filter_output "$expr" "$meta") || return 1
  fi
  IFS=$'\037' read -r path name <<EOF
$meta
EOF
  case "$path" in
    "$WORKFLOW") ;;
    '') case "$name" in principles|Principles) ;; '') return 1 ;; *) return 0 ;; esac ;;
    *) return 0 ;;
  esac
  printf '%s' "$rid"
}
has_merge_queue() { # repo -> 0 queued, 1 not queued, 2 unknown
  local repo=$1 ids id out
  ids=$(api_jq "repos/$repo/rulesets" '(if type == "array" then . else error end) | [.[] | (if type == "object" and (.enforcement | type) == "string" and ((.id | type) == "number" or (.id | type) == "string") then . else error end) | select(.enforcement == "active") | (.id | tostring)] | join(",")') || return 2
  case "$ids" in '') return 1 ;; esac
  for id in $(printf '%s' "$ids" | tr ',' ' '); do
    case "$id" in ''|*[!0-9]*) return 2 ;; esac
    out=$(api_jq "repos/$repo/rulesets/$id" '(if type == "object" and (.rules | type) == "array" then ([.rules[] | select(.type == "merge_queue")] | length) else error end)') || return 2
    case "$out" in ''|*[!0-9]*) return 2 ;; esac
    [ "$out" -gt 0 ] && return 0
  done
  return 1
}
stop_pr() { # index, reason
  local idx=$1 reason=$2 g=${PR_GROUP[$1]}
  GROUP_STOP[$g]=1; FAILED=1
  printf 'stopped %s#%s: %s\n' "$(clean "${PR_REPO[$idx]}")" "${PR_NUM[$idx]}" "$reason"
}
LOCK=''
unlock_comment() { [ -z "$LOCK" ] || { rmdir "$LOCK" 2>/dev/null || true; LOCK=''; }; }
trap unlock_comment 0
lock_comment() {
  local base=${TMPDIR:-/tmp} n=0
  [ -w "$base" ] || return 0
  LOCK="$base/approve-lock-$(printf '%s_%s_%s' "$1" "$2" "$3" | tr '/#' '__' | tr '[:upper:]' '[:lower:]')"
  mkdir "$LOCK" 2>/dev/null && return 0
  [ -d "$LOCK" ] || { LOCK=''; return 0; }
  while ! mkdir "$LOCK" 2>/dev/null; do n=$((n+1)); [ "$n" -lt 300 ] || { LOCK=''; return 0; }; sleep 0.1 2>/dev/null || sleep 1; done
}
parse_ref() { # ref -> P_REPO, P_NUM
  local ref=$1 repo= num=
  case "$ref" in
    http://github.com/*/pull/*|https://github.com/*/pull/*|github.com/*/pull/*)
      ref=${ref#http://}; ref=${ref#https://}; ref=${ref#github.com/}; repo=${ref%%/pull/*}; num=${ref#*/pull/}; num=${num%%[/?#]*} ;;
    *'#'*) repo=${ref%%#*}; num=${ref#*#} ;;
    *) if [[ "$ref" =~ ^[0-9]+$ ]] && [ -n "$REPO" ]; then repo=$REPO; num=$ref
       elif [[ "$ref" =~ ^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/([0-9]+)$ ]]; then repo=${BASH_REMATCH[1]}; num=${BASH_REMATCH[2]}
       else return 1; fi ;;
  esac
  [[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || return 1; [[ "$num" =~ ^[1-9][0-9]*$ ]] || return 1
  P_REPO=$repo; P_NUM=$num
}
PR_REPO=(); PR_NUM=(); PR_GROUP=(); PR_SHA=(); PR_BASE=(); PR_VOTE=(); PR_VKEY=(); PR_RKEY=(); PR_DRAFT=(); PR_BAD=()
COUNT=0; GROUP_COUNT=0; SEEN=' '
add_ref() { # ref, group
  local ref=$1 g=$2 key
  ref=$(trim "$ref"); [ -n "$ref" ] || die "empty pull request name"; parse_ref "$ref" || die "not a pull request"
  key=$(printf '%s#%s' "$P_REPO" "$P_NUM" | tr '[:upper:]' '[:lower:]')
  case "$SEEN" in *" $key "*) die "a pull request was named twice; nothing approved" ;; esac
  SEEN="${SEEN}${key} "; PR_REPO[$COUNT]=$P_REPO; PR_NUM[$COUNT]=$P_NUM; PR_GROUP[$COUNT]=$g; COUNT=$((COUNT+1))
}
add_arg() { # one argument, one comma group
  local arg=$1 rest item g=$GROUP_COUNT
  GROUP_COUNT=$((GROUP_COUNT+1)); rest=$arg
  while :; do case "$rest" in *,*) item=${rest%%,*}; rest=${rest#*,}; add_ref "$item" "$g" ;; *) add_ref "$rest" "$g"; break ;; esac; done
}
add_file() { # lines from file, each line one comma group
  local file=$1 line
  [ -r "$file" ] || die "cannot read list"
  while IFS= read -r line || [ -n "$line" ]; do line=$(trim "$line"); case "$line" in ''|'#'*) continue ;; esac; add_arg "$line"; done < "$file"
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
VIEW_JQ="${REASON_JQ}"'
(.title // "") as $t | ([(.labels // [])[]? | .name // "" | select(test("^(gate|ask):"; "i"))] | join(",") | gsub("[[:cntrl:]]"; " ")) as $l |
(.headRefOid | if type == "string" then gsub("[[:cntrl:]]"; " ") else "" end) as $sha |
(if (.reviews | type) == "array" then .reviews else error end) as $rv |
([$rv[] | select((.author.login // .user.login // "") == "'"$REVIEWER"'" and (((.state // "") | ascii_upcase) == "APPROVED" or ((.state // "") | ascii_upcase) == "CHANGES_REQUESTED" or ((.state // "") | ascii_upcase) == "DISMISSED"))]) as $m |
([$m[] | select(((.state // "") | ascii_upcase) == "CHANGES_REQUESTED")]) as $r |
($m | length) as $mc | ($m | last) as $last | ($r | last) as $rlast |
(if $last == null then "none" elif (($last.state // "") | ascii_upcase) == "CHANGES_REQUESTED" then "CHANGES_REQUESTED" elif (($last.commit.oid // $last.commit_id // "") == $sha) then (($last.state // "") | ascii_upcase) else "none" end) as $vote |
($mc | tostring) + ":" + ((($last // {}) | (.id // .submittedAt // .submitted_at // .node_id // "")) | tostring) as $vkey |
(($r | length) | tostring) + ":" + ((($rlast // {}) | (.id // .submittedAt // .submitted_at // .node_id // "")) | tostring) as $rkey |
[($t | gsub("[[:cntrl:]]"; " ")), $sha, (.baseRefName | if type == "string" then gsub("[[:cntrl:]]"; " ") else "" end), $w, $l, $why,
 (if (.state | type) == "string" then (.state | ascii_downcase) else "" end),
 (if (.state | type) != "string" or (has("mergedAt") | not) then "" elif (.state | ascii_upcase) == "MERGED" or .mergedAt != null then "true" else "false" end),
 (if (.isDraft | type) == "boolean" then (.isDraft | tostring) else "" end), $vote, $vkey, $rkey] | join("\u001f")'
# List once, with the snapshot we will compare against after the answer.
i=0
while [ "$i" -lt "$COUNT" ]; do
  repo=${PR_REPO[$i]}; num=${PR_NUM[$i]}
  if ! snap=$(read_snapshot "$repo" "$num") || ! parse_snapshot "$snap"; then
    PR_BAD[$i]=1; PR_SHA[$i]=''; PR_BASE[$i]=''; PR_VOTE[$i]=''; PR_VKEY[$i]=''; PR_RKEY[$i]=''; PR_DRAFT[$i]=''
    printf '%s. %s#%s [unreadable] | could not read it\n' "$((i+1))" "$(clean "$repo")" "$num"
  else
    PR_BAD[$i]=0; PR_SHA[$i]=$S_SHA; PR_BASE[$i]=$S_BASE; PR_VOTE[$i]=$S_VOTE; PR_VKEY[$i]=$S_VKEY; PR_RKEY[$i]=$S_RKEY; PR_DRAFT[$i]=$S_DRAFT
    reason=$S_WAIT; [ -z "$S_LABELS" ] || reason="${reason:+$reason; }$S_LABELS"; [ -z "$S_WHY" ] || reason="${reason:+$reason; }$S_WHY"
    [ -n "$reason" ] || reason="waiting for a person"
    printf '%s. %s#%s %s [%s] %s | reviewer: %s\n' "$((i+1))" "$(clean "$repo")" "$num" "$(clean "$S_TITLE")" "${S_SHA:0:10}" "$(clean "$reason")" "$(clean "$S_VOTE")"
  fi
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
  *) case "$answer" in ,*|*,|*,,*|*,[[:space:]]*,*) die "answer not understood; nothing approved" ;; esac
     norm=$(printf '%s' "$answer" | tr ',' ' ')
     for tok in $norm; do
       case "$tok" in ''|*[!0-9]*) die "answer not understood; nothing approved" ;; esac
       while [ "${tok#0}" != "$tok" ]; do tok=${tok#0}; done
       [ -n "$tok" ] && [ "${#tok}" -le 9 ] || die "answer not understood; nothing approved"
       n=$((10#$tok)); if [ "$n" -lt 1 ] || [ "$n" -gt "$COUNT" ]; then die "answer not understood; nothing approved"; fi
       case "$OMIT" in *" $n "*) die "answer named $n twice; nothing approved" ;; esac; OMIT="${OMIT}${n} "
     done
     [ "$OMIT" != ' ' ] || die "answer not understood; nothing approved" ;;
esac
GROUP_STOP=(); g=0; while [ "$g" -lt "$GROUP_COUNT" ]; do GROUP_STOP[$g]=0; g=$((g+1)); done
FAILED=0; i=0
while [ "$i" -lt "$COUNT" ]; do
  g=${PR_GROUP[$i]}; repo=${PR_REPO[$i]}; num=${PR_NUM[$i]}
  if [ "${GROUP_STOP[$g]}" -eq 1 ]; then printf 'held up by an earlier pull request in its comma group: %s#%s\n' "$(clean "$repo")" "$num"; FAILED=1; i=$((i+1)); continue; fi
  if case "$OMIT" in *" $((i+1)) "*) true ;; *) false ;; esac; then printf 'left out: %s#%s\n' "$(clean "$repo")" "$num"; GROUP_STOP[$g]=1; i=$((i+1)); continue; fi
  if [ "${PR_BAD[$i]}" -eq 1 ]; then stop_pr "$i" "could not read it"; i=$((i+1)); continue; fi
  if ! snap=$(read_snapshot "$repo" "$num") || ! parse_snapshot "$snap"; then stop_pr "$i" "could not read it again"; i=$((i+1)); continue; fi
  if [ "$S_SHA" != "${PR_SHA[$i]}" ]; then stop_pr "$i" "a new commit appeared since the list was shown"
  elif [ "$S_BASE" != "${PR_BASE[$i]}" ]; then stop_pr "$i" "a new base branch appeared since the list was shown"
  elif refusal_changed "$i"; then
    stop_pr "$i" "a new refusal appeared since the list was shown"
  elif [ "$S_STATE" != "open" ] || [ "$S_MERGED" = "true" ]; then stop_pr "$i" "it is no longer open"
  elif [ "${PR_DRAFT[$i]}" = "false" ] && [ "$S_DRAFT" = "true" ]; then stop_pr "$i" "it became a draft"
  fi
  if [ "${GROUP_STOP[$g]}" -eq 1 ]; then i=$((i+1)); continue; fi
  existing=0; lock_comment "$repo" "$num" "$S_SHA"
  if ! owner=$(owner_login 2>/dev/null); then unlock_comment; stop_pr "$i" "could not read the owner login"; i=$((i+1)); continue; fi
  has_owner_approval "$repo" "$num" "$S_SHA" "$owner"; rc=$?
  if [ "$rc" -eq 0 ]; then existing=1
  elif [ "$rc" -ne 1 ]; then unlock_comment; stop_pr "$i" "could not read the approval comments"; i=$((i+1)); continue
  fi
  if [ "$existing" -eq 0 ] && ! out=$(gh pr comment "$num" --repo "$repo" --body "approve $S_SHA" 2>&1); then
    unlock_comment; stop_pr "$i" "the approval comment failed"; print_log "$out"; i=$((i+1)); continue
  fi
  unlock_comment
  printf 'approved %s#%s at %s\n' "$(clean "$repo")" "$num" "${S_SHA:0:10}"
  if ! run_id=$(failed_principles "$repo" "$S_SHA"); then stop_pr "$i" "could not read the principles check"; i=$((i+1)); continue; fi
  if [ -n "$run_id" ]; then
    if ! out=$(gh run rerun "$run_id" --repo "$repo" --failed 2>&1); then stop_pr "$i" "rerunning the failed principles job failed"; print_log "$out"; i=$((i+1)); continue; fi
    printf 'rerunning principles run %s for %s#%s\n' "$run_id" "$(clean "$repo")" "$num"
  fi
  has_merge_queue "$repo"; qrc=$?
  if [ "$qrc" -eq 0 ]; then queue=1
  elif [ "$qrc" -eq 1 ]; then queue=0
  else stop_pr "$i" "could not tell whether the branch has a merge queue"; i=$((i+1)); continue
  fi
  deadline=$((SECONDS + TIMEOUT))
  if [ "$POLL" -gt 0 ]; then MAX_ATTEMPTS=$((TIMEOUT / POLL + 2)); else MAX_ATTEMPTS=1000; fi
  attempt=0; submitted=0
  while :; do
    attempt=$((attempt+1))
    if ! snap=$(read_snapshot "$repo" "$num") || ! parse_snapshot "$snap"; then
      stop_pr "$i" "could not read it while waiting to merge"; break
    fi
    if [ "$S_SHA" != "${PR_SHA[$i]}" ]; then stop_pr "$i" "a new commit appeared while waiting to merge"; break; fi
    if [ "$S_BASE" != "${PR_BASE[$i]}" ]; then stop_pr "$i" "a new base branch appeared while waiting to merge"; break; fi
    if refusal_changed "$i"; then
      stop_pr "$i" "a new refusal appeared while waiting to merge"; break
    fi
    if [ "$S_STATE" != "open" ] || [ "$S_MERGED" = "true" ]; then
      if [ "$submitted" -eq 1 ] && [ "$S_MERGED" = "true" ]; then
        printf 'merged %s#%s at %s\n' "$(clean "$repo")" "$num" "${PR_SHA[$i]:0:10}"; break
      fi
      stop_pr "$i" "it is no longer open"; break
    fi
    if [ "$submitted" -eq 0 ]; then
      extra=''; [ "$queue" -eq 1 ] && extra=' --auto'
      out=$(gh pr merge "$num" --repo "$repo" --match-head-commit "${PR_SHA[$i]}" --squash$extra 2>&1) && ok=1 || ok=0
      if [ "$ok" -eq 1 ]; then submitted=1; printf 'asked GitHub to merge %s#%s at %s\n' "$(clean "$repo")" "$num" "${PR_SHA[$i]:0:10}"; continue; fi
      print_log "$out"
    fi
    if [ "$SECONDS" -ge "$deadline" ] || [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
      stop_pr "$i" "GitHub did not accept the merge within $TIMEOUT seconds"; break
    fi
    printf 'waiting for GitHub to accept the merge of %s#%s at %s\n' "$(clean "$repo")" "$num" "${PR_SHA[$i]:0:10}"
    sleep "$POLL" || true
  done
  i=$((i+1))
done
exit "$FAILED"
