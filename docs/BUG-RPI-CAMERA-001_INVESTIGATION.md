# BUG-RPI-CAMERA-001 — Investigation du freeze caméra

Incident du 1er décembre 2026 · P0 · Raspberry Pi 5 `sirrispi` · Heures locales CET (UTC+01:00)

## 1. Synthèse exécutive

**Le gel persistant de l’image est expliqué.** À 07:28:47, Linux perd l’Arducam USB alors qu’un enregistrement est en cours. Qt ferme le flux V4L2. L’application garde pourtant le mode `live`, la dernière image et l’enregistreur. Le périphérique réapparaît vers 07:28:49 et la capture reste arrêtée. À 10:30, le MP4 est encore ouvert, les threads de l’encodeur sont toujours présents et le fichier est illisible par `ffprobe` faute d’index de fin. [Noyau](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/kernel-incident-monotonic.log) · [État du processus](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/live-state.log) · [Fichier MP4](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/storage-media.log)

**La vidéo charge fortement le Pi avant et après la perte du flux.** Le fichier identifie l’encodage logiciel x265 en 4:4:4 12 bits à **4 032 × 3 040 et 10 i/s**. Il contient 79 trames HEVC complètes. Le pic RSS du processus atteint **7,29 Gio** depuis son démarrage et le processus conserve environ **5,33 Gio résidents et 1,78 Gio en swap** au relevé. L’interface recopie et redimensionne encore la dernière image à chaque rafraîchissement. En reproduisant ce rendu seul avec une image 4 032 × 3 040, le CPU passe de **9 % à 133 % d’un cœur**. La part exacte de chaque allocation native dans le pic mémoire reste à mesurer. [Mesures](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/summary-incident.log) · [Essai rendu](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/sim-T13-latched.log)

**Le `LOST` ESP32 est une perte de session côté Raspberry, détectée plus tard.** Le CSV relancé par l’opérateur contient des statuts `ACTIVE` pendant la déconnexion caméra et jusqu’à 09:57:24, soit environ 2 h 29 après. Ensuite, le processus conserve un `V2TimeoutError` sur `STATUS` ID 358087. `V2Session` est `LOST`, le thread heartbeat a disparu et `/dev/ttyUSB0` reste ouvert. Le motif exact de l’exception heartbeat et la cause du délai série sur le banc restent indéterminés. La déconnexion UVC de 07:28 et le délai série observé après 09:57 sont deux événements distincts. [Télémétrie](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/summary-incident.log) · [Session V2](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/live-state.log)

## 2. Description et chronologie

L’opérateur signale une nuit stable sous régulation thermique, puis un gel de l’interface et un état `LOST` pendant une période de manipulation de la caméra. Il a précisé avoir relancé la journalisation. Le démarrage du CSV est donc une action opérateur. Les lignes du CSV datent les échanges effectivement traités par l’application. Le premier instant du gel perçu et le moment d’une éventuelle intervention sur le câble restent inconnus.

| Heure CET | Fait observé |
|---|---|
| 07:22:56 | Création du MP4 sur la clé Kingston. Qt/FFmpeg tente `hevc_vulkan`, échoue à initialiser l’encodeur matériel et ouvre x265. |
| 07:23:37 | `cp210x ttyUSB0: failed set request 0x12 status: -110`. Il s’agit d’un délai dépassé sur une demande USB de purge CP210x. Des statuts V2 valides sont présents ensuite. |
| 07:23:44 | Première ligne du CSV disponible. L’ESP32 annonce `ACTIVE`, avec chauffage en `IDLE` sur les premières lignes. Il passe ensuite en `PID`. |
| 07:28:47 | Déconnexion de l’Arducam au port `1-1` et perte d’une URB vidéo `-19`. Les réénumérations suivantes remontent `-71` et le noyau relance l’alimentation du port. |
| 07:28:49–51 | L’Arducam est à nouveau énumérée comme périphérique USB 006. Des échanges de contrôle UVC et la négociation du flux échouent encore. Le CSV contient des statuts `ACTIVE` de part et d’autre. |
| 07:29:16 | Dernière date d’écriture du MP4, à la résolution de l’horodatage VFAT. `ffprobe` signale `moov atom not found`. |
| 09:57:18–24 | Deux retards de réception/traitement de `STATUS` dépassent 1,5 s. Le dernier statut est encore `ACTIVE`, `RUNNING`, âge heartbeat 490 ms. |
| 10:24–10:30 | PID 1649 vivant avec MP4 et tty ouverts, aucun FD caméra. Mesures passives sur 180 s. Lecture de l’état Python, `V2Session.LOST`, heartbeat terminé et échec `STATUS` conservé. |
| 10:38 | Des échantillons de pile du PID 1649 montrent les appels Qt de rendu dans `_poll_serial`, dont l’aperçu caméra. |

[Journal de démarrage](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/autostart.log) · [Chronologie noyau](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/kernel-incident-monotonic.log) · [Interprétation des erreurs USB](https://www.kernel.org/doc/html/latest/driver-api/usb/error-codes.html) · [Codes CP210x Linux](https://github.com/torvalds/linux/blob/v6.12/drivers/usb/serial/cp210x.c)

## 3. Architecture réellement implémentée

- Le terminal d’investigation s’exécutait sur le Pi du banc. Le PID 1649 vient de l’entrée de session `~/.config/autostart/microplaite-control.desktop`. Le lanceur redirige stdout et stderr vers `~/MicroplaiteData/logs/autostart.log`. Le journal du PID est vide. PipeWire et WirePlumber sont des services de session distincts et apparaissent dans le journal lors de la réénumération caméra. [Inventaire](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/runtime-inventory.log) · [Lanceur](../rpi5/raspberrypi5/scripts/launch_microplaite_ui.sh#L23)
- Le lanceur crée `QApplication`, prend un verrou d’instance et ouvre la session V2 avant d’afficher `MainWindow`. La pile est `MainWindow → AppController → V2UiClient → V2Session / V2Client → SerialV2Transport → pyserial`. Le port effectivement ouvert est le CP210x `/dev/ttyUSB0` à 115200 bauds. `/dev/serial0` est le port de repli dans la configuration. [Entrée GUI](../rpi5/raspberrypi5/src/microplaite_ui/main.py#L21) · [Sélection du port](../rpi5/raspberrypi5/src/microplaite_ui/config.py#L47) · [Descripteurs](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/host-initial.log)
- `MainWindow` possède tout le cycle caméra. Prévisualisation, photos et timelapse essaient d’abord Picamera2/libcamera, puis Qt Multimedia. L’enregistrement MP4 sélectionne directement `QCamera` et `QMediaRecorder`. Le Pi utilise Python 3.13.5, Qt 6.8.2, FFmpeg 7.1.3, Picamera2 0.3.34 et pyserial 3.5. Le backend actif à l’incident est Qt FFmpeg/V4L2. [Sélection du backend](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L1574) · [Formats et versions](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/host-camera-formats.log)

## 4. Cartographie des threads et processus

| Exécution | Travail et dépendances |
|---|---|
| Thread principal Qt / Python | Widgets, pages, appels synchrones `QCamera.start/stop`, `QMediaRecorder.record/stop`, démarrage/arrêt Picamera2, premier `capture_array` puis timer de 250 ms, mise à l’échelle des images. Le timer de 200 ms appelle également `poll_serial` et `_render`. |
| Backend Qt/V4L2 | Le `QSocketNotifier` de V4L2 appelle `readFrame` dans le contexte du backend de la caméra. Le code instancie la caméra et le sink sur le thread GUI, sans déplacement vers un worker Qt. `videoFrameChanged` mène à `_show_camera_frame`. |
| `VideoEncoder`, threads x265 et `Muxer` | Sous le même PID que Qt. 19 threads nommés `VideoEncoder` et un `Muxer` observés, principalement en attente au relevé. Qt lance un thread de finalisation quand l’enregistrement est arrêté. |
| `MicroplaiteV2Heartbeat` | Thread Python dédié. Il attend 500 ms après chaque échange et envoie un heartbeat V2. Une exception V2 ou de transport place la session en `LOST` et termine ce thread. |
| `MicroplaiteV2Status` | Un thread ponctuel par requête `STATUS`, avec au plus une requête en cours et un résultat ou une exception stockée. Une itération Qt consomme le résultat et programme le suivant. |
| `MicroplaiteTestCapture`, `MicroplaiteTimelapse` | Job photo ponctuel et worker timelapse. Ils appellent `_save_camera_image`, parfois sur le même objet Picamera2 que le timer GUI, sous le verrou de capture. |
| Autres | Qt DBus, XCB et quatre threads de pool Qt observés. Automatisation pompe et recettes utilisent leurs propres mécanismes de travail. Côté ESP32, PID et supervision s’exécutent dans le firmware. |

[Implémentation GUI](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L246) · [Backend V4L2 6.8.2](https://raw.githubusercontent.com/qt/qtmultimedia/v6.8.2/src/plugins/multimedia/ffmpeg/qv4l2camera.cpp) · [Finalisation FFmpeg Qt](https://raw.githubusercontent.com/qt/qtmultimedia/v6.8.2/src/plugins/multimedia/ffmpeg/recordingengine/qffmpegrecordingengine.cpp) · [Threads du banc](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/host-initial.log)

## 5. Interactions caméra, GUI et ESP32

```text
Arducam UVC → QCamera / V4L2 → QVideoSink → image et aperçu Qt
                            └→ VideoEncoder / x265 → Muxer → MP4 USB

Picamera2 → capture_array → cache image et affichage Qt
                          ↑ capture photo et timelapse sous verrou

QTimer GUI 200 ms → AppController.poll_serial → résultat STATUS → rendu et CSV
                                  └→ lancement du worker STATUS
Worker STATUS et thread HEARTBEAT → même verrou V2Client → CP210x → ESP32
```

Le délai de lecture corrélée V2 est de 1 s une fois la requête écrite. Le verrou couvre l’écriture, `flush()` et la lecture. Le temps d’attente du verrou et du `flush()` se rajoute à ce délai. Le heartbeat reste indépendant de la boucle Qt et partage le processus, le GIL Python, la mémoire et le transport. Le timer Qt conditionne le polling `STATUS`, l’écriture CSV et l’affichage du dernier état. [Échange V2](../rpi5/raspberrypi5/src/microplaite_ui/esp32/v2_client.py#L252) · [Transport](../rpi5/raspberrypi5/src/microplaite_ui/esp32/v2_serial_transport.py#L37) · [Timer](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L295)

Le firmware V2 dans la référence Git `origin/software-v2/neopixel-auto-off-001` (`dae5509`) expire la session lorsque l’âge du heartbeat dépasse 3 000 ms. Il révoque la session puis arrête chauffage, NeoPixel et pompe si les actionneurs sont actifs. La fonction est appelée par `App::loop`. Le checkout Raspberry contient une autre version du firmware. La référence V2 et la forme des messages du banc renseignent le comportement attendu, tandis que le binaire flashé et les sorties physiques après 09:57 restent à vérifier.

## 6. Analyse statique et historique

**Ouverture et paramètres.** `_start_qt_camera` sélectionne le premier périphérique et `_best_camera_format` choisit préférentiellement le plus grand format proche de 4:3. L’Arducam offre MJPG 4 032 × 3 040 à 10 i/s. La résolution et la cadence passent au recorder, qui reçoit seulement le conteneur MPEG4. Qt 6.8.2 privilégie H.265 dans sa liste de codecs. Le journal et le MP4 confirment le résultat réel sur ce Pi. Le zoom de l’interface est un recadrage logiciel qui recalcule et redimensionne une image. Il n’ouvre aucun nouveau flux. [Sélection caméra](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L1639) · [Format](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L3211) · [Codec par défaut Qt](https://raw.githubusercontent.com/qt/qtmultimedia/v6.8.2/src/multimedia/qmediaformat.cpp)

**Erreur et arrêt.** Dans Qt 6.8.2, `QV4L2Camera::readFrame()` ferme le flux et le FD sur `ENODEV`. Cette branche d’erreur ne fait pas la transition `setActive(false)` qui signale la fin de flux et le changement d’état. Côté Python, `errorOccurred` écrit seulement « Camera error » dans les aperçus. Aucune surveillance d’âge de trame ni transition sur changement de périphériques ne reconstruit la session. `_camera_active()` teste les objets Python. Le rendu peut donc afficher `Live` ou `Recording` avec un objet sans flux. L’arrêt explicite demande `recorder.stop()`, détache le recorder, arrête la caméra et efface les références, mais laisse les objets `QMediaRecorder(self)` enfants du widget. [Lecture V4L2](https://github.com/qt/qtmultimedia/blob/v6.8.2/src/plugins/multimedia/ffmpeg/qv4l2camera.cpp#L336) · [Récupération applicative](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L1657) · [Arrêt vidéo](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L1970)

**Rendu et files.** `_show_camera_frame` convertit et recopie l’image, puis peint les aperçus. Le rendu 200 ms appelle aussi `_render_camera`. Celui-ci rend le tableau de bord deux fois via `_render_preview_badges` et `_paint_camera_image`. Plusieurs lectures font une copie profonde, puis l’image est convertie en pixmap et redimensionnée. Le cache applicatif garde la dernière trame, avec l’image de la dernière photo séparément. La file d’entrée vidéo de Qt 6.8.2 est plafonnée à 10 trames. La file des paquets du muxer n’a pas de limite explicite dans cette version. Sa taille pendant l’incident est inconnue. [Rendu](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L2878) · [File vidéo Qt](https://raw.githubusercontent.com/qt/qtmultimedia/v6.8.2/src/plugins/multimedia/ffmpeg/recordingengine/qffmpegvideoencoder_p.h) · [File muxer Qt](https://raw.githubusercontent.com/qt/qtmultimedia/v6.8.2/src/plugins/multimedia/ffmpeg/recordingengine/qffmpegmuxer.cpp)

**Picamera2, concurrence et STOP.** `_capture_picamera_image` tient un verrou pendant `capture_array("main")`. Dans Picamera2 0.3.34, cette forme attend le résultat sans échéance. Un worker photo/timelapse peut tenir ce même verrou devant le timer GUI. Le test photo pompe la boucle Qt par `processEvents()` avec des pauses de 20 ms, dont la boucle d’attente du worker n’a pas de limite. `TimelapseService.stop` fait un `join(timeout=2)` puis poursuit. Un appel caméra toujours bloqué peut alors chevaucher l’arrêt du périphérique. Le bouton STOP appelle les arrêts timelapse et caméra avant `controller.stop()`, ce qui rend une commande de sécurité dépendante de la clôture média sur le thread GUI. Les races d’arrêt réelles restent à reproduire. [Capture](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L1746) · [Attente photo](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L2024) · [STOP](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py#L2100) · [Arrêt timelapse](../rpi5/raspberrypi5/src/microplaite_ui/services/timelapse.py#L165)

**Journalisation et erreurs.** Le contrôleur stocke ses messages dans une deque de 50 entrées et l’historique thermique est limité à 1 500 points. `StatusCsvLogger` écrit puis flush les données sur le thread Qt, sur la clé USB lors de l’incident. `V2Session._heartbeat_loop` abandonne l’exception lorsqu’il place la session en `LOST`. `V2UiClient` conserve temporairement l’exception du worker `STATUS`. `AppController._mark_connection_lost` arrête la journalisation et marque l’interface déconnectée. Les accès disque synchrones incluent aussi la lecture de la dernière photo timelapse et l’interrogation de l’espace libre pour le rendu. Leurs latences historiques restent à mesurer. [CSV](../rpi5/raspberrypi5/src/microplaite_ui/services/status_csv_logger.py#L118) · [État LOST](../rpi5/raspberrypi5/src/microplaite_ui/core/controller.py#L877) · [Échec heartbeat](../rpi5/raspberrypi5/src/microplaite_ui/esp32/v2_session.py#L90)

**Git.** Analyse du checkout `5f4278871aaf4f2d254eb6a80af920065bbb4807` avec les modifications locales présentes au début. `ac82380` (10 août) introduit l’ouverture Picamera2, la sélection du plus grand format Qt et le recorder MP4 sans codec explicite. `a0b68f9` (25 septembre) introduit le heartbeat dédié et le passage en `LOST` dès un échec. `93f910a` (20 octobre) change la cadence timelapse. `6b0bf79` (20 octobre) ajoute le rendu courant du tableau de bord et ses appels supplémentaires. `d70635d` modifie surtout les commandes et lectures pompe. La comparaison de versions identifie ces points d’introduction. Un essai terrain entre versions reste à faire.

## 7. Analyse des logs et du système

- La caméra est un périphérique USB 2.0 à 480 Mb/s sur `xhci-hcd.0`, bus 1. Le CP210x à 12 Mb/s et la clé USB sont sur `xhci-hcd.1`, bus 3. Le noyau journalise un retrait UVC, `ENODEV` et des erreurs de protocole `EPROTO`. Aucun détachement du CP210x, redémarrage du Pi ou événement OOM n’apparaît autour de 09:57 dans le journal disponible. L’unique erreur CP210x du jour est antérieure à la capture du CSV. [Journal noyau](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/kernel-boot.log) · [Topologie USB](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/host-initial.log)
- `get_throttled=0x0`, 52,1 °C au premier relevé et rail Pi à 4,931 V à 10:42. Le système a environ 36 Gio libres et la clé 231 Gio libres. Le swap zram de 2 Gio est rempli. Les relevés d’alimentation concernent le Pi et les instants observés. L’alimentation et le signal au connecteur de l’Arducam à 07:28 restent inconnus. [Hôte](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/host-initial.log) · [Support et tension](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/storage-media.log) · [Bits de throttling](https://www.raspberrypi.com/documentation/computers/os.html#get_throttled)
- Le journal Qt contient un échec d’encodeur Vulkan, 33 avertissements `Packet with invalid duration` sur la session courante et `Cannot take buffer`. La session lancée le 25 octobre à 09:17 contient déjà le même profil HEVC 4:4:4 12 bits et le même avertissement V4L2. Les métadonnées x265 du MP4 du 1er décembre indiquent 6 threads de trame, 4 B-frames et un lookahead de 20. Sur les environ 380 s entre création et dernière date d’écriture, le débit moyen des trames complètes présentes est environ **0,21 i/s**. Il s’agit d’un débit de sortie retrouvé dans le MP4 incomplet. La cadence V4L2 effective d’entrée est inconnue. [Journal Qt](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/autostart.log) · [Comptage des trames](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/summary-incident.log)

## 8. Matrice de reproduction et résultats

Les essais contrôlés utilisent le code de l’interface et du client V2 sur le Pi, avec Qt hors écran, données de test temporaires et liaison pseudo-série `/dev/pts/*`. Le simulateur répond dans un thread du processus d’essai. Les écarts heartbeat sont mesurés entre réceptions par le simulateur lorsque le client accepte aussi l’ACK. La latence GUI est la durée entre callbacks d’un timer de 20 ms. Les limites mémoire/temps s’appliquent aux processus de diagnostic. Les essais physiques sont représentés par les observations passives disponibles. L’état d’une éventuelle expérience et des actionneurs au-delà du dernier `STATUS` est inconnu, ce qui exclut de lancer un autre flux UVC, de rouvrir l’UART ou de faire des essais de déconnexion sur le banc en service.

| Test demandé | Exécution et résultat |
|---|---|
| T01 · Interface seule | Simulé pendant 8,4 s, caméra inactive. Session `READY`, zéro exception. |
| T02 · Régulation seule | Témoin opérateur pendant la nuit. Essai de 8,3 s avec statuts PID simulés, zéro exception. Régulation seule instrumentée sur le matériel **NOT TESTED**. |
| T03 · Aperçu seul | Preview simulée 160 × 120, 34 trames en 8,4 s, environ 4 i/s. |
| T04 · Caméra et régulation | 34 trames en 8,4 s avec statuts PID simulés, zéro exception. Le CSV réel couvre aussi une période PID pendant l’encodage et le retrait UVC. |
| T05 · Activations et arrêts | 100 cycles du chemin Picamera2 simulé. Chaque objet caméra a été fermé, FD 11 → 11, threads 3 → 3. |
| T06 · Navigation | 100 changements de page comptés par le signal Qt avec preview simulée et 100 mises à jour du zoom dans la même séquence. Aucun échec V2. |
| T07 · Photos | Dix JPEG pour dix captures espacées. En rafale, deux JPEG pour dix captures, reproduit deux fois. `_stamp()` est à la seconde et les sauvegardes vers le même nom s’écrasent. |
| T08 · Vidéo | Incident réel préservé. Qt natif avec images synthétiques 640 × 480 et codec par défaut dépasse 300 Mio RSS et le garde arrête l’essai. À 320 × 240, un premier clip HEVC de 29 trames termine avant l’arrêt au deuxième cycle sur la même limite. Variante H.264 explicite 640 × 480, trois clips de 31 trames. Les trois recorders sont toujours enfants de la fenêtre après l’arrêt et restent en `RecordingState` lors d’une pause d’entrée de 500 ms. |
| T09 · Timelapse | Trois JPEG planifiés à 1 s avec illumination simulée. Résultat enregistré sans erreur. |
| T10 · Paramètres | Zoom simulé pendant T06. Formats UVC inventoriés en lecture seule. Changements de résolution / fps avec le vrai backend sur le banc **NOT TESTED**. |
| T11 · Perte caméra / comparaison liaison | Blocage simulé de `capture_array` 2,2 s. Absence de trames synthétiques à l’entrée du recorder pendant T08. Simulations séparées de perte d’un `STATUS` et de deux réponses V2. Résultats détaillés ci-dessous. |
| T12 · Caméra indépendante | Modes V4L2 et détenteurs des FD relevés. `STREAMON` matériel indépendant **NOT TESTED**. Encodage indépendant sur images générées exécuté avec FFmpeg et limites de ressources. |
| T13 · V2 sous charge caméra | Image 4 032 × 3 040 figée avec cycle Qt/V2 actif. 133 % CPU, écart GUI max. 196 ms, heartbeat max. 615 ms et zéro erreur. Les statuts réels sous encodage confirment un ralentissement lors de T04. |
| T14 · Durée | 30 s de preview simulée, 122 trames, zéro exception V2. Après le retrait UVC réel, ~2 h 29 de statuts avec l’état média résiduel. Endurance avec flux continu et essai de 48 h **NOT TESTED**. |

Cas T11. Le blocage simulé a donné **2 248 ms** entre callbacks GUI et **525 ms** au maximum entre heartbeats acquittés. La pile enregistre `_capture_picamera_image` à la ligne 1751 sur le thread principal. En supprimant uniquement un retour `STATUS`, l’interface affiche `LOST` tandis que la session demeure `READY` et que les heartbeats continuent. En supprimant les réponses `STATUS` et `HEARTBEAT`, deux délais d’attente sont constatés et la session passe en `LOST`. La communication reste arrêtée au retour des réponses. Le bouton de reconnexion simulé rétablit ensuite `READY` via un nouvel échange de synchronisation. [Pile du blocage](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/sim-T11-stack.log) · [STATUS seul](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/sim-T11-status-only.log) · [Perte puis reconnexion](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/sim-T11-recovery.log)

Essais FFmpeg indépendants, 35 trames synthétiques à 10 i/s, un cœur autorisé. À 1 280 × 960, H.264 4:2:0 8 bits termine avec un pic échantillonné de **242 Mio**. HEVC 4:4:4 12 bits dépasse le plafond 300 Mio au même format et à 4 032 × 3 040. Ces essais comparent deux profils complets, avec codec, profondeur et sous-échantillonnage différents. La limite mémoire interrompt volontairement les essais HEVC et empêche d’en mesurer le pic sans plafond. La première tentative Qt à limite de mémoire virtuelle plus stricte a produit des erreurs d’allocation et de création de threads. Elle est conservée comme essai sous contrainte. [H.264](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/replay-x264-1280x960.log) · [HEVC 1 280 × 960](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/replay-x265-1280x960.log) · [HEVC 4 032 × 3 040](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/replay-x265-4032x3040.log)

97 tests existants ciblant V2, transport série et timelapse ont réussi. L’essai des photos en rafale, les retours Qt conservés après arrêt vidéo et les arrêts au plafond RSS restent des résultats diagnostiques distincts. [Tests existants](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/pytest-selected.log) · [Résultats détaillés](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/summary-simulations.log)

## 9. Mesures CPU, RAM et communication

**PID 1649, 181 points à 1 Hz entre 10:27:57 et 10:30:57.** CPU médian 73 % d’un cœur, p95 77 %, max. 82 %. RSS 5,33 Gio stable, pic RSS depuis le démarrage 7,29 Gio, mémoire virtuelle 9,73 Gio, swap du processus 1,78 Gio. 27 threads et 24 FD à chaque point, avec 0 FD caméra, 1 tty USB et 1 MP4. Les compteurs de lectures et écritures disque du processus sont stables sur ces 3 min. Les piles passives échantillonnées après la perte série capturent `_poll_serial → _render → _render_camera → _camera_preview_pixmap`. [Ressources](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/live-process.csv) · [Piles](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/live-python-frames.log)

| Fenêtre réelle | `STATUS` reçus | Écart STATUS médian / p95 / max. | Âge max. du heartbeat | Intervalle heartbeat estimé médian / p95 |
|---|---:|---|---:|---|
| CSV complet 07:23:44–09:57:24 | 36 551, tous `ACTIVE` | 200 / 401 / 1 603 ms | 746 ms | 732 / 740 ms |
| Avant retrait UVC, vidéo en cours | 770 | 375 / 808 / 1 380 ms | 746 ms | 683 / 926 ms |
| Retrait UVC ± 5 s | 26 | 375 / 700 / 907 ms | 706 ms | 679 / 903 ms |
| Après fin des écritures MP4 | 35 683 | 200 / 401 / 1 603 ms | 741 ms | 732 / 740 ms |
| Dernière minute | 223 | 200 / 401 / 1 603 ms | 741 ms | 732 / 901 ms |

Le CSV est daté à la réception par Qt. L’écart STATUS cumule la cadence des requêtes, le transport et le traitement GUI. L’intervalle heartbeat réel du banc est estimé via `esp32_uptime_ms − heartbeat_age_ms`, en regroupant les valeurs à ±50 ms pour tenir compte des deux lectures distinctes de `millis()`. Des pulsations entre deux échantillons peuvent manquer. Le relevé conserve une inversion isolée de 831 ms de `uptime_ms` à 07:25:22 au sein d’une séquence au-delà de 15 h d’uptime. À la fin du CSV, le délai relatif RPi–ESP32 augmente d’environ 1,2 à 1,5 s sur deux lignes, ce qui situe une dégradation côté réception ou traitement. L’origine de cette latence reste inconnue. [Calculs et CSV](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/summary-incident.log)

Dans les essais simulés, hors blocages et retours série supprimés, le maximum d’écart GUI est 31–92 ms pour l’interface seule, la petite preview, le zoom et les cycles. Il atteint 196 ms pour le rendu 4 032 × 3 040 figé et 424 ms pendant les trois cycles H.264 avec finalisation. Les statistiques par test comprennent CPU, RSS, threads, FD, trames, heartbeat et exceptions. Les tests injectent les événements série et images en logiciel. Le journal noyau couvre les événements USB réels. [Synthèse des essais](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/logs/summary-simulations.log)

## 10. Hypothèses et statut

| Hypothèse | Statut | Éléments probants et portée |
|---|---|---|
| Rupture UVC suivie d’une capture qui reste arrêtée | **CONFIRMED** | Déconnexion, URB `-19`, réénumération, message Qt, aucun FD caméra, mode `live` et enregistreur toujours présents. |
| Surcharge du profil vidéo automatique | **CONFIRMED** | HEVC logiciel 12 bits à 4 032 × 3 040, faible débit écrit, hausse du p95 des statuts pendant la vidéo, essais HEVC interrompus à 300 Mio RSS. |
| x265 et buffers natifs contribuent fortement à la RAM retenue | **PROBABLE** | RSS anonyme massive et enregistreur natif toujours ouvert. La ventilation des allocations du pic mémoire de production manque. |
| Rendu redondant de la dernière trame | **CONFIRMED** | Piles du GUI en production et essai A/B sans nouvelle image, 9 % contre 133 % d’un cœur. |
| Fuite d’objets enregistreurs lors des arrêts explicites | **CONFIRMED** | Trois enfants Qt après trois cycles natifs simulés. Le nombre d’enregistreurs accumulés avant l’incident est inconnu. |
| Picamera2 synchrone peut figer le thread GUI | **CONFIRMED** | Appel sans délai dans la bibliothèque et 2,2 s injectées sur le même chemin applicatif. La vidéo incidente utilisait le backend Qt. |
| Blocage permanent de tout Qt à 07:28 ou arrêt immédiat des heartbeats causé par le retrait UVC | **REJECTED** | Statuts `ACTIVE` avant, pendant et après l’événement. Les piles Qt montrent encore du rendu après 09:57. |
| Un blocage Qt libérant le GIL arrête à lui seul le heartbeat | **REJECTED** | Essai `capture_array` bloqué, heartbeat et session continuent. Les blocages qui retiennent le GIL restent un scénario distinct. |
| `LOST` était seulement un affichage sur une session V2 encore `READY` | **REJECTED** pour cet incident | La session réelle était `LOST` et son thread terminé. Le faux `LOST` GUI est reproductible avec une réponse `STATUS` seule manquante. |
| Échec de lecture corrélée de `STATUS` et arrêt de la session V2 | **CONFIRMED** | Exception ID 358087, état interne `LOST`, FD tty encore ouvert. Le motif du heartbeat défaillant est perdu côté application. |
| Pression mémoire et contention série comme facteurs de vulnérabilité | **PROBABLE** | Retards mesurés en fin de CSV, verrou partagé et zram saturée en aval. Leur rôle exact dans le délai de 09:57 reste **NOT TESTED**. Timestamps par requête, temps d’attente du verrou et échanges USB/UART manquants au moment exact. |
| Reset ou coupure USB du CP210x à 09:57, reboot Pi ou OOM kill du GUI | **REJECTED** dans le journal et le PID observés | Boot et PID continus, FD CP210x ouvert, aucun événement de ce type dans la fenêtre. Un ESP32 qui cesse de répondre peut laisser le pont USB présent. |
| Redémarrage de l’ESP32 avant la dernière ligne du CSV | **REJECTED** dans la fenêtre échantillonnée | Uptime de l’ordre de 15 à 18 h, continu à l’échelle d’un redémarrage. État de la carte après la dernière ligne **NOT TESTED**. |
| Throttling Pi ou disque plein pendant la fenêtre observée | **REJECTED** dans les relevés | Aucune trace de throttling, OOM ou espace épuisé. Blocage transitoire des écritures et taille de la file du muxer **NOT TESTED**. |
| Défaut de câble, connecteur, alimentation locale, firmware UVC ou manipulation à l’origine du retrait | **NOT TESTED** | `EPROTO` et la réénumération établissent l’échec USB. Le journal ne permet pas de trancher son déclencheur physique. |
| Accès concurrent au vrai UVC, saturation de bande passante, contention au verrou Picamera2, race d’arrêt et croissance 48 h | **NOT TESTED** | Aucun signal `ENOSPC` de réservation USB dans les logs. Les cas limites demandent des essais contrôlés et des mesures pendant la capture. |

## 11. Cause racine

1. **Gel durable de la caméra**. `MainWindow._start_live_video` sélectionne Qt pour enregistrer. `_start_qt_camera` et `_create_video_recorder` activent le flux le plus grand et laissent Qt choisir le codec. Le backend réel lance x265 logiciel 12 bits. Le 1er décembre, la disparition USB fait échouer `QV4L2Camera::readFrame` et ferme le FD. L’état caméra de `MainWindow` reste `live` et conserve le recorder. Le retour du port USB ne reconstruit ni l’objet ni le flux. Le MP4 ne reçoit plus de trames et reste ouvert sans finalisation. **Le défaut logiciel qui transforme l’incident UVC en gel persistant est l’absence de gestion de la fin de flux et de récupération d’état.**
2. **Lenteur de l’interface**. Chaque rafraîchissement de Qt continue de redimensionner et de repeindre l’image pleine résolution mémorisée, parfois deux fois pour le tableau de bord. Le même thread gère les interactions, le rendu des autres pages et le traitement des statuts. Cela dégrade la réactivité même lorsque le backend ne produit plus d’images. La charge vidéo initiale et la mémoire retenue aggravent cette situation. La durée d’un éventuel gel total perçu pendant la manipulation n’est pas instrumentée.
3. **Perte de session série**. Après le dernier statut valide, le worker `STATUS` dépasse le délai de réponse. Le chemin V2 indépendant finit `LOST` et le heartbeat s’arrête. `AppController` enregistre cet état et arrête le CSV. Le code exige une reconnexion explicite. **Le lien causal entre la charge caméra et le délai série de 09:57 n’est pas démontré.** Les observations établissent la perte d’image, la charge résiduelle et la perte de session ultérieure. Elles laissent ouverte la cause du silence ou du retard de la réponse série.

## 12. Fichiers et fonctions concernés

| Fichier | Lignes et fonctions |
|---|---|
| `ui/main_window.py` | 1574–1678 choix backend, ouverture et traitement d’erreur. 1712–1752 conversion et capture. 1769–1835 copies et mise à l’échelle. 1928–1994 détection d’activité et cycle recorder. 2024–2044 attentes photo. 2100–2106 chemin STOP. 2121–2123 traitement périodique Qt/V2. 2395–2452 démarrage/arrêt live. 2878–2915 rendu répété. 3211–3230 choix du format. |
| `services/timelapse.py` | 120–172 start et stop du worker. 175–193 photo. 215–288 planification, exclusion des captures concurrentes et écriture. 381–382 nom de photo à la seconde. |
| `esp32/v2_session.py` | 47–81 session et création du heartbeat. 90–109 boucle, perte terminale et join sans échéance. |
| `esp32/v2_ui_client.py` | 137–178 résultat/exception STATUS et worker. 160–166 et 198–208 joins côté fermeture et commande pompe. |
| `esp32/v2_client.py` et `esp32/v2_serial_transport.py` | 252–264 verrou commun. 304–312 délai 1 s de réponse. Transport 37–50 ouverture, 65–98 écriture, flush et lecture bornée. |
| `core/controller.py` et `services/status_csv_logger.py` | Contrôleur 87–110 polling des résultats, 877–899 mise en état `LOST`, 959–965 écriture CSV. Logger 118–148 écriture et flush dans l’appelant. |

[Code GUI](../rpi5/raspberrypi5/src/microplaite_ui/ui/main_window.py) · [Contrôleur](../rpi5/raspberrypi5/src/microplaite_ui/core/controller.py) · [Session](../rpi5/raspberrypi5/src/microplaite_ui/esp32/v2_session.py)

## 13. Recommandations correctives

1. **P0 · Confiner le cycle caméra.** Un seul propriétaire du périphérique, avec ouverture, lecture, arrêt et finalisation hors du thread GUI. Détecter erreurs, périphérique retiré et absence de trame récente. La perte invalide la preview, ferme ou marque l’enregistrement incomplet, libère la session et permet un redémarrage propre. Associer les résultats à la session caméra qui les a produits afin d’écarter les callbacks tardifs.
2. **P0 · Borner la charge.** Donner au flux vidéo un profil explicite validé sur ce Pi. Le H.264 8 bits à débit et cadence bornés est une piste mesurée à faible résolution. Conserver la pleine résolution pour les photos si le produit l’exige. Redimensionner la preview à sa taille d’affichage, n’en publier que la dernière trame, et rafraîchir seulement l’aperçu visible à cadence bornée. Borner la mémoire et le backlog d’écriture et journaliser les trames abandonnées et la finalisation.
3. **P0 · Découpler STOP et caméra.** Faire traiter la commande de sécurité en priorité, avec le chemin d’arrêt média indépendant. Dater l’activité GUI et appliquer la politique de sécurité existante si l’interface est bloquée durablement. Une panne caméra avec GUI réactive doit laisser la supervision V2 fonctionner. Un gel global doit pouvoir déclencher la mise en sécurité existante via la perte de heartbeat. Valider ces deux cas sur le banc.
4. **P1 · Rendre le diagnostic V2 durable.** Journaliser commande, ID, début et fin d’attente du verrou, début et fin d’écriture/lecture, exception exacte, dernière réponse acceptée et âge du GUI. Afficher la fraîcheur du `STATUS` séparément de l’état de la session. Conserver les délais et la politique de réarmement existants. Examiner un éventuel blocage de `flush()` avec des mesures avant d’ajuster le transport.
5. **P1 · Qualifier l’USB et la vidéo.** En fenêtre de maintenance, faire varier un facteur à la fois parmi le câble, le port, l’alimentation de l’Arducam et la charge vidéo. Relever les erreurs UVC, l’intervalle V2 et le débit disque. Corréler la liaison CP210x à la capture USB ou UART passive lors d’un prochain délai.
6. **P2 · Préserver les photos en rafale.** Utiliser un nom unique pour chaque capture.

## 14. Plan d’implémentation minimal

Un worker dédié suffit pour déplacer et sérialiser les appels caméra lorsqu’ils ont tous une échéance vérifiable et que le backend se ferme de façon coopérative. Ici, `capture_array` peut attendre sans délai et l’encodage natif peut épuiser la mémoire du processus. Un worker Qt ou Python partage cette mémoire et reste difficile à arrêter pendant un appel natif. **Un processus caméra distinct avec une limite de ressources et une échéance de clôture est justifié** pour protéger le GUI et V2. Si le noyau maintient une opération UVC en attente non interruptible, l’interface doit continuer à fonctionner, signaler le défaut et attendre la libération du périphérique avant de relancer.

1. Ajouter des traces corrélées de cycle caméra, de trames, de GUI et de V2. Instrumenter le scénario « plus aucune trame et périphérique réapparu » et le scénario `STATUS`/heartbeat sans réponse.
2. Confiner les backends existants et l’encodage dans un processus enfant caméra. Garder les boutons et les états de page dans `MainWindow`. Transmettre les commandes et erreurs par IPC et une seule preview redimensionnée via un emplacement borné. Rendre l’arrêt idempotent et attendre la confirmation de finalisation hors GUI, avec un traitement explicite des fichiers partiels.
3. Enlever le recalcul d’image depuis le rendu piloté par `STATUS`. Faire transiter l’arrêt ESP32 en priorité sur le chemin V2 existant. Vérifier la réaction fail-safe en cas de perte de l’interface selon la politique actuelle.
4. Qualifier le profil vidéo retenu, puis enchaîner les tests de la section suivante. Le périmètre d’implémentation reste limité au Raspberry et aux tests correspondant aux scénarios démontrés.

## 15. Plan de validation du futur correctif

Mesurer à chaque essai le CPU, RSS/USS et swap, threads et FD par processus, cadence d’entrée et de sortie, trames rejetées, durée des opérations caméra et disque, délai GUI, intervalles et réponses heartbeat sur le fil, transitions V2 et événements USB du noyau. Capturer l’état après chaque arrêt, après stabilisation des pools Qt, et à chaque erreur. Les seuils GUI ci-dessous sont des cibles de vérification proposées, à confirmer sur le banc.

| Validation | Vérification |
|---|---|
| 100 start/stop réels | Tester preview seule, puis vidéo. Contrôler une seule session, fermeture des FD et finalisation des MP4. Vérifier un plateau mémoire après échauffement avec retour des FD et workers à leur référence. |
| 100 changements de page | Caméra active, contrôle de zoom et navigation. Cibles GUI p95 sous 50 ms pour un timer 20 ms et max. sous 200 ms pendant le service nominal. Tester le STOP quelle que soit la page. |
| 20 retraits/reconnexions | Répartir entre preview, vidéo et timelapse. Confirmer la détection de trame périmée, la fermeture, l’état d’erreur visible, le redémarrage contrôlé et l’absence de perte heartbeat imputable à la caméra. Comparer les erreurs UVC selon câble et port. |
| Photos, vidéo et timelapse | Inclure une rafale sans fichier écrasé, des clips lisibles avec les paramètres demandés, puis des timelapses stables. Vérifier clé et stockage interne, erreurs d’écriture, finalisation et montée de charge. |
| Supervision et sécurité | Tester réponse `STATUS` isolée absente, perte de réponses V2, caméra bloquée et GUI bloqué. Sur banc préparé, vérifier le STOP et les sorties physiques selon les exigences et le délai firmware existants, sans réarmement d’actionneur lors du retour de la communication. |
| Endurance 48 h | Aperçu et acquisitions représentatives avec régulation sur banc validé. Zéro `LOST` imputable à la caméra, réactivité GUI dans les cibles, mémoire et swap sans croissance soutenue, FD et threads revenus à la référence après arrêt. **En attente de validation.** |

## 16. Limites et investigations restantes

- Le déclencheur physique de la perte UVC et l’origine précise du délai série à 09:57 sont ouverts. L’exception du heartbeat n’est pas persistée par la version actuelle. Pour le prochain incident, relever des horodatages par commande et la liaison USB/UART sur les deux bus, ainsi que l’état mémoire et les latences GUI au même instant.
- Les données du banc commencent à la relance de journalisation par l’opérateur. Les échantillons système sont postérieurs à l’incident. Le pic RSS couvre la vie du PID et son instant exact est inconnu. L’état de chauffage affiché après `LOST` est en cache. L’état des actionneurs, le délai du watchdog du binaire en service et la présence d’une expérience doivent être constatés sur le banc avant les essais physiques.
- Le MP4 a été analysé sur place par lecture de ses en-têtes et comptage HEVC. Les scripts temporaires, commandes de reproduction et journaux copiés sont conservés dans le dossier dédié. Le code de production, le firmware et les modifications locales préexistantes ont été préservés. [Dossier diagnostic](../rpi5/raspberrypi5/diagnostics/BUG-RPI-CAMERA-001/README.md)
