"""Balanceador de carga (Clase 6):   python3 balanceador.py
Reparte las solicitudes entre las dos instancias del gateway (round robin) y, si una se cae,
sigue con la otra. Cuando la instancia vuelve, la reincorpora.
  POST /solicitudes, GET /solicitudes/<op>  -> reenviados a una instancia
  GET  /instancias                          -> [{'url': ..., 'activa': true/false}, ...]"""
import threading
import time

from cfg import CFG
from mini import App, ServicioNoDisponible, error, llamar_servicio

app = App('balanceador')
INSTANCIAS = ['http://127.0.0.1:%d' % CFG['puertos'][k] for k in ('gateway', 'gateway2')]
ACTIVA = {u: True for u in INSTANCIAS}
_m = threading.Lock()
_turno = [0]


def siguiente():
    """Devuelve la URL de la proxima instancia ACTIVA en orden round robin, o None si no hay ninguna."""
    # busca la siguiente activa
    with _m:
        for k in range(len(INSTANCIAS)):
            i = (_turno[0] + k) % len(INSTANCIAS)
            u = INSTANCIAS[i]
            if ACTIVA[u]:
                _turno[0] = (i + 1) % len(INSTANCIAS)
                return u
    return None


def reenviar(metodo, ruta, cuerpo, clave):
    """Manda la solicitud a una instancia (llamar_servicio con el encabezado X-Clave). Si la instancia no responde
    (ServicioNoDisponible) la marca inactiva y prueba con la siguiente. Si ninguna responde: error 503."""
    # prueba instancias hasta que una responda
    for _ in range(len(INSTANCIAS)):
        u = siguiente()
        if u is None:
            break
        try:
            return llamar_servicio(u + ruta, metodo, cuerpo, 8, {'X-Clave': clave})
        except ServicioNoDisponible:
            with _m:
                ACTIVA[u] = False
    return error(503, 'sin_instancias', 'no hay gateways disponibles')


def vigilar():
    """Hilo de fondo: cada 1 s revisa las instancias INACTIVAS (GET /salud) y reactiva las que responden 200."""
    # revisa las caidas cada 1 s
    while True:
        with _m:
            caidas = [u for u in INSTANCIAS if not ACTIVA[u]]
        for u in caidas:
            try:
                codigo, _ = llamar_servicio(u + '/salud', 'GET', None, 1)
            except ServicioNoDisponible:
                continue
            if codigo == 200:
                with _m:
                    ACTIVA[u] = True
        time.sleep(1)


# ------------------------------------------------------------------ lo de abajo ya viene resuelto
@app.get('/salud')
def salud(s):
    return 200, {'servicio': 'balanceador', 'ok': True}


@app.get('/instancias')
def instancias(s):
    with _m:
        return 200, [{'url': u, 'activa': ACTIVA[u]} for u in INSTANCIAS]


@app.post('/solicitudes')
def crear(s):
    return reenviar('POST', '/solicitudes', s.cuerpo, s.encabezados.get('x-clave', ''))


@app.get('/solicitudes/<op>')
def ver(s):
    return reenviar('GET', '/solicitudes/' + s.parametros['op'], None, s.encabezados.get('x-clave', ''))


if __name__ == '__main__':
    threading.Thread(target=vigilar, daemon=True).start()
    app.ejecutar(CFG['puertos']['balanceador'])
