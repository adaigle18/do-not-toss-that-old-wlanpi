#!/bin/bash
# =============================================================================
#  health-check.sh — One-line health summary of a sensor, from the laptop.
#  Read-only: runs a few commands over SSH, changes nothing on the sensor.
#
#  Usage:   scripts/health-check.sh [ssh-host]        (default: neo2)
#  Env:     HC_TIMEOUT=8   SSH connect timeout, seconds
#  Output:  name | tailscale-ip | orb | uptime | temp | RAM available | disk free
#  Exit:    0 all good · 1 reachable but Orb not active · 2 unreachable
#  Works with macOS bash 3.2.
# =============================================================================
set -u

HOST="${1:-neo2}"
TIMEOUT="${HC_TIMEOUT:-8}"

# Everything below runs on the sensor and prints one '|'-separated record.
REMOTE='
name=$(hostname)
ts=$(tailscale ip -4 2>/dev/null | head -n1); [ -n "$ts" ] || ts="-"
orb=$(systemctl is-active orb 2>/dev/null); [ -n "$orb" ] || orb="unknown"
up=$(awk "{s=int(\$1); d=int(s/86400); h=int(s%86400/3600); m=int(s%3600/60);
           if (d) printf \"%dd%02dh%02dm\", d, h, m; else printf \"%dh%02dm\", h, m}" /proc/uptime)
temp="-"
for z in /sys/class/thermal/thermal_zone*; do
  [ "$(cat $z/type 2>/dev/null)" = "cpu-thermal" ] && { temp=$(( $(cat $z/temp) / 1000 )); break; }
done
[ "$temp" = "-" ] && [ -r /sys/class/thermal/thermal_zone0/temp ] && temp=$(( $(cat /sys/class/thermal/thermal_zone0/temp) / 1000 ))
ram=$(awk "/^MemTotal/{t=\$2} /^MemAvailable/{a=\$2} END{printf \"%d/%d\", a/1024, t/1024}" /proc/meminfo)
disk=$(df -h / | awk "NR==2{print \$4}")
echo "$name|$ts|$orb|$up|$temp|$ram|$disk"
'

if [ -t 1 ]; then G=$'\e[32m'; R=$'\e[31m'; Y=$'\e[33m'; N=$'\e[0m'; else G=""; R=""; Y=""; N=""; fi

out=$(ssh -o BatchMode=yes -o ConnectTimeout="$TIMEOUT" -o ServerAliveInterval=5 \
          -o ServerAliveCountMax=2 "$HOST" "$REMOTE" 2>/dev/null)
rc=$?

if [ $rc -ne 0 ] || [ -z "$out" ]; then
  # Unreachable: show what we know locally (the address the SSH alias points to).
  addr=$(ssh -G "$HOST" 2>/dev/null | awk '/^hostname /{print $2}')
  printf '%s | %s | %sUNREACHABLE%s (ssh exit %d, timeout %ss)\n' \
         "$HOST" "${addr:--}" "$R" "$N" "$rc" "$TIMEOUT"
  exit 2
fi

IFS='|' read -r name ts orb up temp ram disk <<EOF
$out
EOF

if [ "$orb" = "active" ]; then orbtxt="${G}orb active${N}"; code=0
else orbtxt="${R}orb ${orb}${N}"; code=1; fi

temptxt="${temp}°C"
case "$temp" in ''|-|*[!0-9]*) temptxt="temp ?";; *) [ "$temp" -ge 70 ] && temptxt="${Y}${temp}°C${N}";; esac

printf '%s | %s | %s | up %s | %s | RAM %s MiB free | disk %s free\n' \
       "$name" "$ts" "$orbtxt" "$up" "$temptxt" "$ram" "$disk"
exit $code
