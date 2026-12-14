"""El orquestador de la saga:   python3 orquestador.py
Recibe solicitudes (POST /sagas), ejecuta los pasos de CFG['pasos'] llamando a los servicios,
compensa si algo falla, guarda una bitacora en disco y avisa cada evento por WebSocket (/ws).

Reglas de la saga (iguales para todos los proyectos):
  * Cada llamada a un servicio usa el timeout CFG['timeout_paso'].  Resultado de una llamada:
      'OK' (codigo 200) | 'RECHAZO' (el servicio respondio otro codigo) | 'SIN_RESPUESTA' (timeout o caido)
  * Pasos 'reservar' (compensables): si fallan, se compensa lo ya hecho en orden inverso.
    Si fallo por SIN_RESPUESTA tambien se compensa ESE paso (no sabemos si alcanzo a ejecutarse).
  * Paso pivote ('emitir'): una sola llamada. Si falla, se compensan los pasos anteriores.
  * Ultimo paso ('notificar'): se reintenta hasta CFG['reintentos_final'] veces esperando
    CFG['espera_reintento'] segundos. Si no se logra, la saga termina COMPLETADA_SIN_NOTIFICAR.
  * Las compensaciones se reintentan (hasta CFG['reintentos_comp'] veces) hasta lograrlas.
  * Estado final:  COMPLETADA | COMPENSADA (fallo del paso 1 en adelante) | RECHAZADA (fallo del paso 0)
"""
import json
import os
import threading
import time

from cfg import CAMPO_OP, CAMPO_REC, CAMPO_SOL, CFG, DATOS, ruta, url
from mini import App, ServicioNoDisponible, error, llamar_servicio

app = App('orquestador')
RUTA_BIT = os.path.join(DATOS, 'bitacora.log')
SAGAS = {}            # id de operacion -> saga (diccionario, ver nueva_saga)
EVENTOS = []          # todos los eventos, en orden (cada uno lleva su 'seq')
SEQ = 0               # ultimo numero de secuencia usado
CERROJO = threading.RLock()   # protege SEQ, EVENTOS, la bitacora y los envios por WebSocket


def nueva_saga(op, solicitante, recursos):
    return {'op': op, 'solicitante': solicitante, 'recursos': recursos, 'estado': 'EN_CURSO',
            'fallo': None, 'incierto': False, 'motivo': None,
            'pasos': [{'nombre': p['nombre'], 'estado': 'PENDIENTE'} for p in CFG['pasos']]}


def resumen(s):
    return {'op': s['op'], 'estado': s['estado'], 'motivo': s['motivo'],
            'pasos': [{'nombre': p['nombre'], 'estado': p['estado']} for p in s['pasos']]}


def anotar(entrada):
    """Gancho: agrega datos a cada evento antes de escribirlo (lo usa el modulo extra)."""
    pass


def hablar(i, accion, cuerpo):
    """Hace la llamada HTTP al servicio i. Devuelve (codigo, datos). Lanza ServicioNoDisponible."""
    codigo, datos = llamar_servicio(url(i, ruta(i, accion)), 'POST', cuerpo, espera=CFG['timeout_paso'])
    return codigo, datos


# ------------------------------------------------------------------ bitacora y WebSocket
def registrar(evento):
    """Agrega un evento a la bitacora y lo difunde. evento es un dict con al menos 'tipo' y 'op'."""
    # Usa CERROJO para garantizar orden estricto entre disco, memoria y WebSocket
    global SEQ
    with CERROJO:
        # Incrementa el numero de secuencia global y arma el evento con marca de tiempo
        SEQ += 1
        entrada = dict(evento, seq=SEQ, t=time.time())
        anotar(entrada)
        # Crea el directorio de datos si no existe y escribe el evento en formato JSONL
        os.makedirs(os.path.dirname(RUTA_BIT), exist_ok=True)
        with open(RUTA_BIT, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entrada, ensure_ascii=False) + '\n')
            # flush() y os.fsync() aseguran persistencia real en disco ante caidas abruptas (os._exit)
            f.flush()
            os.fsync(f.fileno())
        # Guarda el evento en memoria y lo transmite en tiempo real a todas las pantallas conectadas
        EVENTOS.append(entrada)
        difundir(entrada)
        return entrada


def difundir(entrada):
    """Manda el evento a todas las pantallas conectadas por WebSocket."""
    # Recorre las conexiones WebSocket abiertas y envia el evento serializado
    for conexion in app.conexiones():
        conexion.enviar(entrada)


def al_conectar(conexion):
    """Se llama cuando una pantalla se conecta a /ws.  conexion.consulta trae lo que vaya despues del ?"""
    # Se ejecuta bajo CERROJO para evitar perder eventos nuevos mientras la pantalla se sincroniza
    with CERROJO:
        # Envia el estado inicial con el resumen de todas las sagas actuales
        conexion.enviar({
            'tipo': 'estado',
            'seq': SEQ,
            'sagas': [resumen(s) for s in SAGAS.values()]
        })
        # Si el cliente reconecto enviando desde=N, reenvia solo los eventos posteriores a N en orden
        desde = conexion.consulta.get('desde')
        if desde is not None:
            try:
                n = int(desde)
                for ev in EVENTOS:
                    if ev['seq'] > n:
                        conexion.enviar(ev)
            except ValueError:
                # Ignora parametros 'desde' no numericos sin cortar la conexion
                pass

# ------------------------------------------------------------------ la saga
def llamar_paso(s, n, accion):
    """Ejecuta la accion ('reservar', 'liberar', 'emitir' o 'notificar') del paso n de la saga s.
    Devuelve 'OK', 'RECHAZO' o 'SIN_RESPUESTA' segun las reglas de arriba."""
    # El servicio del paso es CFG['pasos'][n]['servicio'].
    i = CFG['pasos'][n]['servicio']

    # El cuerpo es {CAMPO_OP: s['op'], CAMPO_REC: [s['recursos'][min(n, 2)]]}.
    cuerpo = {CAMPO_OP: s['op'], CAMPO_REC: [s['recursos'][min(n,2)]]}
    
    # Llama con hablar(i, accion, cuerpo).
    try:
        codigo, _ = hablar(i, accion, cuerpo)
    
    # ServicioNoDisponible -> 'SIN_RESPUESTA'.
    except ServicioNoDisponible:
        return 'SIN_RESPUESTA'

    #  Codigo 200 -> 'OK'.  Cualquier otro codigo -> 'RECHAZO'.
    return 'OK' if codigo == 200 else 'RECHAZO'


def correr_saga(s):
    """Lleva la saga hasta un estado final. Tambien sirve para RETOMAR una saga a medias (ver recuperar):
    no repitas los pasos que ya estan OK, y si ya hay un fallo registrado (s['fallo']) sigue con la compensacion."""
    
    # Reprocesar sagas ya finalizadas
    if s['estado'] != 'EN_CURSO': return
    
    # FASE 1 (solo si s['fallo'] es None):
    if s['fallo'] is None:

        # recorre los pasos en orden;
        for n, paso in enumerate(CFG['pasos']):

            # salta los que ya estan 'OK'
            if s['pasos'][n]['estado'] == 'OK':
                continue

            accion = paso['accion']
            resultado = 'RECHAZO'

            # Intentos: el último paso (reintentable) hasta CFG['reintentos_final'] veces
            intentos = CFG['reintentos_final'] if paso.get('reintentable') else 1
            for intento in range(intentos):
                
                # Antes de cada paso registra {'tipo': 'paso_intento', ...}
                registrar({'tipo': 'paso_intento', 'op': s['op'], 'paso': n,
                        'nombre': paso['nombre'], 'accion': accion, 'intento': intento + 1})
                
                # DAR PASO
                resultado = llamar_paso(s, n, accion)

                # los demas, uno solo. Si da 'OK':
                if resultado == 'OK':
                    # marca el paso OK
                    s['pasos'][n]['estado'] = 'OK'
                    # y registra 'paso_ok'.
                    registrar({'tipo': 'paso_ok', 'op': s['op'], 'paso': n})
                    break

                if intento + 1 < intentos:
                    # con time.sleep(CFG['espera_reintento']);
                    time.sleep(CFG['espera_reintento'])                     

            # Si falla un paso reintentable: estado COMPLETADA_SIN_NOTIFICAR y termina.
            if resultado != 'OK' and paso.get('reintentable'):
                s['estado'] = 'COMPLETADA_SIN_NOTIFICAR'
                registrar({'tipo': 'fin', 'op': s['op'], 'estado': s['estado']})
                return

            # Si falla otro: guarda s['fallo']=n, s['incierto']=(resultado == 'SIN_RESPUESTA'), s['motivo'],
            if resultado != 'OK':
                s['fallo'] = n
                s['incierto'] = resultado == 'SIN_RESPUESTA'
                s['motivo'] = resultado
                # registra 'paso_fallo' (con 'paso', 'motivo' e 'incierto')
                registrar({'tipo': 'paso_fallo', 'op': s['op'],
                            'paso': n, 'motivo': s['motivo'], 'incierto': s['incierto']})
                # y pasa a la fase 2.
                break
        
        # Si todos dan OK: estado COMPLETADA.
        else:
            s['estado'] = 'COMPLETADA'
            registrar({'tipo': 'fin', 'op': s['op'], 'estado': s['estado']})
            return
    
    # FASE 2 (compensacion):
    if s['fallo'] is not None:
        # desde el paso fallado hacia atras,
        for n in range(s['fallo'], -1, -1):
            # los pasos que estan OK
            debe_compensar = s['pasos'][n]['estado'] == 'OK'

            # y tambien el fallado si s['incierto'].
            debe_compensar = debe_compensar or (n == s['fallo'] and s['incierto'])
            
            if not debe_compensar:
                continue

            # compensa (accion = pasos[n]['compensa'])
            accion = CFG['pasos'][n]['compensa']

            # Cada compensacion se reintenta
            for intento in range(CFG['reintentos_comp']):

                # DAR PASO
                resultado = llamar_paso(s, n, accion)

                # hasta 'OK';
                if resultado == 'OK':
                    # luego marca 'COMPENSADO' y registra 'comp_ok'.
                    s['pasos'][n]['estado'] = 'COMPENSADO'
                    registrar({'tipo': 'comp_ok', 'op': s['op'], 'paso': n})
                    break

                # (CFG['reintentos_comp'], con espera)
                if intento + 1 < CFG['reintentos_comp']:
                    time.sleep(CFG['espera_reintento'])

    # Estado final: RECHAZADA si fallo el paso 0, COMPENSADA en otro caso.
    s['estado'] = 'RECHAZADA' if s['fallo'] == 0 else 'COMPENSADA'
    
    # AL TERMINAR: s['estado'] = el estado final y registra {'tipo': 'fin', 'op': ..., 'estado': ...}.
    registrar({'tipo': 'fin', 'op': s['op'], 'estado': s['estado']})


def recuperar():
    """Se llama al arrancar. Lee la bitacora (si existe), reconstruye SAGAS, SEQ y EVENTOS, y vuelve a
    lanzar (en hilos) las sagas que quedaron a medias."""
    global SEQ
    if not os.path.exists(RUTA_BIT):
        return

    with CERROJO:
        SAGAS.clear()
        EVENTOS.clear()
        SEQ = 0

        # 1. Si no existe RUTA_BIT no hay nada que hacer. Si existe,...
        with open(RUTA_BIT, 'r', encoding='utf-8') as bitacora:
            
            # lee cada linea
            for linea in bitacora:
                try:
                    entrada = json.loads(linea)
                except json.JSONDecodeError:
                    # ignora una linea cortada al final: json invalido
                    continue

                # Cada entrada va a EVENTOS
                EVENTOS.append(entrada)
                if isinstance(entrada.get('seq'), int):
                    # y SEQ = el mayor 'seq' visto.
                    SEQ = max(SEQ, entrada['seq'])

                tipo = entrada.get('tipo')
                op = entrada.get('op')

                # 2. Reconstruye cada saga siguiendo los eventos:
                
                # 'inicio' (usa nueva_saga con 'solicitante', 'recursos')
                if tipo == 'inicio':
                    s = nueva_saga(op, entrada.get('solicitante'), entrada.get('recursos'))
                    SAGAS[op] = s
                elif op not in SAGAS:
                    continue

                s = SAGAS[op]
                
                # 'paso_ok' -> paso OK,
                if tipo == 'paso_ok':
                    n = entrada.get('paso')
                    if isinstance(n, int) and 0 <= n < len(s['pasos']):
                        s['pasos'][n]['estado'] = 'OK'
                
                # 'paso_fallo' -> paso FALLO
                elif tipo == 'paso_fallo':
                    n = entrada.get('paso')
                    # y s['fallo'], s['incierto'], s['motivo'] 
                    if isinstance(n, int) and 0 <= n < len(s['pasos']):
                        s['pasos'][n]['estado'] = 'FALLO'
                        s['fallo'] = n
                        s['incierto'] = entrada.get('incierto', False)
                        s['motivo'] = entrada.get('motivo')
                
                # 'comp_ok' -> paso COMPENSADO,
                elif tipo == 'comp_ok':
                    n = entrada.get('paso')
                    if isinstance(n, int) and 0 <= n < len(s['pasos']):
                        s['pasos'][n]['estado'] = 'COMPENSADO'
                
                # 'fin' -> s['estado'].
                elif tipo == 'fin':
                    s['estado'] = entrada.get('estado', s['estado'])
        # 3. Para cada saga que siga EN_CURSO...
        sagas_en_curso = [s for s in SAGAS.values() if s['estado'] == 'EN_CURSO']

    # lanza threading.Thread(target=correr_saga, args=(s,)).
    for s in sagas_en_curso:
        threading.Thread(target=correr_saga, args=(s,), daemon=True).start()


# ------------------------------------------------------------------ lo de abajo ya viene resuelto
@app.get('/salud')
def salud(s):
    return 200, {'servicio': 'orquestador', 'ok': True, 'sagas': len(SAGAS)}


@app.post('/sagas')
def crear(s):
    c = s.cuerpo or {}
    op, sol, rec = c.get(CAMPO_OP), c.get(CAMPO_SOL), c.get(CAMPO_REC)
    if not (isinstance(op, str) and op and isinstance(sol, str) and sol and isinstance(rec, list)
            and len(rec) == 3 and all(isinstance(r, str) and r for r in rec)):
        return error(400, 'solicitud_invalida', 'se necesita %s, %s y %s (lista de 3)' % (CAMPO_OP, CAMPO_SOL, CAMPO_REC))
    with CERROJO:
        if op in SAGAS:                                 # mismo id: es la misma solicitud, no se repite
            return 200, resumen(SAGAS[op])
        saga = nueva_saga(op, sol, rec)
        SAGAS[op] = saga
        registrar({'tipo': 'inicio', 'op': op, 'solicitante': sol, 'recursos': rec})
    threading.Thread(target=correr_saga, args=(saga,), daemon=True).start()
    return 202, resumen(saga)


@app.get('/sagas/<op>')
def ver(s):
    saga = SAGAS.get(s.parametros['op'])
    return (200, resumen(saga)) if saga else error(404, 'saga_no_existe', 'no existe esa operacion')


@app.get('/sagas')
def listar(s):
    return 200, [resumen(x) for x in SAGAS.values()]


app.websocket('/ws', al_conectar)


if __name__ == '__main__':
    try:
        recuperar()
    except NotImplementedError:
        print('AVISO: recuperar() todavia no esta implementada; el orquestador arranca sin recuperar la bitacora', flush=True)
    app.ejecutar(CFG['puertos']['orquestador'])
