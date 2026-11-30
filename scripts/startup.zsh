# Keep unsupported installations on their own startup paths.
_lki_zsh_init_pyenv() {
  local exe=${commands[pyenv]} root=${PYENV_ROOT:-$HOME/.pyenv}
  [[ ${exe:A} == */pyenv/2.8.15/libexec/pyenv && -d $root/shims &&
     $PATH != *::* && $PATH != :* && $PATH != *: ]] || return 1
  local completion=${exe:A:h:h}/completions/pyenv.zsh
  [[ -r $completion ]] || return 1
  path=("$root/shims" "${(@)path:#${(b)root}/shims}")
  export PATH PYENV_SHELL=zsh
  source "$completion"
  # Discover plugin-provided sh-* commands on demand.
  pyenv() {
    local init
    init=$(command pyenv init - --no-push-path --no-rehash zsh) || return
    unfunction pyenv
    eval "$init"
    functions -c pyenv _lki_pyenv_dispatch
    pyenv() {
      case $1 in
        shell|local|global) (( $# < 2 )) || _lki_zsh_use_shims ;;
        activate|deactivate) _lki_zsh_use_shims ;;
      esac
      _lki_pyenv_dispatch "$@"
    }
    pyenv "$@"
  }
}

_lki_zsh_activate_node() {
  emulate -L zsh
  setopt extendedglob
  local node=${commands[node]} version target project=$PWD file
  local -a matches
  [[ $NVM_DIR != *:* && $NVM_DIR != *$'\n'* &&
     -z ${NVM_ONLY:-}${PREFIX:-} && ${NVM_SYMLINK_CURRENT:-} != true &&
     -z ${(M)parameters[(I)(#i)npm_config_prefix]} ]] || return 1
  if [[ $node == "$NVM_DIR"/versions/node/v<->.<->.<->/bin/node && ! -L $node ]]; then
    version=${node:h:h}
  else
    [[ $node != "$NVM_DIR"/* && -r $NVM_DIR/alias/default ]] || return 1
    target=$(<"$NVM_DIR/alias/default")
    [[ $target == (v|)<->(|.<->)(|.<->) && ! -e $NVM_DIR/alias/$target ]] || return 1
    matches=("$NVM_DIR"/versions/node/v${target#v}(|.*)/bin/node(N))
    (( $#matches == 1 )) || return 1
    node=$matches[1]
    [[ $node == */v<->.<->.<->/bin/node && -x $node && ! -L $node ]] || return 1
    version=${node:h:h}
  fi
  while [[ $project != / && ! -f $project/package.json && ! -d $project/node_modules ]]; do
    project=${project:h}
  done
  for file in "$version/lib/node_modules/npm/npmrc" "$version/etc/npmrc" "$HOME/.npmrc" "$project/.npmrc"; do
    nvm_npmrc_bad_news_bears "$file" && return 1
  done
  # Let nvm rewrite an existing path when it contains a different version.
  local paths suffix wanted before
  for suffix in /bin /share/man; do
    if [[ $suffix == /bin ]]; then paths=$PATH
    elif (( $+commands[manpath] )); then paths=${MANPATH-}
    else continue
    fi
    wanted=$version$suffix
    if [[ $paths != *"$NVM_DIR/"* ]]; then
      paths=$wanted${paths:+:$paths}
    else
      before=${paths%%"$NVM_DIR/"*}
      [[ ${paths#"$before"} == "$wanted"(|:*) ]] || return 1
      if [[ :$before == *:(/usr/local|/usr|)$suffix:* ]]; then paths=$wanted:$paths; fi
    fi
    if [[ $suffix == /bin ]]; then
      local new_path=$paths
    else
      [[ :$paths: == *::* ]] || paths+=:
      export MANPATH=$paths
    fi
  done
  export PATH=$new_path NVM_BIN=$version/bin NVM_INC=$version/include/node
  nvm_hash_reset
}

# Compile only the installed source. Run its top-level initialization anew in
# every shell, including the export and registration of all nvm functions.
_lki_zsh_nvm_code() {
  local script=${1:A} root=$HOME/.lki/.startup-cache dir tmp
  local -A info
  zmodload -F zsh/stat b:zstat && zstat -H info "$script" || return 1
  dir=$root/$ZSH_VERSION-$info[device]-$info[inode]-$info[mtime]-$info[size]
  if [[ ! -d $root ]]; then
    (umask 077; mkdir -p "$root") || return 1
  fi
  [[ ! -L $root && -O $root ]] && zstat -H info "$root" &&
    (( (info[mode] & 8#77) == 0 )) || return 1
  if [[ ! -r $dir/nvm.sh.zwc ]]; then
    (umask 077; mkdir -p "$dir") || return 1
    tmp=$(mktemp -d "$dir/build.XXXXXXXX") || return 1
    if zcompile -UR "$tmp/nvm.sh.zwc" "$script"; then
      mv -f "$tmp/nvm.sh.zwc" "$dir/nvm.sh.zwc"
    fi
    command rm -f "$tmp/nvm.sh.zwc"
    rmdir "$tmp"
  fi
  [[ -r $dir/nvm.sh.zwc ]] || return 1
  REPLY=$dir/nvm.sh
}

_lki_zsh_init_nvm() {
  local script=$NVM_DIR/nvm.sh
  [[ ${script:A} == */nvm/0.41.0/libexec/nvm.sh && -x $NVM_DIR/nvm-exec &&
     $script -ef /opt/homebrew/opt/nvm/libexec/nvm.sh ]] || return 1
  local REPLY
  if _lki_zsh_nvm_code "$script"; then script=$REPLY; fi
  source "$script" --no-use || return 1
  _lki_zsh_activate_node || nvm_auto use
  return 0
}

# Hand interpreter selection back to pyenv when the shell uses an override.
_lki_zsh_use_shims() {
  [[ -n ${_lki_python_bin:-} ]] || return 0
  path=("${(@)path:#${(b)_lki_python_bin}}")
  unset _lki_python_bin
}

_lki_zsh_python_directory() {
  [[ -n ${_lki_python_bin:-} ]] || return 0
  local dir=${PYENV_DIR:-$PWD}
  dir=${dir:a}
  while [[ -n $dir ]]; do
    if [[ -e $dir/.python-version ]]; then
      _lki_zsh_use_shims
      break
    fi
    dir=${dir%/*}
  done
}

# Install the real hook before the first prompt or directory change.
_lki_zsh_init_direnv() {
  local exe=${commands[direnv]}
  [[ ${exe:A} == */direnv/2.38.2/bin/direnv ]] || return 1
  _lki_direnv_exe=$exe
  _direnv_hook() {
    local hook
    hook=$("$_lki_direnv_exe" hook zsh) || return
    unfunction _direnv_hook
    eval "$hook"
    _direnv_hook
  }
  typeset -ga precmd_functions chpwd_functions
  (( ${precmd_functions[(I)_direnv_hook]} )) || precmd_functions=(_direnv_hook $precmd_functions)
  (( ${chpwd_functions[(I)_direnv_hook]} )) || chpwd_functions=(_direnv_hook $chpwd_functions)
  return 0
}
