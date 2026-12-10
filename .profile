# Shell Style Guide: https://google.github.io/styleguide/shellguide.html

# enable vi mode
set -o vi

# helper functions
checkCMD () { command -v "$1" > /dev/null 2>&1; }
checkRun () { checkCMD "$1" && "$@"; }
path_prepend () {
  case ":${PATH}:" in
    *":$1:"*) ;;
    *) PATH="$1${PATH:+:${PATH}}" ;;
  esac
}
ld_library_path_prepend () {
  case ":${LD_LIBRARY_PATH:-}:" in
    *":$1:"*) ;;
    *) LD_LIBRARY_PATH="$1${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}" ;;
  esac
}

# general aliases
alias ..="cd .."
alias bv="uv version --bump"
alias cc="claude --model default"
alias cca="claude agents"
alias ccc="CLAUDE_CODE_USE_VERTEX=1 CLOUD_ML_REGION=global claude"
alias ccf="claude --model fable"
alias ccusage="npx -y ccusage@latest"
alias conf="vim ~/.profile"
alias cxusage="npx -y @ccusage/codex@latest"
alias dsh="$HOME/.local/bin/dsh"
alias gdate="date"
alias la="ls -ah"
alias ll="ls -lh"
alias reload="source ~/.profile"
alias sp="scoop"
alias st="stern --tail 200 --color=always"
alias ta="tmux attach"
alias tf="terraform"
alias tsl="tailscale"
alias vk="HOST=0.0.0.0 PORT=20080 npx -y vibe-kanban@latest"
alias wea="curl https://wttr.in/"
alias yn="yarn"

# conditional aliases
if checkCMD nvim; then
  alias vi="nvim"
  alias vim="nvim"
fi
if [[ "${OS}" == "Windows_NT" || -z "${OS}" ]]; then
  alias ls="/bin/ls --color"
fi

# general functions
unalias cx 2>/dev/null
cx() (
  local cx_open_files_limit
  cx_open_files_limit="$(ulimit -Sn)"
  if [[ "${cx_open_files_limit}" != "unlimited" && "${cx_open_files_limit}" -lt 4096 ]]; then
    ulimit -Sn 4096 || return
  fi
  codex --yolo "$@"
)

update () {
  checkRun scoop update -a
  checkRun scoop cleanup -a
  checkRun scoop cache rm -a
  git -C ~/.vim pull --rebase
  git -C ~/.lki pull --rebase
  checkRun python -m pip install -U pip setuptools wheel virtualenv pipenv pynvim
  checkRun go install github.com/oligot/go-mod-upgrade@latest
  checkRun npm i -g npm
  checkRun brew update
  checkRun brew upgrade
}
ws () {
  WS=$(find -L ~/code/src -maxdepth 4 -name .git | sed "s/\/.git$//" | sort | fzf --exact --filter "$*" | fzf -1 -0)
  [ -z "${WS}" ] && return 0
  cd "${WS}" || return 1
}
ggv() {
  local PATTERN
  local -a FILES
  PATTERN="${1}"
  shift
  if [[ -z "${PATTERN}" ]]; then
    return 0
  fi
  mapfile -t FILES < <(git grep -- "${PATTERN}" | cut -d':' -f1 | sort -u | fzf -m -1 -0)
  if (( ${#FILES[@]} > 0 )); then
    vim -- "${FILES[@]}"
  fi
}

# brew aliases
alias bi="brew install"
alias bic="brew install --cask"
alias br="brew"
alias bs="brew search"

# git aliases
alias frd="git f && git rd"
alias g="git"
gbad() {
  local selected branch wt status

  status=0
  selected="$(git branch --list | grep -Ev '^[*+] ' | fzf -m -1 -0)" || return $?
  if [ -n "${selected}" ]; then
    while IFS= read -r branch; do
      branch="${branch#"${branch%%[![:space:]]*}"}"
      [ -z "${branch}" ] && continue
      git branch -D "${branch}" || status=1
    done <<< "${selected}"
  fi

  while IFS= read -r wt; do
    [ -z "${wt}" ] && continue
    if [ -n "$(git -C "${wt}" status --porcelain=v1)" ]; then
      printf 'gbad: skipping dirty detached worktree: %s\n' "${wt}" >&2
      status=1
      continue
    fi
    git worktree remove "${wt}" || status=1
  done < <(git worktree list --porcelain | awk '
    /^worktree / { path = substr($0, 10) }
    /^detached$/ { print path }
  ')

  return "${status}"
}
alias gcr="gf && gbr -r | grep -E 'lirian[-/]' | sed 's#origin/##' | awk '{\$1=\$1};1' | fzf | xargs -I{} bash -c 'git checkout {} && git reset --hard origin/{}'"
alias ghb="gh browse"
alias ghpc="gpd && gh pr create -f && ghpr"
alias ghpr="gh pr view -w"
ghlgtm() {
  local pr method merged
  pr=$(gh pr view ${1:+"$1"} --json url --jq .url) || return
  gh pr review "${pr}" --approve --body "lgtm" || return
  # 已合并的 PR 上 gh pr merge --auto 会静默退出 0，这里要自己查并提示。
  merged=$(gh pr view "${pr}" --json mergedAt,mergedBy --jq 'select(.mergedAt) | "\(.mergedBy.login) at \(.mergedAt)"') || return
  if [ -n "${merged}" ]; then
    printf 'ghlgtm: already merged by %s: %s\n' "${merged}" "${pr}" >&2
    return 0
  fi
  method=$(gh repo view "${pr%/pull/*}" --json viewerDefaultMergeMethod --jq '.viewerDefaultMergeMethod | ascii_downcase') || return
  # --auto：能合就立即合，否则开 auto merge。approve 后 GitHub 的合并状态可能还没更新，失败时重试一次。
  gh pr merge "${pr}" --auto "--${method}" && return
  sleep 3
  gh pr merge "${pr}" --auto "--${method}"
}
alias gof="git log --all --pretty=format:'%Cred%h%Creset -%C(yellow)%d%Creset %s %Cgreen(%cr) %C(bold blue)<%an>%Creset' --abbrev-commit --date=relative --color=always | head -n 1000 | fzf --ansi --no-sort --preview 'git show {1} --color=always' --preview-window=:wrap | cut -d' ' -f1"
alias it="git"
alias lg="git logg"
alias lgs="git logs"
alias qgit="git"
gwta() { git fetch origin main && mkdir -p ~/code/src/worktrees && git worktree add -b lirian/$1 ~/code/src/worktrees/$1 origin/main; }
gwtd() {
  local selected line WT_PATH WT_BRANCH status
  local -a pids

  selected="$(git worktree list --porcelain | awk '
    /^worktree / { path = substr($0, 10) }
    /^branch / {
      branch = substr($0, 8)
      sub("^refs/heads/", "", branch)
      if (branch == "main" || branch == "master") next
      print path "\t" branch
    }
  ' | fzf -m -1 -0 --delimiter=$'\t' --with-nth=2,1 --prompt='worktree> ')"

  [ -z "${selected}" ] && return 0

  status=0
  pids=()
  while IFS= read -r line; do
    WT_PATH="${line%%$'\t'*}"
    WT_BRANCH="${line#*$'\t'}"
    (
      git worktree remove "${WT_PATH}" --force && git branch -D "${WT_BRANCH}"
    ) &
    pids+=("$!")
  done <<< "${selected}"

  for pid in "${pids[@]}"; do
    wait "${pid}" || status=1
  done

  return "${status}"
}

# gcloud aliases
alias gc="gcloud"
alias gcp="gcloud projects"

# node aliases
alias nd="npm run dev"
alias nr="npm run"
alias nci="npm clean-install"

# nx aliases
alias nxd="nx dev"

# go aliases
alias gmt="go mod tidy"
alias gfm="go fmt"
alias gmu="go-mod-upgrade"  # https://github.com/oligot/go-mod-upgrade
alias gilo="go list -u -m -f '{{if not .Indirect}}{{.}}{{end}}' all"
gguv() { go get -u -v github.com/"${1}"; }

# python/pip/pipenv aliases
alias pf="pipenv run fab"
alias pii="python -m pip install"
alias piiu="python -m pip install -U"
alias pilo="python -m pip install -U pip black && python -m pip list --outdated"
alias pip="python -m pip"
alias pm="python manage.py"
alias pmt="python manage.py test"
alias ppm="pipenv run python manage.py"
alias pr="pipenv run"
alias psi="python setup.py install"
alias pv="pipenv"
alias pvs="pipenv shell --fancy"
alias pvsd="pipenv sync --dev && pipenv clean"
alias pvud="pipenv update --dev && pipenv clean"

alias jsonify="python -mjson.tool"

# make aliases
alias m="make"
alias mb="make build"
alias mf="make fmt"
alias ml="make lint"
alias mm="make migrations"
alias ms="make ensure"
alias mt="make test"

# docker aliases from tcnksm/docker-alias
alias d="docker"
alias dc="docker compose"
alias dex="docker exec -i -t"
alias di="docker images"
alias dip="docker inspect --format '{{ .NetworkSettings.IPAddress }}'"
alias dkd="docker run -d -P"
alias dki="docker run -i -t -P --rm"
alias dl="docker logs -f --tail=100"
alias dpa="docker ps -a"
alias dpq="docker ps -l -q"
alias dps="docker ps"
alias drminone="docker images | grep none | tr -s ' ' | cut -d' ' -f3 | xargs -I{} docker rmi {}"
alias dspf="docker system prune -f"
dalias() { alias | grep 'docker' | sed "s/^\([^=]*\)=\(.*\)/\1 => \2/"| sed "s/['|\']//g" | sort; }
dbash() { docker exec -it "$(docker ps -aqf "name=${1}")" bash; }
dbu() { docker build -t="${1}" .; }
dkiv() { MSYS_NO_PATHCONV=1 dki -v "$(pwd)":/app --workdir /app "$@"; }
dri() { docker rmi "$(docker images -q)"; }
drm() { docker rm "${1}"; }
drmf() { docker stop "${1}"; docker rm "${1}"; }
# dsh() { docker exec -it "$(docker ps -aqf "name=${1}")" sh; }
dstop() { docker stop "$(docker ps -a -q)"; }

alias ts="dki soimort/translate-shell"
alias tz="ts :zh"

# kubectl aliases
alias k="kubectl"
alias kk="k9s"
alias kaf="kubectl apply -f"
alias kak="kubectl apply -k"
alias kc="kubectl config"
alias kd="kubectl describe"
alias kdel="kubectl delete"
alias ke="kubectl edit"
alias kex="kubectl exec -it"
alias kg="kubectl get"
alias kga="kubectl get all"
alias kgns="kubectl get ns"
alias kgp="kubectl get pods"
alias kgpa="kubectl get pods -A"
alias kr="kubectl rollout"
alias krr="kubectl rollout restart"
alias krs="kubectl rollout status"
alias kt="kubectl top"
kbash() { kex "$(kpo "${1}")" -- bash; }
kpm() { kex "$(kpo "${1}")" -- python manage.py shell; }
kppm() { kex "$(kpo "${1}")" -- pipenv run python manage.py shell; }
kpo() { kg po | grep "${1}" | head -n1 | cut -d" " -f1; }
kpy() { kex "$(kpo "${1}")" -- python; }
ksh() { kex "$(kpo "${1}")" -- sh; }
ktl() { stern --tail 200 --color=always "${1}" | grep -Ev ' (200|201|202|204|301|302|304) '; }
kcl() {
  local context="${1:-}" target_ns="${2:-}" current ns prev_file c
  prev_file="${XDG_STATE_HOME:-${HOME}/.local/state}/kctx-prev"
  current=$(kubectl config current-context 2>/dev/null)
  if [[ "${context}" == "-" ]]; then
    if [[ ! -r "${prev_file}" ]]; then
      echo "kcl: no previous context" >&2
      return 1
    fi
    context=$(cat "${prev_file}")
  elif [[ -z "${context}" ]]; then
    context=$(kubectl config get-contexts -o=name \
      | while IFS= read -r c; do
          if [[ "${c}" == "${current}" ]]; then
            printf '* %s\t%s\n' "${c}" "${c}"
          else
            printf '  %s\t%s\n' "${c}" "${c}"
          fi
        done \
      | fzf --height=20 --with-nth=1 --delimiter=$'\t' \
            --preview='kubectl --context {2} get ns' --preview-window=:50% \
      | cut -f2)
    [[ -n "${context}" ]] || return 0
  fi
  kubectl config use-context "${context}" > /dev/null || return
  if [[ -n "${current}" && "${current}" != "${context}" ]]; then
    mkdir -p "$(dirname "${prev_file}")" 2>/dev/null
    printf '%s\n' "${current}" > "${prev_file}"
  fi
  if [[ -n "${target_ns}" ]]; then
    kubectl config set-context --current --namespace "${target_ns}" > /dev/null || return
  fi
  ns=$(kubectl config view --minify -o jsonpath='{.contexts[0].context.namespace}' 2>/dev/null)
  echo "→ ${context} (${ns:-default})"
}
kns() {
  local ns="${1:-}" ctx
  if [[ -z "${ns}" ]]; then
    ns=$(kubectl get ns -o=name | sed 's|^namespace/||' | fzf --height=50% --preview='kubectl get all -n {}' --preview-window=:70%)
    [[ -n "${ns}" ]] || return 0
  fi
  kubectl config set-context --current --namespace "${ns}" > /dev/null || return
  ctx=$(kubectl config current-context 2>/dev/null)
  echo "→ ${ctx} (${ns})"
}
kl() {
  local pod="${1:-}"
  if [[ $# -gt 0 ]]; then
    shift
  fi
  if [[ -z "${pod}" ]]; then
    pod=$(kubectl get po -o=name | fzf --height=50% --preview='kubectl describe {}' --preview-window=:70%)
    [[ -n "${pod}" ]] || return 0
  fi
  kubectl logs -f "${pod}" "$@"
}

# --- --- --- #

# set path
export BASH_SILENCE_DEPRECATION_WARNING=1
export EDITOR=vim
export HOMEBREW_NO_ENV_HINTS=1
export KUBE_EDITOR=nvim
export KUBECONFIG="${HOME}/.kube/config"
export LANG="en_US.UTF-8"
ld_library_path_prepend "/usr/lib/wsl/lib"
path_prepend "${HOME}/.lki/scripts"
path_prepend "${HOME}/.pyenv/bin"
path_prepend "${HOME}/.local/bin"
path_prepend "${HOME}/.temporalio/bin"
export LD_LIBRARY_PATH
export PATH
export PIPENV_VERBOSITY=-1
export UV_SYSTEM_CERTS=true

# ssh aliases
gethost () {
  KEYWORD=${1}
  shift
  if [[ -z "${KEYWORD}" ]]; then
    cat ~/.ssh/*config | grep -e "^Host" | cut -c6- | sort "$@";
  else
    cat ~/.ssh/*config | grep -e "^Host" | cut -c6- | grep --color "${KEYWORD}" "$@";
  fi
}
csh () {
  KEYWORD=${1}
  shift
  HOST=$(gethost "${KEYWORD}" | fzf -1 -0 | cut -d" " -f1)
  if [[ -n "${HOST}" ]]; then
    ssh -t "${HOST}" "$@";
  fi
}

# auto aliases: pre-generated by .githooks/pre-commit
source ~/.lki/scripts/git_aliases.bash

# Select shell-specific hooks; prompt hooks belong only in interactive shells.
_lki_shell=bash
if [ -n "${ZSH_VERSION:-}" ]; then
  _lki_shell=zsh
  . "$HOME/.lki/scripts/startup.zsh"
fi
case $- in
  *i*)
    if checkCMD oh-my-posh; then
      if [ "$_lki_shell" = zsh ]; then
        eval "$(oh-my-posh init zsh --config ~/.lki/.oh-my-posh.json)"
      elif [ "${BASH_VERSINFO[0]:-0}" -gt 4 ] || { [ "${BASH_VERSINFO[0]:-0}" -eq 4 ] && [ "${BASH_VERSINFO[1]:-0}" -ge 2 ]; }; then
        # Keep PROMPT_COMMAND local to this Bash process.
        export -n PROMPT_COMMAND 2>/dev/null || true
        if ! checkCMD _lki_bash_init_posh || ! _lki_bash_init_posh ~/.lki/.oh-my-posh.json; then
          eval "$(oh-my-posh init bash --config ~/.lki/.oh-my-posh.json)"
        fi
      fi
    fi
    if checkCMD direnv; then
      if [ "$_lki_shell" != zsh ] || ! _lki_zsh_init_direnv; then
        eval "$(direnv hook "$_lki_shell")"
      fi
    fi
    ;;
esac

## enable pyenv
if checkCMD pyenv; then
  # Installing Python or new executables can rehash explicitly; opening a shell
  # only needs the existing shims and shell integration.
  if [ "$_lki_shell" = zsh ] && _lki_zsh_init_pyenv; then
    :
  elif [ "$_lki_shell" != bash ] || ! checkCMD _lki_bash_init_pyenv || ! _lki_bash_init_pyenv; then
    eval "$(pyenv init - --no-rehash "$_lki_shell")"
  fi
fi
unset _lki_shell

# Put the global pyenv interpreter ahead of the shims. Each shim call forks a
# chain of pyenv bash scripts, which makes every hook or statusline that runs
# bare `python3` slow. Zsh restores shim selection for project overrides.
# Pure shell: no subprocess, safe under bash, zsh (no NOMATCH) and sh.
_lki_pyenv_bin_first () {
  local root version best dir patch bin rest
  root=${PYENV_ROOT:-$HOME/.pyenv}
  [ -d "$root/versions" ] || return 0
  if [ -n "${PYENV_VERSION:-}" ]; then
    version=${PYENV_VERSION%%[: ]*}
  elif [ -r "$root/version" ]; then
    read -r version rest < "$root/version" || [ -n "$version" ]
  fi
  case $version in ''|system|*/*) return 0 ;; esac
  bin=$root/versions/$version/bin
  if [ ! -x "$bin/python3" ]; then
    # A major.minor prefix such as 3.13: pick the highest numeric patch.
    [ -n "${ZSH_VERSION:-}" ] && setopt local_options null_glob
    best=
    for dir in "$root/versions/$version".*; do
      patch=${dir##*/}
      patch=${patch#"$version".}
      case $patch in ''|*[!0-9]*) continue ;; esac
      [ -x "$dir/bin/python3" ] || continue
      if [ -z "$best" ] || [ "$patch" -gt "$best" ]; then best=$patch; fi
    done
    [ -n "$best" ] || return 0
    bin=$root/versions/$version.$best/bin
  fi
  # Move it to the front, even when a nested login shell put the shims first again.
  rest=":$PATH:"
  while :; do
    case $rest in
      *":$bin:"*) rest=${rest%%":$bin:"*}:${rest#*":$bin:"} ;;
      *) break ;;
    esac
  done
  rest=${rest#:}
  rest=${rest%:}
  PATH=$bin${rest:+:$rest}
  export PATH
  if [ -n "${ZSH_VERSION:-}" ]; then _lki_python_bin=$bin; fi
}
_lki_pyenv_bin_first
unset -f _lki_pyenv_bin_first
if [ -n "${ZSH_VERSION:-}" ]; then
  if [ -n "${VIRTUAL_ENV:-}" ] && [ -d "$VIRTUAL_ENV/bin" ]; then
    _lki_zsh_use_shims
    path=("$VIRTUAL_ENV/bin" "${(@)path:#${(b)VIRTUAL_ENV}/bin}")
  fi
  _lki_zsh_python_directory
  autoload -Uz add-zsh-hook
  add-zsh-hook chpwd _lki_zsh_python_directory
fi

## enable nvm
# Keep NVM_DIR out of the Homebrew formula dir: it is a symlink into
# Cellar/nvm/<version>, so `brew upgrade nvm` takes every installed node with it.
if [ -n "${XDG_CONFIG_HOME:-}" ]; then
  export NVM_DIR="${XDG_CONFIG_HOME}/nvm"
else
  export NVM_DIR="${HOME}/.nvm"
fi
# An install killed mid-download leaves an ownerless lock dir under
# $NVM_DIR/.cache/locks. nvm records no owner in it, so it cannot tell the
# holder died; while this is 0 it never reclaims one and every later shell
# blocks for the full 600s timeout.
export NVM_INSTALL_LOCK_STALE=10
if [ -n "${BASH_VERSION:-}" ] && checkCMD _lki_bash_init_nvm && _lki_bash_init_nvm; then
  :
elif [ -n "${ZSH_VERSION:-}" ] && _lki_zsh_init_nvm; then
  :
elif [ -s /opt/homebrew/opt/nvm/nvm.sh ]; then
  \. /opt/homebrew/opt/nvm/nvm.sh
elif [ -s "$NVM_DIR/nvm.sh" ]; then
  \. "$NVM_DIR/nvm.sh"
fi

## auto-switch node version on cd
_lki_find_nvmrc() {
  local dir=$1
  case $dir in /*) ;; *) return 1 ;; esac
  while [ -n "$dir" ]; do
    if [ -f "${dir%/}/.nvmrc" ]; then
      _lki_rc=${dir%/}/.nvmrc
      return 0
    fi
    [ "$dir" != / ] || break
    dir=${dir%/*}
    dir=${dir:-/}
  done
  return 1
}
_nvm_auto_use() {
  local _lki_rc nvmrc_path
  if _lki_find_nvmrc "$PWD"; then nvmrc_path=$_lki_rc; fi
  if [ -n "$nvmrc_path" ]; then
    local nvmrc_node_version
    nvmrc_node_version=$(nvm version "$(cat "$nvmrc_path")")
    if [ "$nvmrc_node_version" = "N/A" ]; then
      # Never install from here. This runs on every shell start and every cd, so
      # one slow download stalls every new terminal until it finishes.
      printf 'nvm: %s wants node %s, which is not installed — run `nvm install`\n' \
        "${nvmrc_path}" "$(cat "${nvmrc_path}")" >&2
    elif [ "$nvmrc_node_version" != "$(nvm version)" ]; then
      nvm use
    fi
  elif _lki_find_nvmrc "${OLDPWD:-}" && [ "$(nvm version)" != "$(nvm version default)" ]; then
    nvm use default
  fi
}
if checkCMD nvm; then
  _nvm_auto_use
  cd() { builtin cd "$@" && { type _nvm_auto_use >/dev/null 2>&1 && _nvm_auto_use || true; }; }
fi

# --- WSL2 Proxy Auto Config ---
if [ -r /proc/version ] &&
    grep -qi microsoft /proc/version 2>/dev/null; then
  WSL_HOST=$(ip route | awk '/default/ {print $3}')
  WSL_PROXY_PORT=3067
  WSL_PROXY_UP=0

  if [[ -n "${WSL_HOST}" ]]; then
    if checkCMD timeout; then
      timeout 0.2 bash -c ">/dev/tcp/${WSL_HOST}/${WSL_PROXY_PORT}" 2>/dev/null && WSL_PROXY_UP=1
    else
      nc -z -w1 "${WSL_HOST}" "${WSL_PROXY_PORT}" 2>/dev/null && WSL_PROXY_UP=1
    fi
  fi

  if [[ "${WSL_PROXY_UP}" -eq 1 ]]; then
    export HTTP_PROXY="http://${WSL_HOST}:${WSL_PROXY_PORT}"
    export HTTPS_PROXY="http://${WSL_HOST}:${WSL_PROXY_PORT}"
    export ALL_PROXY="socks5://${WSL_HOST}:${WSL_PROXY_PORT}"
    export NO_PROXY=localhost,127.0.0.1
    export WSL_PROXY_ENABLED=1
  else
    unset HTTP_PROXY HTTPS_PROXY ALL_PROXY
    export WSL_PROXY_ENABLED=0
  fi
fi
[ -f "$HOME/.cargo/env" ] && . "$HOME/.cargo/env"

[ -f ~/.config/ghnoise/ghnoise.sh ] && source ~/.config/ghnoise/ghnoise.sh  # gh notification de-noiser

# Machine-local overrides, kept out of this public repo.
[ -f ~/.profile.local ] && source ~/.profile.local || true
