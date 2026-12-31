#!/bin/bash
# The owner's approval of pull requests, in one answer:
#
#     bash approve.sh repo/number [repo/number ...]     one after a comma lands after the one before it: a/1,b/2
#
# It lists each pull request with what it does and why it waits for a person, and asks once. For those that stay it writes
# `approve <commit>`, which the check `principles` reads (nousergon_lib.redline.approval), and merges on green. One that
# stops holds up only what is joined to it by a comma. Running it again is safe. It works with the bash 3.2 of a Mac.
exec 1>&2
set -uo pipefail
[ $# -gt 0 ] || { echo "STOPPED: name at least one pull request, for example nousergon-lib/1215"; exit 1; }
gh auth status >/dev/null 2>&1 </dev/null || { echo "STOPPED: run gh auth login, then this again"; exit 1; }
! command -v caffeinate >/dev/null || caffeinate -i -w $$ &
dir=$(mktemp -d) || exit 1
trap 'rm -rf "$dir"' EXIT
note() { echo "$1"; echo "  $1" >>"$dir/sum"; case "$1" in STOPPED*) : >"$dir/bad" ;; esac; }
pull() { gh api "repos/nousergon/$1/pulls/$2" --jq "$3" </dev/null; }
principles() { gh api "repos/nousergon/$1/commits/$2/check-runs?check_name=principles&per_page=100" --jq '[.check_runs[]]|max_by(.id)|"\(.status) \(.conclusion) \(.details_url)"' </dev/null; }
# verdict <repo> <number> <commit>: our reviewer's last vote on that commit, or none
verdict() {
  local v
  v=$(gh api --paginate "repos/nousergon/$1/pulls/$2/reviews?per_page=100" --jq ".[]|select(.user.login==\"nousergon-reviewer[bot]\" and .commit_id==\"$3\" and (.state|IN(\"APPROVED\",\"CHANGES_REQUESTED\",\"DISMISSED\")))|.state" </dev/null) || return 1
  v=$(tail -1 <<<"$v"); echo "${v:-none}"
}
# say <repo> <number> <commit> <the verdict that the owner saw>: the owner's approval of that commit, once, and a new run of the check that reads it
say() {
  local r=repos/nousergon/$1 s i first=''
  s=$(gh api "$r/issues/$2/comments?per_page=100" --jq "[.[]|select(.user.login==\"cipher813\" and .performed_via_github_app==null and .created_at==.updated_at and .body==\"approve $3\")]|length" </dev/null) || return 1
  i=$(verdict "$1" "$2" "$3") || return 1
  [ "$i" != CHANGES_REQUESTED ] || [ "$4" = CHANGES_REQUESTED ] || { echo "$1/$2: our reviewer refused it after the list was shown"; return 1; }
  [ "$s" != 0 ] || gh api "$r/issues/$2/comments" -f body="approve $3" --silent </dev/null || return 1
  [ "$(principles "$1" "$3")" != "null null null" ] || return 0 # this repository has no such check
  for i in $(seq 60); do
    s=$(principles "$1" "$3") || s=
    case "$s" in
      "completed success "*) return 0 ;;
      "$first") ;; # GitHub still shows the job from before the new run
      "completed failure "*) [ -z "$first" ] || return 2
        first=$s; gh api -X POST "$r/actions/runs/$(sed -E 's#.*/runs/([0-9]+)/.*#\1#' <<<"$s")/rerun-failed-jobs" --silent </dev/null || return 1 ;;
    esac
    sleep "${NAP:-10}"
  done
  return 1
}
# newest <repo> <number> <commit>: takes in main by GitHub itself and prints the new commit, only if it is that commit plus main and nothing else
newest() {
  local r=repos/nousergon/$1 n=$3 p i
  gh api -X PUT "$r/pulls/$2/update-branch" -f expected_head_sha="$3" --silent </dev/null || return 1
  for i in $(seq 20); do sleep "${NAP:-6}"; n=$(pull "$1" "$2" .head.sha) || n=$3; [ "$n" = "$3" ] || break; done
  [ "$n" != "$3" ] || return 1
  p=$(gh api "$r/commits/$n" --jq '"\(.commit.committer.name) \(.commit.verification.verified) \([.parents[].sha]|join(" "))"' </dev/null) || return 1
  case "$p" in "GitHub true $3 "*) ;; *) return 1 ;; esac
  case "$(gh api "$r/compare/${p##* }...main" --jq .status </dev/null)" in ahead|identical) echo "$n" ;; *) return 1 ;; esac
}
land() { # <repo> <number> <commit> <the verdict that the owner saw>
  local r=repos/nousergon/$1 c=$3 s i rc queue
  queue=$(gh api "$r/rules/branches/main" --jq '[.[]|select(.type=="merge_queue")]|length' </dev/null) || return 1
  s=$(pull "$1" "$2" '"\(.merged) \(.state) \(.draft) \(.head.sha)"') || return 1
  case "$s" in "true "*) return 0 ;; "false open false $c") ;; *) echo "$1/$2 changed since you said yes"; return 1 ;; esac
  if [ "$queue" = 0 ]; then # no merge queue: GitHub may ask for the newest main first
    for i in 1 2 3 4 5; do s=$(pull "$1" "$2" .mergeable_state) || s=unknown; [ "$s" = unknown ] || break; sleep "${NAP:-5}"; done
    [ "$s" != behind ] || { c=$(newest "$1" "$2" "$c") && [ -n "$c" ] || { echo "$1/$2 could not take in main"; return 1; }; }
  fi
  say "$1" "$2" "$c" "$4"; rc=$?
  if [ $rc = 2 ]; then
    echo "$1/$2: the check of this version is older than main. GitHub takes in main, then the check runs again."
    c=$(newest "$1" "$2" "$c") && [ -n "$c" ] || { echo "$1/$2 could not take in main"; return 1; }
    say "$1" "$2" "$c" "$4"; rc=$?
  fi
  [ $rc = 0 ] || { echo "$1/$2: GitHub's check did not accept the approval"; return 1; }
  for i in $(seq 80); do
    s=$(gh api "$r/commits/$c/check-runs?per_page=100" --jq 'if (.check_runs|length)==0 then "running" else [.check_runs|group_by(.name)[]|max_by(.id)|select(.status!="completed" or (.conclusion|IN("success","skipped","neutral")|not))|.name+"="+(.conclusion // "running")]|join(", ") end' </dev/null) || s=running
    case "$s" in "") break ;; *running*) sleep "${NAP:-15}" ;; *) echo "$1/$2 is not green: $s"; return 1 ;; esac
  done
  [ -z "$s" ] || { echo "$1/$2: its checks did not end in time"; return 1; }
  if [ "$queue" = 0 ]; then gh api -X PUT "$r/pulls/$2/merge" -f merge_method=squash -f sha="$c" --jq .message </dev/null; return; fi
  # shellcheck disable=SC2016 # GraphQL's own variables
  gh api graphql -f query='mutation($p:ID!,$o:GitObjectID!){enqueuePullRequest(input:{pullRequestId:$p,expectedHeadOid:$o}){mergeQueueEntry{state}}}' -f p="$(pull "$1" "$2" .node_id)" -f o="$c" --silent </dev/null || return 1
  echo "$1/$2 is in the merge queue. This takes up to 20 minutes."
  for i in $(seq 80); do [ "$(pull "$1" "$2" .merged)" != true ] || return 0; sleep "${NAP:-30}"; done
  echo "$1/$2 is still in the queue or fell out of it"; return 1
}
# skip <group> <what to say>: number $n does not land, so nothing after it in its group does
skip() { echo "$n $1" >>"$dir/gone"; note "$2"; }
gone() { [ -e "$dir/gone" ] && awk -v g="$1" -v n="$n" '$2 == g && $1 < n { hit = 1 } END { exit !hit }' "$dir/gone"; }
# why <repo> <number> <commit>: the reason that the pull request gives, else what the check `principles` found, else the
# issue's own words
why() {
  local t i
  t=$(pull "$1" "$2" '.body // ""') || return
  i=$(grep -iE '^[^A-Za-z]*merge[*_ ]*:' <<<"$t" | grep -viE '^[^A-Za-z]*merge[^A-Za-z]*(auto|agent)' | head -1 | sed -E 's/^[^:]*:[*_ ]*//; s/ *· *Operator:.*//')
  [ -z "$i" ] || { echo "$i"; return; }
  i=$(principles "$1" "$3" | sed -nE 's#.*/job/([0-9]+).*#\1#p')
  [ -z "$i" ] || i=$(gh api "repos/nousergon/$1/actions/jobs/$i/logs" </dev/null 2>/dev/null | grep -oE '"red line [1-5] \[[^"]*"' | head -1 | tr -d '"')
  case "$i" in *'[guard-code]'*) i="red line 3, it changes the merge rules or the merge bot itself: $(sed -E 's/.*\] ([^:]*):.*/\1/' <<<"$i")" ;; esac
  [ -z "$i" ] || { echo "$i"; return; }
  i=$(sed -nE 's/.*Closes ([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)#([0-9]+).*/\1\/issues\/\2/p' <<<"$t" | head -1)
  [ -z "$i" ] || i=$(gh api "repos/$i" --jq '([.body // ""|splits("\n")|select(test("red[- ]line [1-5]|(brian|person|owner) (merges|must merge)|merge is brian";"i"))]|first)
    // (if any(.labels[];.name=="gate:operator") then "its issue asks for your approval: \(.html_url)" else "" end)' </dev/null)
  echo "${i:-no reason is written down. Leave it out and ask Claude}"
}
n=0
for group in "$@"; do
  for x in $(tr , ' ' <<<"$group"); do
    n=$((n + 1)) repo=${x%/*} num=${x#*/}
    ! gone "$group" || { skip "$group" "left out $x, because it comes after one that does not land"; continue; }
    [[ "$x" =~ ^[A-Za-z0-9_.-]+/[0-9]+$ ]] || { skip "$group" "STOPPED  $x is not a repository and a number"; continue; }
    s=$(pull "$repo" "$num" '"\(.merged) \(.state) \(.draft) \(.head.sha) \(.title)"') || { skip "$group" "STOPPED  $x could not be read"; continue; }
    case "$s" in "true "*) note "done     $x was merged already"; continue ;; "false open false "*) ;; *) skip "$group" "left out $x: it is closed or a draft"; continue ;; esac
    read -r _ _ _ c title <<<"$s"
    v=$(verdict "$repo" "$num" "$c") || { skip "$group" "STOPPED  $x: could not read what our reviewer said"; continue; }
    shown=$v
    case "$v" in
      APPROVED) v="passed this version" ;;
      CHANGES_REQUESTED) v="REFUSED this version"
        [ $# = 1 ] && [ "$group" = "$x" ] || { skip "$group" "left out $x: our reviewer refused it. To let it in all the same, name it alone"; continue; } ;;
      *) v="has not seen this version" ;;
    esac
    echo "$n $x $c $group $shown" >>"$dir/list"
    printf '\n%s. %s: %s\n   Version %s\n   Why you: %s\n   Our reviewer %s. https://github.com/nousergon/%s/pull/%s\n' "$n" "$x" "$title" "${c:0:10}" "$(why "$repo" "$num" "$c" | cut -c1-300)" "$v" "$repo" "$num"
  done
done
if [ -s "$dir/list" ]; then
  printf '\nYour yes is for the versions above. Where GitHub asks for the newest main first, it also holds for\nthat version with main added by GitHub, and nothing else.\n'
  while :; do
    printf '\nType all to let these in, the numbers to leave out (like 2 5), or none: '
    a=; read -r a <"${ASK_FROM:-/dev/tty}" || a=none
    a=$(tr ',' ' ' <<<"$a" | xargs)
    case "$a" in
      all) a=; break ;;
      none) a=$(cut -d' ' -f1 "$dir/list" | xargs); break ;;
      '' | *[!0-9\ ]*) ;;
      *) for i in $a; do grep -q "^$i " "$dir/list" || { echo "There is no $i in the list."; a=; break; }; done
        [ -z "$a" ] || break ;;
    esac
  done
  while read -r n x c group shown; do
    case " $a " in *" $n "*) skip "$group" "left out $x"; continue ;; esac
    if gone "$group"; then note "left out $x, because it comes after one that does not land"; else echo "$n $x $c $group $shown" >>"$dir/todo"; fi
  done <"$dir/list"
fi
# One lane for each first repository, all at the same time; a lane takes its groups one after the other.
lane() {
  local last='' failed='' i x c group shown
  while read -r i x c group shown; do
    [ "$group" = "$last" ] || failed=
    last=$group
    if [ -n "$failed" ]; then note "STOPPED  $x was not started, because it comes after $failed"
    elif land "${x%/*}" "${x#*/}" "$c" "$shown"; then note "done     $x is merged"
    else failed=$x; note "STOPPED  $x"; fi
  done
}
if [ -s "$dir/todo" ]; then
  printf '\nNo more questions. Leave this window open.\n'
  while read -r r; do
    awk -v r="$r/" 'index($4, r) == 1' "$dir/todo" | lane &
    lanes="${lanes:-} $!"
  done < <(cut -d' ' -f4 "$dir/todo" | cut -d/ -f1 | sort -u)
  # shellcheck disable=SC2086 # one word for each lane; a bare `wait` would also wait for caffeinate
  wait $lanes
fi
echo; echo "=== Result"; cat "$dir/sum"
[ -e "$dir/bad" ] || { echo "DONE"; exit 0; }
echo "STOPPED: send Claude everything above. Running this again is safe."
exit 1
