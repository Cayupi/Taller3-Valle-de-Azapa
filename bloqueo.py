"""Bloqueo por clave: las funciones que usan la misma clave se ejecutan de a una.
Claves distintas pueden ejecutarse a la vez.

OJO con el interbloqueo (deadlock): si una operacion necesita varias claves y dos operaciones las piden
en distinto orden ([a, b] y [b, a]), cada una puede quedarse esperando a la otra para siempre."""
import threading

_candados = {}
_maestro = threading.Lock()   # protege el diccionario _candados mientras se crean candados nuevos


def _candado(clave):
    with _maestro:
        if clave not in _candados:
            _candados[clave] = threading.Lock()
        return _candados[clave]


def con_bloqueos(claves, funcion):
    """Toma TODAS las claves de la lista y recien ahi ejecuta funcion(). Devuelve lo que ella devuelva.
    Dos llamadas con claves en distinto orden no deben quedarse trabadas entre si."""
    # 1. Quita claves repetidas y ordenalas (el orden fijo evita el interbloqueo).
    # 2. Toma el candado de cada clave en ese orden (con _candado(clave)) y ejecuta funcion().
    # 3. Suelta los candados al terminar, aunque funcion() lance un error (try/finally).

    locks_tomados = []
    try:
        # Elimina duplicados introduciéndolas a un set y los ordena en un arreglo

        # Adquiere los locks
        for clave in sorted(set(claves)):
            lock = _candado(clave)
            lock.acquire()
            locks_tomados.append(lock)
        return funcion()
    finally:
        # Libera los locks en orden inverso
        # for i in range(len(claves_ordenadas) - 1, -1, -1):
        #     _candado(claves_ordenadas[i]).release()
        for lock in reversed(locks_tomados):
            lock.release()
