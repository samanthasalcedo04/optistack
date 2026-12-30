"""
OPTISTACK 3D - RASPBERRY PI EDGE GATEWAY (CONCENTRADOR USB + CLOUD)
===================================================================
Arquitectura Edge Computing:
  1. ESP32 (USB Serial): Envía eventos de entrada (PAQUETE DETECTADO) y
     mediciones físicas en tiempo real (Largo, Ancho, Alto, Peso) vía TELEMETRY_JSON.
  2. Escáner MH-ET LIVE V3.0 (USB): Conectado directo por cable micro-USB a la
     Raspberry Pi (soporta modo USB Virtual COM / Serial y modo teclado USB HID).
  3. Fusión y Envío a Azure: La Raspberry Pi captura múltiples lecturas del código
     mientras el paquete cruza el túnel, fusiona el código real con las dimensiones
     del ESP32 y publica el paquete en OptiStack (Microsoft Azure).
"""

import os
import sys
import gc
import time
import json
import glob
import struct
import select
import threading
from collections import Counter

import httpx
import serial

# =====================================================================
# CONFIGURACIÓN DEL GATEWAY RASPBERRY PI
# =====================================================================
# Endpoint en la nube de OptiStack (Azure App Service)
OPTISTACK_API_URL = os.getenv(
    "OPTISTACK_API_URL",
    "https://app-optistack-1086.azurewebsites.net/api/stowage/telemetry/package",
)
OPTISTACK_COMMAND_URL = os.getenv(
    "OPTISTACK_COMMAND_URL",
    "https://app-optistack-1086.azurewebsites.net/api/stowage/gateway/command",
)
OPTISTACK_PENDING_URL = os.getenv(
    "OPTISTACK_PENDING_URL",
    "https://app-optistack-1086.azurewebsites.net/api/stowage/gateway/pending-barcode",
)
DEFAULT_AGENCY_ID = os.getenv("OPTISTACK_DEFAULT_AGENCY", "AG-TRU-01")

# Puertos USB en Raspberry Pi Linux (si se dejan en None, los autodetecta)
ESP32_SERIAL_PORT = os.getenv("ESP32_PORT", None)        # Ej: "/dev/ttyUSB0"
SCANNER_SERIAL_PORT = os.getenv("SCANNER_PORT", None)    # Ej: "/dev/ttyACM0" (si está en USB-COM)
BAUD_ESP32 = 115200
BAUD_SCANNER = 9600


def autodetectar_puertos():
    """Detecta puertos USB seriales disponibles en Raspberry Pi (/dev/ttyUSB* y /dev/ttyACM*)."""
    puertos_usb = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    return puertos_usb


class BarcodeCaptureManager:
    """
    Gestiona la ventana de captura múltiple del escáner USB conectado a la Raspberry Pi.
    Soporta códigos de longitud variable (7, 8, 10, 15+ dígitos/caracteres) y filtra
    lecturas parciales ("a la mitad") priorizando códigos completos que contengan subcadenas.
    """

    def __init__(self, min_len: int = 3):
        self._lock = threading.Lock()
        self.min_len = min_len
        self.ventana_activa = False
        self.modo_manual = False
        self.codigo_manual = None
        self.manual_event = threading.Event()
        # Guarda tuplas (timestamp, codigo) para no perder lecturas hechas justo antes de detectar altura
        self.capturas = []

    def abrir_ventana(self):
        ahora = time.time()
        with self._lock:
            self.ventana_activa = True
            self.modo_manual = False
            self.codigo_manual = None
            # Conservar capturas recientes (últimos 5 segundos) por si el lector leyó antes que el sensor H
            self.capturas = [(ts, c) for (ts, c) in self.capturas if (ahora - ts) <= 5.0]

    def registrar_codigo(self, codigo: str):
        # Conservar solo caracteres válidos de guía (letras, números, guiones)
        limpio = "".join(c for c in codigo.strip() if c.isalnum() or c in "-_")
        ahora = time.time()
        with self._lock:
            if self.modo_manual:
                if len(limpio) >= 3:
                    self.codigo_manual = limpio
                    self.modo_manual = False
                    self.manual_event.set()
                elif codigo.strip() == "":
                    # Enter vacío: conservar GUIA-AUTO de respaldo
                    self.codigo_manual = None
                    self.modo_manual = False
                    self.manual_event.set()
                return

            if len(limpio) < self.min_len:
                return
            # Evitar duplicado si tanto /dev/input como stdin reportan la misma lectura en < 0.35s
            if self.capturas and self.capturas[-1][1] == limpio and (ahora - self.capturas[-1][0]) < 0.35:
                return
            # Registrar siempre (esté abierta o en espera) manteniendo últimos 15s
            self.capturas.append((ahora, limpio))
            self.capturas = [(ts, c) for (ts, c) in self.capturas if (ahora - ts) <= 15.0]
            print(f"   🏷️ [RPi USB Scanner] Captura ({len(limpio)} chars): {limpio}")

    def esperar_escaneo_manual(self, payload: dict) -> str | None:
        """
        Notifica a la interfaz Web HMI para abrir el modal de escaneo manual y espera
        a que el operador escanee/ingrese la guía ya sea en la Web HMI o en la terminal RPi.
        Retorna None si ya fue enviado directamente desde la Web HMI.
        """
        fallback_id = payload["GuideID"]
        with self._lock:
            self.modo_manual = True
            self.codigo_manual = None
            self.manual_event.clear()

        notificado_web = False
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.post(OPTISTACK_PENDING_URL, json=payload)
                notificado_web = r.status_code == 200
        except Exception:
            pass

        print("\n⚠️  [SIN LECTURA AUTOMÁTICA] El paquete cruzó sin lectura de código.")
        if notificado_web:
            print("🌐 [HMI WEB] Modal abierto en https://app-optistack-1086.azurewebsites.net")
        print(f"👉 Escanea en la Web HMI o aquí en RPi (Enter vacío = {fallback_id}): ", end="", flush=True)

        while not self.manual_event.wait(timeout=1.0):
            if notificado_web:
                try:
                    with httpx.Client(timeout=3.0) as client:
                        resp = client.get(OPTISTACK_PENDING_URL)
                        if resp.status_code == 200 and resp.json().get("pending") is None:
                            with self._lock:
                                self.modo_manual = False
                            print("\n   ✅ [RESUELTO DESDE HMI WEB] Paquete ya estibado desde la interfaz web.")
                            return None
                except Exception:
                    pass

        with self._lock:
            self.modo_manual = False
            elegido = self.codigo_manual

        if notificado_web:
            try:
                with httpx.Client(timeout=3.0) as client:
                    client.post(OPTISTACK_PENDING_URL + "/resolve")
            except Exception:
                pass

        if elegido:
            print(f"   ✅ [ESCANEO MANUAL] Código capturado: '{elegido}'")
            return elegido
        print(f"   ℹ️ [RESPALDO] Usando código autogenerado: '{fallback_id}'")
        return fallback_id

    def cerrar_y_obtener_consenso(self) -> str | None:
        # Si aún no hay capturas, dar 1.5s de gracia por si el código pasa justo al final del tránsito
        with self._lock:
            hay_capturas = len(self.capturas) > 0
        if not hay_capturas:
            time.sleep(1.5)

        with self._lock:
            self.ventana_activa = False
            if not self.capturas:
                return None

            lista_plana = [c for (_, c) in self.capturas]
            unicos = set(lista_plana)
            # Descartar lecturas parciales ("la mitad"): si 'a' está contenido dentro de otro código más largo 'b'
            completos = [
                c for c in lista_plana
                if not any((c != otro and len(otro) > len(c) and c in otro) for otro in unicos)
            ]
            candidatos = completos if completos else lista_plana

            # Elegir el código más frecuente; en empate, el de mayor longitud completa
            conteo = Counter(candidatos)
            mejor_codigo = max(conteo.keys(), key=lambda k: (conteo[k], len(k)))
            freq = conteo[mejor_codigo]
            print(
                f"   ✅ [RPi Consenso] Código final '{mejor_codigo}' "
                f"({len(mejor_codigo)} chars | {freq}/{len(lista_plana)} capturas)"
            )
            # Limpiar buffer para que no se mezcle con el siguiente paquete
            self.capturas.clear()
            return mejor_codigo


def hilo_escaner_usb_serial(port: str, manager: BarcodeCaptureManager, stop_event: threading.Event):
    """Lee el escáner MH-ET LIVE V3.0 conectado por cable micro-USB en modo Virtual COM."""
    print(f"[RPi] Escuchando escáner USB-Serial en {port}...")
    try:
        with serial.Serial(port, BAUD_SCANNER, timeout=0.2) as ser:
            while not stop_event.is_set():
                linea = ser.readline().decode("utf-8", errors="ignore").strip()
                if linea:
                    manager.registrar_codigo(linea)
    except Exception as e:
        print(f"[WARN] Hilo escáner USB-Serial detenido ({port}): {e}")


def hilo_escaner_usb_hid(manager: BarcodeCaptureManager, stop_event: threading.Event):
    """
    Lee el escáner conectado por cable micro-USB en modo teclado USB HID (Plug & Play por defecto).
    Nota: El foco de la terminal donde corre este script recibe las teclas del escáner + Enter.
    """
    print("[RPi] Modo teclado USB HID activo (escanea directo a esta terminal)...")
    while not stop_event.is_set():
        try:
            linea = sys.stdin.readline()
            if not linea:
                time.sleep(0.1)
                continue
            codigo = linea.strip()
            if codigo or manager.modo_manual:
                manager.registrar_codigo(codigo)
        except Exception:
            time.sleep(0.1)


_HID_KEYMAP = {
    2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8", 10: "9", 11: "0", 12: "-",
    16: "Q", 17: "W", 18: "E", 19: "R", 20: "T", 21: "Y", 22: "U", 23: "I", 24: "O", 25: "P",
    30: "A", 31: "S", 32: "D", 33: "F", 34: "G", 35: "H", 36: "J", 37: "K", 38: "L",
    44: "Z", 45: "X", 46: "C", 47: "V", 48: "B", 49: "N", 50: "M",
}


def hilo_escaner_hid_raw(manager: BarcodeCaptureManager, stop_event: threading.Event):
    """
    Lee el escáner USB HID directo desde /dev/input/by-id/*kbd en Linux sin depender
    de que la terminal tenga el foco del teclado (funciona aunque estés viendo el navegador).
    """
    dispositivos = sorted(glob.glob("/dev/input/by-id/*kbd*"))
    if not dispositivos:
        return
    ev_fmt = "llHHI"
    ev_size = struct.calcsize(ev_fmt)
    fds = {}
    buffers = {}
    shifts = {}
    for path in dispositivos:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            fds[fd] = path
            buffers[fd] = ""
            shifts[fd] = False
        except Exception as e:
            print(f"[INFO] No se pudo abrir {path} en modo raw ({e}); usando stdin.")

    if not fds:
        return
    print(f"[RPi] Escucha directa HID en segundo plano activa: {list(fds.values())}")
    try:
        while not stop_event.is_set():
            readable, _, _ = select.select(list(fds.keys()), [], [], 0.25)
            for fd in readable:
                try:
                    data = os.read(fd, ev_size * 16)
                except BlockingIOError:
                    continue
                except Exception:
                    continue
                for offset in range(0, len(data) - ev_size + 1, ev_size):
                    _, _, ev_type, code, value = struct.unpack_from(ev_fmt, data, offset)
                    if ev_type != 1:  # EV_KEY
                        continue
                    if code in (42, 54):  # Shift
                        shifts[fd] = (value != 0)
                        continue
                    if value != 1:  # Solo key-down
                        continue
                    if code in (28, 96):  # Enter / KP_Enter
                        codigo = buffers[fd].strip()
                        buffers[fd] = ""
                        if codigo:
                            manager.registrar_codigo(codigo)
                    elif code in _HID_KEYMAP:
                        ch = _HID_KEYMAP[code]
                        if ch == "-" and shifts[fd]:
                            ch = "_"
                        buffers[fd] += ch
    finally:
        for fd in fds:
            try:
                os.close(fd)
            except Exception:
                pass


def enviar_a_azure(payload: dict):
    """Envía la telemetría fusionada (Dimensiones ESP32 + Código USB RPi) a OptiStack Azure."""
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(OPTISTACK_API_URL, json=payload)
            if resp.status_code in (200, 201):
                data = resp.json()
                print(f"☁️  [AZURE OK] Paquete {payload['GuideID']} estibado en la nube -> Map {data.get('StowageMapID')}")
            else:
                print(f"⚠️  [AZURE HTTP {resp.status_code}] {resp.text[:180]}")
    except Exception as e:
        print(f"❌ [ERROR RED AZURE] No se pudo enviar {payload['GuideID']}: {e}")


def hilo_control_remoto(
    esp_ser: serial.Serial, write_lock: threading.Lock, stop_event: threading.Event
):
    """Consulta periódicamente a Azure si el operador pulsó Detener/Iniciar Banda en la HMI."""
    ultimo_estado = None
    with httpx.Client(timeout=4.0) as client:
        while not stop_event.is_set() and esp_ser.is_open:
            try:
                resp = client.get(OPTISTACK_COMMAND_URL)
                if resp.status_code == 200:
                    running = bool(resp.json().get("belt_running", True))
                    if running != ultimo_estado:
                        ultimo_estado = running
                        cmd = b"CMD:START\n" if running else b"CMD:STOP\n"
                        with write_lock:
                            if esp_ser.is_open:
                                esp_ser.write(cmd)
                        print(f"🎛️ [CONTROL REMOTO AZURE] Banda -> {'ACTIVA' if running else 'DETENIDA'}")
            except Exception:
                pass
            time.sleep(1.5)


def main():
    print("==========================================================")
    print("   OptiStack 3D - Raspberry Pi Edge Gateway (USB + Cloud) ")
    print("==========================================================")

    esp_port = ESP32_SERIAL_PORT
    puertos = []
    # Al arrancar con systemd, esperar hasta 15s por la enumeración USB del ESP32
    for _ in range(15):
        puertos = autodetectar_puertos()
        if esp_port or puertos:
            break
        time.sleep(1.0)

    print(f"[RPi] Puertos USB detectados: {puertos}")
    esp_port = esp_port or (puertos[0] if puertos else None)
    if not esp_port:
        print("[ERROR] No se encontró el ESP32 conectado por USB (/dev/ttyUSB* o /dev/ttyACM*).")
        return

    # Si el escáner está en modo HID o si hay otro puerto serial distinto al ESP32
    otros_puertos = [p for p in puertos if p != esp_port]
    if SCANNER_SERIAL_PORT and SCANNER_SERIAL_PORT.lower() == "hid":
        scanner_port = None
    else:
        scanner_port = SCANNER_SERIAL_PORT or (otros_puertos[0] if otros_puertos else None)

    manager = BarcodeCaptureManager()
    stop_event = threading.Event()

    if scanner_port:
        t_scan = threading.Thread(
            target=hilo_escaner_usb_serial, args=(scanner_port, manager, stop_event), daemon=True
        )
    else:
        t_scan = threading.Thread(
            target=hilo_escaner_usb_hid, args=(manager, stop_event), daemon=True
        )
        t_scan_raw = threading.Thread(
            target=hilo_escaner_hid_raw, args=(manager, stop_event), daemon=True
        )
        t_scan_raw.start()
    t_scan.start()

    print(f"[RPi] Conectado a ESP32 en {esp_port} ({BAUD_ESP32} bps). Esperando paquetes...\n")

    try:
        while not stop_event.is_set():
            try:
                # Evitar que las líneas DTR/RTS de Linux mantengan al ESP32 en Reset (EN=0)
                esp_ser = serial.Serial()
                esp_ser.port = esp_port
                esp_ser.baudrate = BAUD_ESP32
                esp_ser.timeout = 0.5
                esp_ser.dtr = False
                esp_ser.rts = False
                esp_ser.open()

                # Pulso breve de reset limpio para arrancar main.py desde cero
                esp_ser.rts = True
                time.sleep(0.1)
                esp_ser.rts = False

                # Deshabilitar HUPCL en Linux para que cerrar el puerto (Ctrl+C) NO reinicie el ESP32
                try:
                    import termios
                    attrs = termios.tcgetattr(esp_ser.fileno())
                    attrs[2] = attrs[2] & ~termios.HUPCL
                    termios.tcsetattr(esp_ser.fileno(), termios.TCSANOW, attrs)
                except Exception:
                    pass

                write_lock = threading.Lock()
                with esp_ser:
                    t_ctrl = threading.Thread(
                        target=hilo_control_remoto,
                        args=(esp_ser, write_lock, stop_event),
                        daemon=True,
                    )
                    t_ctrl.start()
                    try:
                        while not stop_event.is_set():
                            raw_line = esp_ser.readline().decode("utf-8", errors="ignore").strip()
                            if not raw_line:
                                continue

                            print(f"[ESP32] {raw_line}")

                            # 1. Cuando el sensor de longitud/altura detecta un paquete -> abre ventana de escaneo USB
                            if "PAQUETE #" in raw_line and "DETECTADO" in raw_line:
                                manager.abrir_ventana()

                            # 2. Cuando el ESP32 emite el JSON de medidas -> fusionar con el código USB y enviar a Azure
                            elif raw_line.startswith("TELEMETRY_JSON:"):
                                json_str = raw_line.split("TELEMETRY_JSON:", 1)[1].strip()
                                try:
                                    payload = json.loads(json_str)
                                except json.JSONDecodeError:
                                    print("[WARN] JSON inválido recibido desde ESP32.")
                                    continue

                                payload.setdefault("TargetAgencyID", DEFAULT_AGENCY_ID)
                                payload["SourceDevice"] = "RPi-USB-Gateway+ESP32"
                                if float(payload.get("WeightKg", 0)) <= 0.0:
                                    payload["WeightKg"] = 0.01
                                # Evitar rechazo HTTP 422 si un sensor lateral falla momentáneamente (0.0)
                                for dim_key in ("LengthCm", "WidthCm", "HeightCm"):
                                    if float(payload.get(dim_key, 0)) <= 1.0:
                                        payload[dim_key] = 10.0

                                codigo_usb = manager.cerrar_y_obtener_consenso()
                                enviar_desde_rpi = True
                                if codigo_usb:
                                    payload["GuideID"] = codigo_usb
                                elif str(payload.get("GuideID", "")).startswith("GUIA-AUTO-"):
                                    res_manual = manager.esperar_escaneo_manual(payload)
                                    if res_manual is None:
                                        enviar_desde_rpi = False
                                    else:
                                        payload["GuideID"] = res_manual

                                if enviar_desde_rpi:
                                    print(f"📦 [FUSIÓN RPi] Enviando a Azure: {json.dumps(payload)}")
                                    enviar_a_azure(payload)
                                # Limpiar paquete de memoria inmediatamente tras enviarlo a la nube
                                del payload
                                manager.capturas.clear()
                                gc.collect()
                    finally:
                        # Enviar CMD:STOP antes de que 'with esp_ser' cierre el puerto
                        try:
                            with write_lock:
                                esp_ser.write(b"CMD:STOP\n")
                                esp_ser.flush()
                            time.sleep(0.15)
                        except Exception:
                            pass

            except serial.SerialException as e:
                print(f"⚠️ [USB RECONECTANDO] Puerto ocupado o desconectado ({e}). Reintentando en 2s...")
                time.sleep(2.0)

    except KeyboardInterrupt:
        print("\n[RPi] Gateway detenido por el usuario. Deteniendo banda en ESP32...")
        try:
            if 'esp_ser' in locals() and esp_ser.is_open:
                esp_ser.write(b"CMD:STOP\n")
                time.sleep(0.1)
        except Exception:
            pass
    finally:
        stop_event.set()


if __name__ == "__main__":
    main()
