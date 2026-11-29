# VVM — Volatile Virtual Machines

CLI que arranca una VM con QEMU/KVM cuya **RAM, disco y medio de arranque viven
solo en memoria**. El disco del guest y la imagen ISO son `memfd` que se pasan
como descriptores de fichero: no hay ruta en disco ni entrada en `/dev/shm`. Al
cerrar la sesión, la RAM, el disco y el medio del guest desaparecen con ella.

Sin dependencias externas en el CLI: solo biblioteca estándar de Python 3.11+ y
QEMU/KVM para una sesión real. La TUI es un extra opcional
(`textual>=0.80` y `pyte>=0.8`): sin él, `check`, `run`, `audit`, `ps`,
`profiles` y `net` funcionan igual.

## Requisitos

- Linux con QEMU (`qemu-system-x86_64`) y `/dev/kvm` accesible para una sesión real.
- Python 3.11 o superior.
- No hace falta instalar nada: `python3 -m vvm …` funciona desde el repo.
  Opcionalmente, `pip install .` instala el comando `vvm`.
- Para la TUI: `pip install -e '.[tui]'`.

## Uso

```bash
python3 -m vvm --version   # vvm 0.1.0
```

### `vvm check` — pre-chequeo del anfitrión

```bash
python3 -m vvm check [--image ISO] [--mem 512] [--disk 256] [--json]
```

Ejecuta las diez comprobaciones del anfitrión y sale con código 1 si alguna
**bloqueante** falla. Con `--image`, el chequeo de memoria cuenta también el
tamaño del ISO —se queda entero en RAM— y avisa (sin bloquear) si `--mem` es
menor de 2048 MB. `--json` devuelve la lista de resultados para consumo
mecánico. Los avisos (hibernación, core dumps, KSM y THP en shmem) se muestran
pero no bloquean; el remedio de cada uno va en la salida. Cada entrada muestra
el nombre del chequeo y, en una terminal, sale en verde (OK), amarillo (aviso)
o rojo (falla); el color se desactiva solo si la salida no es un TTY o si
defines `NO_COLOR`. La salida `--json` y el informe conservan además un
identificador interno por comprobación.

### `vvm profiles` — perfiles de escenario

```bash
python3 -m vvm profiles [--json]
```

Lee `$XDG_CONFIG_HOME/vvm/profiles.toml` (por defecto
`~/.config/vvm/profiles.toml`) y lista cada perfil con su fuente (`ISO` o
`kernel`), RAM, disco y red. Las rutas del TOML expanden `~` y
las relativas se resuelven respecto al directorio del propio fichero. Una clave
desconocida es un error: se listan las válidas y el fichero, sin ignorar erratas.
La validación de combinaciones se delega en la misma que usa `run`.

```toml
default = "kali"

[profiles.kali]
image    = "~/isos/kali-linux-2026.3-live.iso"
mem_mb   = 4096
disk_mb  = 256
cpus     = 2
wipe     = true
net      = ["lab:red1", "nat"]
publish  = ["8080:80"]

[profiles.alpine-min]
kernel     = "~/developing/vvm/poc/vmlinuz-virt"
initrd     = "~/developing/vvm/poc/initramfs-virt"
mem_mb     = 512
disk_mb    = 256
headless   = false
serial_log = "~/vvm-logs/alpine.log"
guest_ip   = "10.9.9.10/24"
```

`net` y `publish` son arrays de cadenas; una cadena suelta es un error. Las
claves opcionales `no_uplink` (booleano), `nic_model` (`virtio` o `e1000e`) y
`guest_ip` completan la red del perfil. `vvm run --profile NOMBRE` y
`vvm check --profile NOMBRE` usan ese perfil. Los
flags `--mem`, `--disk`, `--cpus`, `--wipe`, `--net`, `--publish`,
`--no-uplink`, `--nic-model` y `--guest-ip` sobrescriben el perfil; `--image`,
`--kernel` o `--initrd` junto a `--profile` son un error (la fuente la decide el
perfil). Un perfil inexistente o un TOML ausente salen con código 2 y explican
qué ruta o qué nombres se esperaban. La TUI permite crear, editar y eliminar
perfiles con `n`, `e` y `d`; guarda solo el bloque afectado, así que conserva
los comentarios y el orden del resto del fichero, y las rutas bajo `$HOME` como
`~/`. El perfil por defecto se marca con ★ y se fija o quita desde la casilla
«Perfil por defecto» del formulario. Al borrar el `default`,
pasa a serlo el primer perfil alfabético que quede; si el fichero no tenía
`default`, no se inventa, y un `default` roto se deja como está para que
`default_warning` lo declare.

### `vvm ps` — sesiones vivas

```bash
python3 -m vvm ps [--json]
```

Lee el registro que cada sesión escribe en
`$XDG_RUNTIME_DIR/vvm/sessions/<id>/live.json` (o el temporal del sistema) y
lista solo las sesiones cuyo PID sigue vivo **y** es un QEMU VVM. Un PID
reciclado no se presenta como VM: la entrada se poda de forma best-effort. La
tabla muestra id, perfil, PID, RAM, disco, estado, red y tipo de consola; `--json`
devuelve una lista ordenada por id, con claves ordenadas y sin datos volátiles
como el uptime, e incluye la lista `nets` (vacía en sesiones antiguas o sin
red). Sin sesiones imprime `no hay sesiones vivas` y sale con 0.

El id tiene la forma `<perfil>-<4 hex>` (el CLI usa `cli`). El runtime de cada
sesión es un directorio `0700` con su socket serie y su `live.json`; el estado
guardado va a `$XDG_STATE_HOME/vvm/sessions/<id>.json`.

### `vvm run` — la sesión

```bash
python3 -m vvm run \
  (--image live.iso | --kernel vmlinuz-virt --initrd initramfs-virt | --profile NOMBRE) \
  [--mem 512] [--disk 256] [--cpus 1] [--wipe] \
  [--headless --log /tmp/vvm-serial.log] \
  [--net nat|lab:<segmento>|bridge[:<puente>]] [--publish 8080:80] \
  [--no-uplink] [--nic-model virtio|e1000e] [--guest-ip dhcp|IP/prefijo[,gw]] \
  [--report informe.txt] [--qemu qemu-system-x86_64] \
  [--dry-run] [--force]
```

La fuente de arranque es **una y solo una**: `--image`, o `--kernel` junto con
`--initrd`. Con `--image` el ISO se copia en bloques a un `memfd` anónimo y se
hereda como `/dev/fd/N`; nunca se pasa por ruta. La sesión con `--image` abre
siempre una ventana (`-display gtk`): el cargador del ISO pinta su menú en la
consola VGA y sin pantalla se quedaría parada ahí, así que `--headless` solo
existe para el modo kernel.

Secuencia:

1. Valida la fuente de arranque y el tamaño del ISO (solo `stat`): el ISO
   existe, o kernel e initrd existen y no están vacíos.
2. Ejecuta el pre-chequeo del anfitrión sobre una línea de QEMU con
   descriptores simulados: los chequeos solo miran su forma. Si hay bloqueos,
   no arranca y no copia nada (`--force` los ignora).
3. Toma la línea base (Shmem, MemAvailable, `/dev/shm`, memfds y QEMU vivos),
   antes de reservar memoria para los medios.
4. Crea el disco del guest en un `memfd` (256 MiB por defecto; `--disk 0` lo
   desactiva) y, con `--image`, copia el ISO a otro `memfd`.
5. Construye la línea de QEMU definitiva con los descriptores reales.
6. Instala el guard de señales (SIGTERM, SIGHUP y SIGINT) y lanza QEMU
   heredando los fds del disco y del ISO.
7. Al salir —normal, error, Ctrl-C, SIGTERM o SIGHUP— cierra el ISO, borra el
   disco si se pidió `--wipe`, cierra el disco, toma la instantánea final,
   imprime el informe (con el pre-chequeo en la sección 0) y guarda la sesión
   en `$XDG_STATE_HOME/vvm/sessions/<id>.json`, además de conservar
   `$XDG_STATE_HOME/vvm/last-session.json` (por defecto
   `~/.local/state/vvm/last-session.json`) para `vvm audit` sin argumentos.
8. Restaura los manejadores de señal.

El orden importa: el ISO se copia entero en RAM, así que la comprobación de memoria mide la que
hay de verdad antes de esa copia, y la línea base se toma antes de que el
`memfd` del ISO (ni el del disco) exista; si no, el delta de Shmem del informe
descontaría el tamaño del propio ISO.

Detalles:

- `--dry-run` imprime la línea final con `<fd>` en lugar de cada descriptor, no
  crea ningún fd, no lee el ISO y no ejecuta QEMU ni el pre-chequeo.
- `--disk 0` desactiva el disco de datos, lo habitual con un live.
- `--wipe` sobrescribe con ceros el disco de datos antes de cerrarlo, también si
  la sesión se interrumpe. Con `--disk 0` no es un error: el informe declara
  «sin disco de datos». El ISO no se borra: se libera al cerrar su `memfd`.
- `--headless` exige `--log` y solo vale para `--kernel/--initrd`: sin fichero
  de salida se perdería la consola del guest.
- `--log` no aplica con `--image`: el live se pilota en la ventana y su consola
  va a la VGA, así que la combinación se rechaza (salida 2) en vez de ignorarse.
- `--cpus`, `--mem` y `--disk` se validan antes de copiar el ISO: un valor
  inválido sale con código 2 y sin haber tocado la memoria.
- `--report RUTA` escribe el informe en un fichero en vez de por pantalla
  (crea el directorio si falta).
- Ctrl-C, SIGTERM y SIGHUP cierran la sesión de forma ordenada: se reenvía
  SIGTERM a QEMU, se espera hasta 5 s y, si no atiende, se le manda SIGKILL (el
  informe lo declara). El CLI sale con 130, 143 o 129 respectivamente.
- Las señales cubren todo el ciclo, no solo la vida de QEMU: durante el
  teardown (wipe, instantánea final, informe y guardado) solo se registran y el
  cierre termina; una señal que no inició el cierre sale como `128+señal` y el
  informe dice `Cierre: SIGTERM`, `SIGHUP` o `Ctrl-C` si llegó antes de
  construirlo. Si ya no consta cómo cerró la sesión (por ejemplo, un fallo
  antes de lanzar QEMU o una sesión antigua), el informe dice
  `Cierre: desconocido`.
- Ventana del cierre: si la señal llega **después** de construir el informe
  (mientras se escribe el fichero o se guarda la sesión), el informe puede
  declarar el cierre anterior —normal o la señal previa— porque ya estaba
  compuesto; el código de salida sigue siendo `128+señal`. El fichero es una
  foto del cierre, no una promesa sobre los últimos milisegundos.
- Para salir de una sesión interactiva: **Ctrl-A x**.

### Red: `nat`, `lab` y `bridge`

Sin `--net`, la línea conserva `-nic none`: la VM no tiene ninguna interfaz.
Cada `--net` añade una NIC en ese orden (máximo cuatro). Hay tres modos:

| `--net` | Qué hace | Root |
|---|---|---|
| `nat` | slirp con salida a internet y puertos publicados | no |
| `lab:<segmento>` | segmento L2 aislado entre VMs, con un hub propio | no |
| `bridge` / `bridge:<if>` | la VM se ata a un puente existente con un `tap` | setup puntual |

- **`nat`**: `-netdev user` y `-device virtio-net-pci` (o `e1000e`).
  `--publish [tcp:|udp:][ip:]puerto:puerto_guest` se traduce a `hostfwd`; si no
  se da IP, se ata a `127.0.0.1` para no publicar a la LAN por accidente.
  `--no-uplink` añade `restrict=on` y deja solo los puertos publicados. El guest
  recibe `10.0.2.15/24` por DHCP si su initramfs lo pide; en el netboot de
  Alpine se configura a mano o con `--guest-ip`.
  Limitaciones de slirp: ICMP solo al gateway `10.0.2.2` salvo
  `ping_group_range`; no hay sockets raw (`nmap -sS` cae a connect scan), ni ARP
  ni broadcast, y la entrada solo llega por los puertos publicados.
- **`lab:<segmento>`**: `-netdev stream` a
  `$XDG_RUNTIME_DIR/vvm/nets/<segmento>.sock`. El hub lo arranca la sesión bajo
  demanda (`vvm/hub.py`), reenvía `[uint32 BE | trama Ethernet]` a todos los
  peers y muere cuando se va el último peer (o a los 10 s si nunca llegó
  ninguno). Las tramas viven en RAM y no salen del anfitrión. No hay DHCP:
  cada VM lleva su IP estática (`guest_ip`) en el perfil.
- **`bridge`**: `-netdev bridge` con un `tap` que crea QEMU. `--net bridge` sin
  nombre elige `br-lan` si tiene un puerto de cable con carrier y, si no, `br0`
  si es solo-host; el elegido se imprime al arrancar y va en el informe, nunca
  cae en silencio. `--net bridge:<if>` usa ese puente o falla. El preflight
  comprueba `/sys/class/net`, que `qemu-bridge-helper` sea setuid y que
  `/etc/qemu/bridge.conf` permita el puente; no cambia permisos.

La MAC es aleatoria por NIC y sesión (`52:54:00:xx:xx:xx`); no se fija en los
perfiles para que dos VMs del mismo perfil no colisionen. `--dry-run` usa
`52:54:00:00:00:00` como marcador. `--guest-ip` solo vale con
`--kernel/--initrd`: añade `ip=` al `-append` (`dhcp` o
`IP/prefijo[,gateway]`); un live se configura solo por DHCP.

### `vvm net` — puentes y helper del host

```bash
python3 -m vvm net status [--json]
sudo python3 -m vvm net setup [--interface enp8s0] [--dry-run]
sudo python3 -m vvm net teardown [--interface enp8s0] [--dry-run]
```

`status` solo lee: clasifica `br-lan` y `br0` (`lan`, `hostonly`, `down`,
`wifi`, `admin-down` o `missing`), dice si el helper y `bridge.conf` están
listos y cuál elegiría `--net bridge`. Los puertos `tap*`, `veth*` y `vnet*` no
cuentan como cable: una VM viva en `br0` no lo convierte en `lan` ni rompe el
auto. `setup` crea los dos puentes con
`nmcli`, desactiva el autoconnect del perfil viejo, pone el setuid del helper y
añade los `allow` que falten a `bridge.conf` (con copia `.bak.<epoch>`); es
idempotente. Sin cable **no activa** `br-lan`: lo deja creado y abajo, con
`ipv4.never-default` para que nunca le quite la ruta a la Wi-Fi; con cable lo
sube y deja que la VM salga por el router. `teardown` borra los perfiles y
devuelve el autoconnect; no toca el
helper. `run` nunca ejecuta `setup`: si falta, falla y dice
`sudo vvm net setup`. Con `--dry-run` los dos imprimen los comandos exactos sin
necesitar root ni tocar nada.

`vvm net setup` usa `controller`/`port-type` de NetworkManager ≥ 1.42; con
versiones anteriores hay que crear el perfil del puerto con
`master`/`slave-type` a mano. `teardown` borra los perfiles `br0`, `br-lan` y
`br-lan-port` si existen: si creaste un puente con esos nombres por tu cuenta,
no lo borres con VVM.

### `vvm tui` — centro de control multi-VM

```bash
pip install -e '.[tui]'
python3 -m vvm tui [--profile NOMBRE]
```

Abre la TUI de Textual. Es un front-end: no abre `/proc` ni lanza procesos;
usa `session`, `supervisor`, `console`, `host_check`, `audit`, `images` y `vm`
(solo para construir la línea que inspecciona el pre-chequeo). El extra `tui`
instala `textual>=3` y `pyte`. Sin terminal interactivo o sin el extra, sale con
código 2 y explica qué falta; el resto de subcomandos siguen funcionando sin
Textual ni pyte.

Pantallas y teclas:

- **Perfiles**: `enter` arrancar, `c` pre-chequeo sin arrancar, `n` crear un
  perfil, `e` editar el seleccionado, `d` eliminarlo (con confirmación),
  `a` último informe y `esc` (o `q`) salir. La tabla marca con ★ el perfil por
  defecto; el formulario tiene una casilla «Perfil por defecto», y `Red`/
  `Publicar` se parsean con las mismas funciones que el CLI. La fuente (ISO o
  kernel+initrd) atenúa los campos que no aplican. Si el TOML no existe, la
  pantalla se abre vacía y `n` permite crear el primero; el formulario valida
  las mismas reglas que `run` y guarda de forma atómica, conservando comentarios
  y orden. Un nombre duplicado se rechaza y el nombre no se cambia al editar.
- **Selector de arranque**: `n` (o el ⌂ de la barra) abre una superposición para
  arrancar otra VM sin perder las pestañas. Añade la columna EN MARCHA con las
  VMs vivas de cada perfil, marca el ★ del defecto, `p` gestiona perfiles y
  `esc` vuelve.
- **Pre-chequeo**: P1-P10 en ID/ESTADO/COMPROBACIÓN; el panel de detalle muestra
  evidencia y remedio del check seleccionado, y el cursor arranca en el primer
  fallo. `enter` seguir, `f` forzar solo si hay fallos bloqueantes, `r` repetir
  y `esc` volver. El veredicto cita la evidencia; en modo consulta (`c`) dice
  «Solo consulta» y `enter` vuelve a la lista.
- **Centro de control**: una pestaña por VM con la etiqueta «perfil · cola del
  id» para distinguir dos VMs del mismo perfil; las terminadas se atenúan y la
  tira se desplaza. La cabecera muestra id · perfil · estado (`●` viva, `◐`
  cerrando, `○` terminada) · uptime · RAM · PID (`—` si ya no corre) y una
  segunda línea `red:` con las NICs. Debajo, el panel de I/O y memoria, la
  consola y el informe. Al terminar, la pestaña no se cierra: muestra el
  informe y `r` alterna consola e informe. Si la VM muere sola, avisa con el
  código de salida y congela uptime y PID.
- **Arranque**: con ISO, un modal muestra el avance de la copia a RAM y `esc` la
  cancela; la interfaz sigue respondiendo mientras copia.
- **Informe**: el texto de `build_report()` tal cual, con scroll; `g` guardar en
  `last-report-AAAAMMDD-HHMMSS.txt`, `y` copiar el texto completo y `esc`
  volver.

Consola serie: QEMU escucha en un socket Unix dentro del runtime de la sesión y
la TUI lo conecta a una pantalla VT100 con pyte. `enter` o `Ctrl-G` con el panel
enfocado activa la captura: las teclas van al guest (incluidas `q`, `s` y
`Ctrl-C`) y el borde se pone verde; `Ctrl-G` vuelve a salir. Con una selección
hecha con el ratón (sin `Shift`), `Ctrl-C` la copia al portapapeles desde
cualquier pantalla; el atajo de pegado de tu terminal (`Ctrl+Shift+V` en
GNOME/Konsole) pega en el guest. La copia usa `wl-copy` (Wayland), `xclip` o
`xsel` si están instalados; si no, OSC 52, que algunos terminales ignoran. El
aviso dice con qué se copió; si no aparece, selecciona con `Shift` y usa el
copiar del terminal. La consola guarda **2000 líneas en RAM** con
`pyte.HistoryScreen`: la rueda del ratón sube por el historial y el borde pasa a
`HISTORIAL — rueda abajo para volver`; con la rueda abajo (o cuando llega output
nuevo) vuelve al fondo. Nada de eso toca el disco.

| Tecla | Dónde | Acción |
|---|---|---|
| `Ctrl-G` | centro de control | entrar o salir de la captura de la consola activa |
| `enter` | consola | entrar en la captura |
| `enter` | perfiles / selector / pre-chequeo | arrancar o seguir |
| `n` | centro de control | nueva VM (selector de perfiles) |
| `n` | perfiles | nuevo perfil |
| `s` | centro de control | parar la VM activa (SIGTERM) y mostrar su informe |
| `w` | centro de control | alternar wipe de la VM activa |
| `r` | centro de control | alternar consola e informe |
| `r` | pre-chequeo | repetir los chequeos |
| `q` | centro de control | cerrar **solo** la VM activa (confirma si sigue viva) |
| `q` | perfiles / informe | salir; con VMs vivas vuelve al centro de control |
| `Ctrl-C` | fuera de captura | copiar la selección de cualquier pantalla |
| `Ctrl-C` | captura | enviar `Ctrl-C` al guest |
| pegar | captura | atajo de pegado del terminal (`Ctrl+Shift+V` en GNOME/Konsole) |
| `Ctrl-Q` | siempre | **todas** con wipe, con confirmación, y salir |
| `tab` + `enter` | confirmaciones destructivas | confirmar; al abrir, Cancelar tiene el foco y `esc` cancela |
| rueda | consola | subir/bajar por las 2000 líneas de historial (en RAM) |

La barra superior tiene dos botones: `⌂` a la izquierda (tooltip «Elegir perfil
para arrancar otra VM (n)») abre el selector sin parar ninguna VM, y `✖` a la
derecha (tooltip «Cerrar todas las VM y hacer wipe (Ctrl-Q)») abre la
confirmación. Las tres confirmaciones destructivas —cerrar una VM, cerrar todo
y borrar un perfil— abren con Cancelar enfocado: `enter` con ese foco cancela y
destruir exige tabular al botón rojo. Los cierres corren en un hilo para no
congelar la pantalla. Si el cierre lo inicia SIGTERM, SIGHUP o SIGINT, la app
sale con 128+señal. `q` en la última pestaña vuelve a la lista de perfiles sin
cerrar la aplicación. Si hay VMs vivas y `q` se pulsa en perfiles, pre-chequeo o
informe, se vuelve al centro de control; con VMs vivas, no se cierra nada sin el
modal de cierre total.

La app no se cierra cuando una VM termina. Hay dos cadencias: el temporizador
de métricas toma una instantánea de memoria por tick y la comparte entre las
pestañas, mientras que un temporizador de consola a 10 fps repinta solo la
consola activa. El eco de una tecla se ve en el siguiente frame de consola
(≤ 0,2 s), sin esperar al tick de métricas.

### `vvm audit` — informe de una sesión

```bash
python3 -m vvm audit [ID] [--session RUTA]
```

Sin argumentos lee la última sesión guardada por `run` (o por la TUI). Con un
`ID` lee `$XDG_STATE_HOME/vvm/sessions/<id>.json`; si no existe, sale con
código 2 y lista las sesiones guardadas. `--session RUTA` sigue permitiendo
apuntar a un fichero concreto.

Imprime el informe determinista: pre-chequeo de la sesión (sección 0), entradas
nuevas en `/dev/shm`, memfds nuevos comparados con la línea base —los del
escritorio (`displaysurface`, `wayland-cursor`, `pulseaudio` y los `pipewire-*`)
se declaran como pila del anfitrión, no del guest—, procesos QEMU de esa sesión
vivos al cierre, deltas de Shmem/MemAvailable —con la línea «Otras sesiones
vivas» si había más VMs al arrancar, para no atribuir su actividad al guest—,
contadores de I/O de QEMU leídos con la VM viva, cierre y resultado de `--wipe`,
log serie declarado y las exclusiones de alcance. En una sesión con ventana, si
`write_bytes` no es cero el informe lo declara como I/O del anfitrión con GUI;
con `--disk 256` (el valor por defecto) la frase no afirma que no haya
dispositivo de bloque: dice que la I/O no se puede atribuir solo al anfitrión,
porque el guest tiene un disco virtio. En modo kernel, `write_bytes=0` es el
testigo. Si se arrancó con `--force` y había fallos bloqueantes, el veredicto lo
dice. La ruta y el tamaño del log se guardan con la sesión, así que
`audit <ID>` reproduce la sección del log aunque el fichero se mueva o se
borre después. La salida del informe termina exactamente en el salto de línea
del propio informe, sin una línea en blanco adicional, tanto en `run` como en
`audit`.

## Qué garantiza la línea de QEMU

- `memory-backend-memfd` con `share=off`: otro proceso no puede mapear la RAM del guest.
- `dump-guest-core=off` y `mem-merge=off` en `-machine`.
- `file=/dev/fd/N`: ni el disco ni el ISO tienen ruta ni aparecen en `/dev/shm`.
- `cache=writethrough`: ni `memfd` ni tmpfs soportan I/O directa.
- `-nic none` si no hay `--net`; con red, `-netdev …` y `-device …` en su
  lugar, en el orden de las flags. `nat` lleva `hostfwd`, `lab` apunta al socket
  del hub y `bridge` al puente resuelto.
- `RLIMIT_CORE=0` en el hijo: QEMU no deja core dumps.
- En modo kernel, `-display none`; la consola serie va a `stdio` (CLI), a un
  fichero o a un socket Unix (TUI).
- Con `--image`, `-nodefaults`, `-vga std`, ratón absoluto por USB, el ISO como
  cdrom de solo lectura por fd, `-boot d` y `-display gtk`.
- Con `serial_mode="socket"` (solo TUI): `-monitor none`, `-chardev
  socket,id=ser0,path=…,server=on,wait=off` y `-serial chardev:ser0`. No hay
  QMP ni capturas de pantalla: la pestaña se compone del proceso, la consola y
  la ventana.

## Límites honestos

- `Shmem` es un contador global del anfitrión: con un escritorio abierto tiene
  cientos de MB de ruido. El informe no atribuye sus variaciones al guest sin
  una línea base limpia.
- Fuera del alcance del informe: `root`/`ptrace`, volcado en vivo (LiME/AVML),
  DMA/Thunderbolt, cold boot, `journald` y page cache, y la propia herramienta.
- La herramienta no ejecuta `sudo`: si `vvm check` pide `swapoff`, lo propone y
  eres tú quien decide. `vvm net setup` es la única excepción explícita: se
  invoca a mano y con root; `run` nunca lo llama.
- La red del guest no se audita: es un canal de salida declarado. `nat` sale con
  la IP del anfitrión; un puente pone una MAC y un lease DHCP en la red; `lab`
  no sale del anfitrión pero comparte segmento entre las VMs.
- El hub de `lab` es un switch L2 en Python para laboratorio, no un switch de
  producción: tiene un techo de tráfico y descarta tramas si el outbox de un
  peer supera 1 MiB.
- No hay DHCP propio en el segmento, ni IPv6, ni sniffing, ni macvtap, ni VNC,
  ni `vvm attach`/QMP. Un puente sobre Wi-Fi no funciona.
- No crea ni borra entradas de `/dev/shm` ajenas.
- `--wipe` borra el disco de datos, no la RAM del guest (su `memfd` es de QEMU y
  muere con él; la remanencia DRAM queda fuera del modelo de amenaza) ni el ISO
  (copia de una imagen pública que se libera al cerrar).
- La IA no interviene en la ejecución: los veredictos los calcula el código.

## Desarrollo

```bash
python3 -m pytest -q          # suite sin KVM (TUI y consola se saltan sin el extra)
.venv/bin/python -m pytest -q # suite completa con el extra [tui]
python3 -m vvm check          # contra el host actual
python3 -m vvm run --kernel … --initrd … --dry-run
```

Estructura:

```
vvm/
├── host_check.py   # comprobaciones del anfitrión con lectores sustituibles
├── images.py       # disco memfd + validación de kernel/initrd
├── vm.py           # línea de QEMU y ciclo de vida
├── net.py          # modelo de NICs, MACs y línea de red
├── hub.py          # hub L2 de lab (python -m vvm.hub)
├── net_host.py     # /sys, helper y setup de puentes (vvm net)
├── session.py      # start/poll/stop/io/finish reutilizable por CLI y TUI
├── supervisor.py   # ids, runtime, live.json, vvm ps y guardia de grupo
├── console.py      # socket serie -> pantalla pyte -> teclas (único con pyte)
├── profiles.py     # perfiles TOML y validación delegada en vm
├── audit.py        # snapshots, informe y sesión en JSON
├── cli.py          # argparse: check | run | audit | ps | profiles | tui | net
├── tui/            # Textual opcional: app, pantallas, widgets y CSS
└── __main__.py     # python3 -m vvm
tests/              # 502 tests, sin KVM
```
