#!/usr/bin/env bash
# 'data' dalını ./store klasörüne bağlar (setup) ve tek commit'lik anlık görüntü olarak yayımlar (publish).
# Dal her zaman TEK commit tutar: depo zamanla şişmez. Tabloların kendi geçmişi dosyaların içindedir.
# Streamlit etiketleri aynı dala yazabilir; çakışmada etiket dosyası korunur (force-with-lease).
set -euo pipefail
CMD="${1:-}"
BRANCH="${DATA_BRANCH:-data}"
git config --local user.name "radar-bot"
git config --local user.email "radar-bot@users.noreply.github.com"
REF="refs/heads/$BRANCH"

setup() {
  if git fetch --depth=1 origin "$REF"; then
    git worktree add -f store FETCH_HEAD --detach
    git -C store rev-parse HEAD > .data_base_sha
  else
    local remote_status=0
    git ls-remote --exit-code --heads origin "$REF" >/dev/null || remote_status=$?
    if [[ "$remote_status" != 2 ]]; then
      echo "Veri dalının bulunmadığı doğrulanamadı. Mevcut veri korunuyor." >&2
      return 1
    fi
    echo "'$BRANCH' dalı yok, yeni oluşturulacak."
    git worktree add -f --detach store
    (cd store && git rm -rq . 2>/dev/null || true && find . -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +)
    : > .data_base_sha
  fi
}

snapshot() {
  cd store
  git checkout -q --orphan "snap-$$" 2>/dev/null || git checkout -q -B "snap-$$"
  git add -A
  git commit -q -m "data snapshot ${RUN_LABEL:-run} $(date -u +%Y-%m-%dT%H:%MZ)" || true
  cd ..
}

publish() {
  local base next
  base="$(cat .data_base_sha)"
  snapshot
  for i in 1 2 3 4; do
    if git -C store push --force-with-lease="$REF:$base" origin "HEAD:$REF"; then
      echo "Yayımlandı."; return 0
    fi
    git -C store fetch --depth=1 origin "$REF"
    next="$(git -C store rev-parse FETCH_HEAD)"
    if [[ "$next" == "$(git -C store rev-parse HEAD)" ]]; then
      echo "Yayın uzaktaki dalda doğrulandı."; return 0
    fi
    if [[ "$next" != "$base" ]]; then
      if [[ -z "$base" ]] || ! git -C store diff --quiet "$base" "$next" -- . ':(exclude)labels/labels.jsonl'; then
        echo "Veri dalı eşzamanlı olarak değişti. Yeni verinin üzerine yazılmadı." >&2
        return 1
      fi
      if git -C store cat-file -e "$next:labels/labels.jsonl" 2>/dev/null; then
        mkdir -p store/labels
        git -C store show "$next:labels/labels.jsonl" > store/labels/labels.jsonl
      else
        rm -f store/labels/labels.jsonl
      fi
      git -C store add -A
      git -C store commit -q --amend -m "data snapshot ${RUN_LABEL:-run} (merged labels)"
      base="$next"
    fi
    sleep $((i * 3))
  done
  echo "Yayımlama başarısız."; return 1
}

case "$CMD" in
  setup) setup ;;
  publish) publish ;;
  *) echo "kullanım: $0 setup|publish"; exit 2 ;;
esac
