# Valle de Azapa: paquete turístico

Todo el contrato (rutas, campos, puertos, capacidades) vive en `config.json`: **no lo edites**.

## Cómo se corre

    python3 iniciar.py     # levanta todo y lo reinicia si algo se cae
    python3 prueba.py      # verificador automático; escribe salida.txt

## Archivos que debes completar (busca `TODO`)

- `bloqueo.py`, `servicio.py` (los 3 servicios son el mismo programa)
- `orquestador.py`, `gateway.py`
- `balanceador.py` (módulo extra: Balanceador de carga con dos instancias del gateway)

Al terminar, **agrega al final de este README** los integrantes del grupo, el reparto de tareas y la comparación teórica pedida en el enunciado técnico.

Los demás archivos ya vienen resueltos y no se modifican (`mini.py`, `almacen.py`, `cfg.py`, `wscliente.py`, `pantalla.py`, `cliente.py`, `iniciar.py`, `prueba.py`).

## Servicios

| id | puerto | ruta base | BD | capacidad |
|---|---|---|---|---|
| guia | 4101 | /guias | kv | 4 |
| vehiculo | 4102 | /vehiculos | sql | 3 |
| alojamiento | 4103 | /alojamientos | kv | 4 |


*CANEPA VILLEGAS, TIARA: Implementación de los servicios de dominio y control de concurrencia mediante ordenamiento de candados, garantizando operaciones atómicas todo o nada, idempotencia y prevención de interbloqueos.
*ÁLVAREZ VARGAS, MAYLING ALEXIA NAZARETH:** Implementación de la lógica de ejecución y compensación de la saga manejando reintentos ante fallos inciertos y reversión en orden inverso antes del paso pivote.
*CAYUPI ROJAS, SEBASTIÁN MATÍAS:** Implementación de la puerta de enlace con validación y autenticación y del balanceador de carga round-robin con detección y recuperación automática de fallos.
*DE MIGUEL CASTILLO, GONZALO FELIPE:** Implementación de la bitácora persistente ante caídas abruptas y difusión de eventos en tiempo real con recuperación sin huecos mediante WebSocket.

## Comparación Teórica

Esta solución utiliza una saga en vez de un proceso 2PC para asegurar la
disponibilidad y la consistencia de los datos en caso de errores. Debido a que
2PC puede resultar en bloqueos en casos donde el coordinador cae antes de dar
la respuesta de acción, se crea un único punto de fallo y le quita resiliencia
al sistema.

Una saga admite que las operaciones fallen entre fases, con la
posibilidad de que el sistema pueda recuperarse incluso si es que el
orquestador cae en medio de una operación. Esto además permite que cada
servicio cumpla los criterios ACID individualmente y no deban esperar a una
confirmación.

En el caso de que haya una partición en este sistema (se corta la red entre
orquestador y un servicio), la saga sacrifica Disponibilidad debido a que
prefiere mantener la consistencia entre los datos de los servicios. En estos
casos, la saga responde con que el servicio inalcanzable no dio respuesta.
