#!/data/data/com.termux/files/usr/bin/bash
# Aukro strážca – beží na telefóne v Termuxe každých 15 minút
cd ~/aukro-strazca || exit 1
source ~/.aukro_env
termux-wake-lock 2>/dev/null
while true; do
  echo "=== $(date '+%d.%m. %H:%M') ===" >> log.txt
  python aukro_strazca.py >> log.txt 2>&1
  tail -n 300 log.txt > log.tmp && mv log.tmp log.txt
  sleep 900
done
