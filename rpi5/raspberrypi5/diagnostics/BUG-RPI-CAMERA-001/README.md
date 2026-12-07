# Diagnostics temporaires BUG-RPI-CAMERA-001

[Rapport d’investigation](../../../../docs/BUG-RPI-CAMERA-001_INVESTIGATION.md)

Les scripts et traces concernent le Raspberry Pi du 1er décembre 2026. Le sous-dossier `logs/` est ignoré par Git. Il contient les copies des journaux collectés et les sorties locales, en particulier le CSV de l’opérateur. Les originaux restent à leur emplacement sur le banc.

| Trace | Contenu |
|---|---|
| `host-initial.log`, `host-camera-formats.log`, `runtime-inventory.log` | Matériel, versions, USB, V4L2, service de lancement, threads et descripteurs du PID 1649. |
| `kernel-boot.log`, `kernel-incident-monotonic.log`, `journal-incident-window.log` | Journal noyau du boot, fenêtres UVC et V2 et autres messages pertinents de la session. |
| `status-incident.csv`, `autostart.log`, `app-journal-pid1649.log` | Copies du CSV opérateur et de la sortie du lanceur. Le journal système du PID est vide. |
| `live-state.log`, `live-state-repeat.log`, `live-python-frames.log` | État lu en mémoire et piles Python échantillonnées après l’incident. |
| `live-process.csv`, `storage-media.log`, `summary-incident.log` | Échantillonnage sur 180 s, métadonnées MP4 et synthèse des mesures passives. |
| `sim-*.log`, `summary-simulations.log` | Matrice Qt/Python et V2, y compris les tentatives arrêtées et les émissions d’erreurs. |
| `replay-*.log`, `x265-*.log` | Encodages indépendants sur images synthétiques, avec la sortie du garde. |
| `pytest-selected.log` | Exécution des 97 tests existants ciblant V2, transport et timelapse. |

## Refaire les mesures passives

Depuis la racine du dépôt, relever le PID dans la commande du lanceur.

```bash
diag=rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001
ps -eo pid,etimes,args | rg '[/]scripts/run_microplaite_ui.py'
pid=1649  # Remplacer par le PID confirmé.
python3 -B "$diag/sample_process.py" "$pid" --samples 181
lsusb -t
v4l2-ctl --list-devices
v4l2-ctl -d /dev/video0 --list-formats-ext
vcgencmd get_throttled
journalctl -k -b -o short-iso
```

`read_live_state.c` lit un processus Microplaite de même utilisateur avec les en-têtes CPython 3.13 correspondant à l’interpréteur aarch64. La commande suivante suppose un ELF `EXEC` non relogeable. La lecture se fait via `/proc/PID/mem` ouvert en lecture seule, sans ptrace ni suspension du PID. Le contenu peut changer pendant la lecture. Une pile partielle appelle un nouvel échantillon. L’option `--frames-only` limite la sortie aux noms de frames.

```bash
scratch=$(mktemp -d /tmp/microplaite-camera-state.XXXXXX)
readelf -h "/proc/$pid/exe"
runtime=$(nm -D "/proc/$pid/exe" | awk '$NF=="_PyRuntime"{print $1}')
cc -std=c17 -Wall -Wextra -Wno-unused-parameter $(python3-config --includes) \
  "$diag/read_live_state.c" -o "$scratch/read_live_state"
"$scratch/read_live_state" "$pid" "$runtime"
```

Le calcul des fenêtres de télémétrie est ancré sur les deux événements monotones de cet incident. `--video` est facultatif. Il extrait des paramètres du préfixe x265 et compte les débuts de trames dans le MP4 mono-vidéo du banc.

```bash
python3 -B "$diag/summarize.py" \
  --status "$diag/logs/status-incident.csv" \
  --process "$diag/logs/live-process.csv"
python3 -B "$diag/summarize.py" --simulations "$diag/logs"
```

## Rejouer les essais isolés

`exercise.py` utilise le Python du projet, un PTY local, des images générées et un répertoire temporaire. Les fonctions de l’application restent celles du checkout. Le script substitue la source d’images et la carte distante. Les cas `video` et `video-small` utilisent le recorder Qt natif avec son codec par défaut. `video-h264` choisit le codec H.264 pour la comparaison. Les compteurs de threads et FD dans les JSON sont mesurés avant et après le cas, juste avant le nettoyage final du processus.

```bash
python_bin=rpi5/raspberrypi5/.venv/bin/python
timeout --kill-after=2s 35s nice -n 10 "$python_bin" -B "$diag/exercise.py" baseline --seconds 8
timeout --kill-after=2s 35s nice -n 10 "$python_bin" -B "$diag/exercise.py" preview --pid-status --seconds 8
timeout --kill-after=2s 35s nice -n 10 "$python_bin" -B "$diag/exercise.py" stall --pid-status
timeout --kill-after=2s 35s nice -n 10 "$python_bin" -B "$diag/exercise.py" status-only --pid-status
timeout --kill-after=2s 35s nice -n 10 "$python_bin" -B "$diag/exercise.py" lost --pid-status
python3 -B "$diag/guarded_run.py" --rss-mib 300 --reserve-mib 650 --seconds 24 -- \
  nice -n 10 env MALLOC_ARENA_MAX=4 prlimit --as=3221225472 -- \
  "$python_bin" -B "$diag/exercise.py" video-h264 --pid-status --seconds 3
```

Adapter le cas pour les autres essais du rapport. Les valeurs gardées de 300 Mio RSS et 650 Mio disponibles étaient les limites de la comparaison sur ce Pi. Le garde échantillonne la RSS du processus enfant, interrompt son groupe en cas de dépassement et renvoie le code 124. Une courte pointe peut dépasser la limite avant le relevé suivant. `prlimit` ajoute une limite d’espace virtuel. Pour l’encodage indépendant, les traces `replay-*.log` sont issues d’une source FFmpeg `testsrc2`, de 35 images, avec la sortie `-f null -`.

Les cycles USB physiques, la capture caméra indépendante en flux réel, les actionneurs et l’endurance 48 h restent des essais de banc.
