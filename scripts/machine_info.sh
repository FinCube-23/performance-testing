#!/usr/bin/env bash
# Snapshot of the machine, Docker VM and software versions for one run.
# Usage: scripts/machine_info.sh <out_dir>
# Serial numbers, hardware UUIDs and hostnames are left out on purpose:
# these files are published on Zenodo.
set -uo pipefail
OUT="${1:?usage: machine_info.sh <out_dir>}"
mkdir -p "$OUT"
TXT="$OUT/machine_info.txt"
: > "$TXT"

section() { printf '\n===== %s =====\n' "$1" >> "$TXT"; }
run() { section "$*"; "$@" >> "$TXT" 2>&1 || echo "(unavailable)" >> "$TXT"; }

section "captured_at_utc"; date -u +%Y-%m-%dT%H:%M:%SZ >> "$TXT"
OS="$(uname -s)"
run uname -srm

if [[ "$OS" == "Darwin" ]]; then
  run sw_vers
  section "cpu and memory (sysctl)"
  for k in machdep.cpu.brand_string hw.model hw.ncpu hw.physicalcpu hw.logicalcpu \
           hw.perflevel0.name hw.perflevel0.physicalcpu hw.perflevel1.name hw.perflevel1.physicalcpu \
           hw.memsize hw.cachelinesize hw.l2cachesize; do
    printf '%s: %s\n' "$k" "$(sysctl -n "$k" 2>/dev/null || echo n/a)" >> "$TXT"
  done
  section "system_profiler SPHardwareDataType (identifiers removed)"
  system_profiler SPHardwareDataType 2>/dev/null \
    | grep -v -i -E 'serial|uuid|udid|provisioning|activation' >> "$TXT" || true
  run pmset -g batt          # on AC power or battery
  section "low power mode"; pmset -g 2>/dev/null | grep -i -E 'lowpowermode|powermode' >> "$TXT" || echo n/a >> "$TXT"
  run pmset -g therm         # thermal / CPU speed limit at start
  run sysctl -n vm.swapusage
else
  run lscpu
  run free -b
  section "os-release"; cat /etc/os-release >> "$TXT" 2>/dev/null || true
  section "cpu governor"; cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor >> "$TXT" 2>/dev/null || echo n/a >> "$TXT"
fi
run uptime

if command -v docker >/dev/null 2>&1; then
  run docker version --format 'client={{.Client.Version}} server={{.Server.Version}} os/arch={{.Server.Os}}/{{.Server.Arch}}'
  run docker info --format 'NCPU={{.NCPU}} MemTotal={{.MemTotal}} OS={{.OperatingSystem}} Kernel={{.KernelVersion}} Arch={{.Architecture}} CgroupVersion={{.CgroupVersion}}'
  run docker context show
  section "running containers: image, digest, platform, cpu/memory limits"
  for c in $(docker ps --format '{{.Names}}' 2>/dev/null); do
    img="$(docker inspect -f '{{.Config.Image}}' "$c" 2>/dev/null)"
    digest="$(docker image inspect -f '{{join .RepoDigests ","}}' "$img" 2>/dev/null)"
    arch="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$img" 2>/dev/null)"
    lim="$(docker inspect -f 'NanoCpus={{.HostConfig.NanoCpus}} CpuQuota={{.HostConfig.CpuQuota}} Memory={{.HostConfig.Memory}}' "$c" 2>/dev/null)"
    printf '%s | %s | %s | %s | %s\n' "$c" "$img" "${digest:-local-build}" "$arch" "$lim" >> "$TXT"
  done
fi

section "tool versions"
for t in "k6 version" "python3 --version" "node --version" "psql --version" "macmon --version"; do
  printf '%s: %s\n' "$t" "$($t 2>/dev/null | head -1 || true)" >> "$TXT"
done

section "git commits"
for d in "${PERF_DIR:-.}" "${FINCUBE_DIR:-}"; do
  [[ -n "$d" && -d "$d/.git" ]] || continue
  printf '%s: %s dirty=%s tag=%s\n' "$(basename "$(cd "$d" && pwd)")" \
    "$(git -C "$d" rev-parse HEAD)" \
    "$([[ -z "$(git -C "$d" status --porcelain)" ]] && echo no || echo yes)" \
    "$(git -C "$d" describe --tags --always 2>/dev/null)" >> "$TXT"
done
echo "$TXT"
