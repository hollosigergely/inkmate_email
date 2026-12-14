# shared by stack-*.sh (sourced). PROJECT defaults to the compose project name "hte-mail".
IMG=hte-mail-mail
vol() { echo "${PROJECT}_$1"; }
ensure_vol() {  # create a volume labelled like compose does (so compose adopts it without warnings)
  docker volume inspect "$(vol "$1")" >/dev/null 2>&1 ||
    docker volume create --label "com.docker.compose.project=$PROJECT" --label "com.docker.compose.volume=$1" "$(vol "$1")" >/dev/null
}
need_image() { docker image inspect "$IMG" >/dev/null 2>&1 || { echo "Image $IMG missing: run 'docker compose build' first" >&2; exit 1; }; }
