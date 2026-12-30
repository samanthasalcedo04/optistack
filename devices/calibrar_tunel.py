# ==============================================================================
# OPTISTACK 3D - CALIBRADOR INTEGRAL DE LONGITUD Y PESO (ESP32 / MICROPYTHON)
# Uso: Ejecutar directamente en Thonny con la banda alimentada y el túnel vacío.
# Mide para 3 paquetes de prueba:
#   1. Pasos reales -> calcula CM_POR_REV exacto para el Largo.
#   2. Perfil de delta HX711 cada 4 cm en tránsito -> detecta en qué cm exacto
#      queda centrado el paquete sobre la báscula y calcula FACTOR_ESCALA.
# ==============================================================================

import machine
import time

# PINES (idénticos a firmware_dimensionador.py)
STEP_PIN = machine.Pin(4, machine.Pin.OUT)
DIR_PIN  = machine.Pin(15, machine.Pin.OUT)
MOTOR_DIRECTION = 0

DT_PIN  = machine.Pin(14, machine.Pin.IN, machine.Pin.PULL_UP)
SCK_PIN = machine.Pin(13, machine.Pin.OUT, value=0)

TRIG_H = machine.Pin(23, machine.Pin.OUT)
ECHO_H = machine.Pin(34, machine.Pin.IN)

STEPS_PER_REV   = 3200
DELAY_US        = 500
PASOS_POR_CICLO = 50

UMBRAL_DETECCION           = 3.0
LECTURAS_ENTRADA_CONFIRMAR = 4
LECTURAS_VACIO_PARA_CERRAR = 25


def dar_pasos(n, delay_us=DELAY_US):
    for _ in range(n):
        STEP_PIN.value(1)
        time.sleep_us(delay_us)
        STEP_PIN.value(0)
        time.sleep_us(delay_us)


def leer_raw_hx711(timeout_ms=150):
    SCK_PIN.value(0)
    t0 = time.ticks_ms()
    while DT_PIN.value() == 1:
        if time.ticks_diff(time.ticks_ms(), t0) > timeout_ms:
            return None
        time.sleep_us(200)

    count = 0
    for _ in range(24):
        SCK_PIN.value(1)
        time.sleep_us(1)
        count = (count << 1) | DT_PIN.value()
        SCK_PIN.value(0)
        time.sleep_us(1)

    SCK_PIN.value(1)
    time.sleep_us(1)
    SCK_PIN.value(0)
    time.sleep_us(1)

    if count & 0x800000:
        count -= 0x1000000
    return count


def mediana_raw_hx711(n=7):
    STEP_PIN.value(0)
    time.sleep_ms(140)
    vals = []
    for _ in range(n):
        r = leer_raw_hx711(timeout_ms=150)
        if r is not None:
            vals.append(r)
    if not vals:
        return None
    vals.sort()
    return vals[len(vals) // 2]


def medir_distancia_h():
    TRIG_H.value(0)
    time.sleep_us(3)
    TRIG_H.value(1)
    time.sleep_us(12)
    TRIG_H.value(0)

    start = time.ticks_us()
    while ECHO_H.value() == 0:
        if time.ticks_diff(time.ticks_us(), start) > 20000:
            return 0.0

    t1 = time.ticks_us()
    while ECHO_H.value() == 1:
        if time.ticks_diff(time.ticks_us(), t1) > 30000:
            return 0.0

    t2 = time.ticks_us()
    return round((time.ticks_diff(t2, t1) * 0.0343) / 2.0, 1)


def main():
    DIR_PIN.value(MOTOR_DIRECTION)
    SCK_PIN.value(0)
    time.sleep_ms(200)

    print("======================================================")
    print("  OPTISTACK 3D - CALIBRADOR DE LONGITUD Y BÁSCULA")
    print("======================================================")
    print("[1/2] Calibrando altura base y tara en vacío...")
    time.sleep(1.0)

    hs = []
    for _ in range(10):
        d = medir_distancia_h()
        if d > 5.0:
            hs.append(d)
        time.sleep_ms(40)
    if not hs:
        print("[ERROR] El sensor de altura H no responde.")
        return
    hs.sort()
    base_h = hs[len(hs) // 2]

    tara_inicial = mediana_raw_hx711(12)
    if tara_inicial is None:
        print("[ERROR] El sensor HX711 no responde.")
        return

    # Mover la banda vacía brevemente para medir tara con la lona asentada
    dar_pasos(6000)
    tara_banda = mediana_raw_hx711(12) or tara_inicial

    print("  -> Altura base (H): {:.1f} cm".format(base_h))
    print("  -> Tara estática  : {:.0f}".format(tara_inicial))
    print("  -> Tara tras mover: {:.0f} (diff={:.0f})".format(tara_banda, tara_banda - tara_inicial))

    cm_rev_ref = 4.36
    resultados = []

    for idx in range(1, 4):
        print("\n------------------------------------------------------")
        largo_txt = input("Paquete {} - LARGO REAL en cm (ej. 21): ".format(idx)).strip()
        peso_txt = input("Paquete {} - PESO REAL en gramos (ej. 700, 850, 1600): ".format(idx)).strip()
        largo_real = float(largo_txt.replace(",", "."))
        peso_real_g = float(peso_txt.replace(",", "."))

        tara_actual = mediana_raw_hx711(8) or tara_banda
        print("  -> Banda en marcha! Pasa el Paquete {} por el túnel ahora...".format(idx))

        paquete_activo = False
        consec_paq = 0
        consec_vacio = 0
        pasos_en_paquete = 0

        # Fase 1: Esperar entrada y medir pasos de largo
        while True:
            dar_pasos(PASOS_POR_CICLO)
            d = medir_distancia_h()
            if d > 0.0 and d <= (base_h - UMBRAL_DETECCION):
                consec_paq += 1
                consec_vacio = 0
                if consec_paq >= LECTURAS_ENTRADA_CONFIRMAR and not paquete_activo:
                    paquete_activo = True
                    pasos_en_paquete = LECTURAS_ENTRADA_CONFIRMAR * PASOS_POR_CICLO
                    print("  >> Paquete {} detectado, midiendo largo...".format(idx))
            else:
                if paquete_activo:
                    consec_vacio += 1
                consec_paq = 0

            if paquete_activo:
                pasos_en_paquete += PASOS_POR_CICLO
                if consec_vacio >= LECTURAS_VACIO_PARA_CERRAR:
                    break

        pasos_reales = max(1, pasos_en_paquete - (LECTURAS_VACIO_PARA_CERRAR * PASOS_POR_CICLO))
        cm_rev_i = round((largo_real / pasos_reales) * STEPS_PER_REV, 3)
        cm_paso_aprox = cm_rev_i / STEPS_PER_REV
        print("  -> Pasos reales = {}  ==>  CM_POR_REV estimado = {:.3f}".format(pasos_reales, cm_rev_i))

        # Fase 2: Barrido de báscula cada 4 cm hasta 44 cm después del sensor H
        print("  -> Escaneando báscula cada 4 cm (hasta 44 cm):")
        pasos_4cm = max(PASOS_POR_CICLO, (int(4.0 / cm_paso_aprox) // PASOS_POR_CICLO) * PASOS_POR_CICLO)
        max_abs_delta = -1
        max_delta = 0
        pico_cm = 0.0

        for step_cm in range(4, 48, 4):
            dar_pasos(pasos_4cm)
            raw_m = mediana_raw_hx711(6)
            if raw_m is not None:
                delta = raw_m - tara_actual
                print("     @{:2d} cm -> raw={:8.0f} | delta={:8.0f}".format(step_cm, raw_m, delta))
                if abs(delta) > max_abs_delta:
                    max_abs_delta = abs(delta)
                    max_delta = delta
                    pico_cm = step_cm

        factor_i = max_delta / peso_real_g if peso_real_g > 0 else 0.0
        print("  ==> Pico Paquete {}: @{:.0f} cm | Delta={:.0f} | Factor={:.2f}".format(
            idx, pico_cm, max_delta, factor_i))

        resultados.append((largo_real, pasos_reales, cm_rev_i, peso_real_g, pico_cm, max_delta))

    STEP_PIN.value(0)

    cm_rev_final = sum(r[2] for r in resultados) / len(resultados)
    pico_cm_final = sum(r[4] for r in resultados) / len(resultados)

    # Ajuste óptimo de FACTOR_ESCALA (delta = FACTOR * peso_g)
    num = sum(r[5] * r[3] for r in resultados)
    den = sum(r[3] * r[3] for r in resultados)
    factor_final = (num / den) if den > 0 else 1.0

    print("\n======================================================")
    print("  RESULTADOS DE CALIBRACIÓN (COPIAR EN main.py)")
    print("======================================================")
    print("  CM_POR_REV    = {:.2f}".format(cm_rev_final))
    print("  DIST_BASCULA  = {:.1f} cm (donde cayó el pico)".format(pico_cm_final))
    print("  FACTOR_ESCALA = {:.2f}".format(factor_final))
    print("------------------------------------------------------")
    for i, (lr, pr, cmr, pg, pcm, dlt) in enumerate(resultados, 1):
        l_calc = pr * (cm_rev_final / STEPS_PER_REV)
        p_calc = dlt / factor_final
        err_p = abs(p_calc - pg) / pg * 100.0
        print("  Paq {}: Largo {:.1f}->{:.1f} cm | Peso {:.0f}g->{:.0f}g (err {:.1f}%)".format(
            i, lr, l_calc, pg, p_calc, err_p))
    print("======================================================")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        STEP_PIN.value(0)
        print("\nCalibración detenida.")
