"""DataRetail 360 · Asistente de análisis Text-to-SQL con Gemini (prototipo EP5).

Flujo: pregunta -> Gemini genera SQL -> validador (sqlglot + allowlists) -> aprobación humana
-> ejecución en Neon (usuario SELECT-only, transacción READ ONLY, timeout, límite de filas)
-> Gemini redacta Problema/Evidencia/Hipótesis/Acción/KPI solo con los resultados
-> verificación de cifras -> registro de evidencias.

El módulo no escribe en Neon. Gemini recibe esquema, definiciones y resultados agregados;
nunca credenciales ni columnas personales (excluidas de la allowlist).
"""
from __future__ import annotations

import datetime as dt
import decimal
import json
import os
import re
import unicodedata
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify

VERSION = "2.0.0"
MODELO_POR_DEFECTO = "gemini-3.6-flash"  # configurable; se registra el modelo efectivo de la respuesta
MAX_FILAS = 200          # filas máximas devueltas por consulta
MAX_FILAS_A_GEMINI = 50  # filas máximas enviadas a Gemini para narrar
TIMEOUT_SQL = "15s"
MAX_LARGO_SQL = 6000
TIMEOUT_GEMINI_MS = 60000  # tiempo máximo por llamada a Gemini

# ---------------------------------------------------------------------------
# 1. Allowlist: tablas y columnas reales del esquema dw (verificadas en Neon 28-11-2026)
#    Excluidas a propósito: dim_cliente.nombre/email/cliente_id/ciudad_anterior (datos
#    personales), vistas vw_mart_* (la de inventario mezcla snapshots), etl_control.
# ---------------------------------------------------------------------------
ESQUEMA_PERMITIDO: dict[str, dict[str, str]] = {
    # Grano: una fila por línea de boleta. total/venta_id/venta_sk son alias de compatibilidad
    # (columnas generadas) de monto_venta/boleta_id-linea/venta_linea_sk.
    "fact_ventas": {"venta_linea_sk": "BIGINT", "boleta_id": "VARCHAR", "linea": "INT",
                    "producto_sk": "BIGINT", "cliente_sk": "BIGINT", "canal_sk": "BIGINT",
                    "sucursal_sk": "BIGINT", "fecha_sk": "INT", "hora_sk": "INT", "campana_sk": "BIGINT",
                    "cantidad": "NUMERIC", "precio_unitario": "NUMERIC", "descuento": "NUMERIC",
                    "monto_bruto": "NUMERIC", "monto_venta": "NUMERIC", "run_id": "TEXT",
                    "total": "NUMERIC", "venta_id": "VARCHAR", "venta_sk": "BIGINT"},
    "fact_devoluciones": {"devolucion_sk": "BIGINT", "devolucion_id": "VARCHAR", "venta_linea_sk": "BIGINT",
                          "producto_sk": "BIGINT", "cliente_sk": "BIGINT", "canal_sk": "BIGINT",
                          "sucursal_sk": "BIGINT", "fecha_sk": "INT", "cantidad": "NUMERIC",
                          "monto": "NUMERIC", "motivo": "TEXT", "run_id": "TEXT", "venta_sk": "BIGINT"},
    "fact_inventario": {"inventario_sk": "BIGINT", "producto_sk": "BIGINT", "bodega_sk": "BIGINT",
                        "fecha_sk": "INT", "stock_disponible": "NUMERIC", "stock_reservado": "NUMERIC",
                        "punto_reorden": "NUMERIC", "bajo_reorden": "BOOLEAN", "sin_stock": "BOOLEAN",
                        "run_id": "TEXT", "cantidad_disponible": "NUMERIC", "cantidad_reservada": "NUMERIC"},
    "fact_campanas": {"campana_cobertura_sk": "BIGINT", "campana_sk": "BIGINT", "producto_sk": "BIGINT",
                      "canal_sk": "BIGINT", "fecha_sk": "INT", "descuento_pct": "NUMERIC", "run_id": "TEXT"},
    "dim_fecha": {"fecha_sk": "INT", "fecha": "DATE", "anio": "INT", "mes": "INT", "dia": "INT",
                  "trimestre": "INT", "nombre_mes": "TEXT", "anio_mes": "TEXT", "dia_semana": "INT",
                  "nombre_dia": "TEXT", "es_fin_de_semana": "BOOLEAN"},
    "dim_hora": {"hora_sk": "INT", "hora": "TEXT", "franja": "TEXT"},
    "dim_producto": {"producto_sk": "BIGINT", "producto_id": "VARCHAR", "nombre": "TEXT", "marca": "TEXT",
                     "categoria": "TEXT", "proveedor_sk": "BIGINT", "precio_lista": "NUMERIC",
                     "version": "INT", "fecha_inicio": "TIMESTAMPTZ", "fecha_fin": "TIMESTAMPTZ",
                     "es_vigente": "BOOLEAN", "vigencia_desde": "TIMESTAMPTZ", "vigencia_hasta": "TIMESTAMPTZ",
                     "es_actual": "BOOLEAN"},
    "dim_proveedor": {"proveedor_sk": "BIGINT", "proveedor_id": "VARCHAR", "nombre": "TEXT", "pais": "TEXT"},
    "dim_canal": {"canal_sk": "BIGINT", "canal_id": "VARCHAR", "canal_nombre": "VARCHAR"},
    "dim_sucursal": {"sucursal_sk": "BIGINT", "sucursal_id": "VARCHAR", "nombre": "TEXT",
                     "ciudad": "TEXT", "region": "TEXT"},
    "dim_bodega": {"bodega_sk": "BIGINT", "bodega_id": "VARCHAR", "nombre": "TEXT", "ciudad": "TEXT",
                   "region": "TEXT"},
    "dim_cliente": {"cliente_sk": "BIGINT", "cliente_id": "VARCHAR", "segmento": "TEXT", "region": "TEXT",
                    "ciudad_actual": "TEXT", "ciudad_anterior": "TEXT", "fecha_cambio_ciudad": "TIMESTAMPTZ"},
    "dim_campana": {"campana_sk": "BIGINT", "campana_id": "VARCHAR", "nombre": "TEXT", "tipo": "TEXT",
                    "fecha_inicio": "DATE", "fecha_fin": "DATE", "descuento_pct": "NUMERIC"},
}
ESQUEMA_SQLGLOT = {"dw": ESQUEMA_PERMITIDO}

FUNCIONES_PERMITIDAS = {
    "SUM", "COUNT", "AVG", "MIN", "MAX", "ROUND", "FLOOR", "CEIL", "ABS", "COALESCE", "NULLIF",
    "CAST", "CASE", "IF", "EXTRACT", "TIMESTAMP_TRUNC", "DATE_TRUNC", "GREATEST", "LEAST",
    "UPPER", "LOWER", "TRIM", "CONCAT", "ROW_NUMBER", "RANK", "DENSE_RANK", "LAG", "LEAD",
    "TIME_TO_STR", "STR_TO_DATE", "DATE_FROM_PARTS", "PERCENTILE_CONT", "GROUP_CONCAT",
}
OPERADORES = tuple(getattr(exp, n) for n in ("Connector", "Binary", "Unary", "Not", "Paren") if hasattr(exp, n))
NODOS_PROHIBIDOS = tuple(getattr(exp, n) for n in (
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "TruncateTable", "Command",
    "Copy", "Into", "Lock", "Set", "Transaction", "Commit", "Rollback", "Grant", "Use", "Pragma",
    "Describe", "Analyze", "LoadData", "Kill", "Refresh", "Cache", "Uncache") if hasattr(exp, n))

# ---------------------------------------------------------------------------
# 2. Diccionario semántico: definiciones verificadas contra el modelo DAX conciliado
# ---------------------------------------------------------------------------
DICCIONARIO = {
    "contexto": ("DataRetail 360 es un caso académico de retail con datos SIMULADOS. Esquema PostgreSQL "
                 "'dw' en Neon, modelo Kimball con cuatro Data Marts: Ventas, Inventario, Devoluciones y Campañas. "
                 "Grano de ventas: una fila por línea de boleta. Montos en pesos chilenos (CLP)."),
    "relaciones": [
        "fact_ventas.fecha_sk = dim_fecha.fecha_sk (fecha de VENTA)",
        "fact_ventas.hora_sk = dim_hora.hora_sk",
        "fact_ventas.producto_sk = dim_producto.producto_sk (versión SCD2 vigente al momento de la venta)",
        "fact_ventas.canal_sk = dim_canal.canal_sk",
        "fact_ventas.sucursal_sk = dim_sucursal.sucursal_sk (NULL en ventas WEB)",
        "fact_ventas.cliente_sk = dim_cliente.cliente_sk",
        "fact_ventas.campana_sk = dim_campana.campana_sk (campana_id = 'SIN_CAMPANA' si no hubo campaña)",
        "fact_devoluciones.venta_linea_sk = fact_ventas.venta_linea_sk (línea de boleta devuelta)",
        "fact_devoluciones.fecha_sk = dim_fecha.fecha_sk (fecha de DEVOLUCIÓN); también trae producto_sk, canal_sk, sucursal_sk y cliente_sk",
        "fact_inventario.producto_sk = dim_producto.producto_sk; fact_inventario.bodega_sk = dim_bodega.bodega_sk",
        "fact_inventario.fecha_sk = dim_fecha.fecha_sk (fecha del snapshot diario)",
        "fact_campanas: cobertura campaña × producto × canal × día; une con dim_campana, dim_producto, dim_canal y dim_fecha",
        "dim_producto.proveedor_sk = dim_proveedor.proveedor_sk",
    ],
    "definiciones": {
        "Venta bruta registrada (CLP)": "SUM(fact_ventas.monto_venta) (cantidad × precio − descuento por línea).",
        "Monto devuelto (CLP)": "SUM(fact_devoluciones.monto).",
        "Venta neta (CLP)": ("SUM(fact_ventas.monto_venta) − SUM(fact_devoluciones.monto). Agregar cada hecho por separado "
                             "(dos subconsultas o CTE) y luego restar; nunca hacer JOIN fila a fila que duplique montos. "
                             "Por período: ventas por su fecha_sk y devoluciones por su propia fecha_sk."),
        "Boletas (transacciones)": "COUNT(DISTINCT fact_ventas.boleta_id).",
        "Ticket promedio": "Venta neta / boletas.",
        "Unidades vendidas": "SUM(fact_ventas.cantidad).",
        "Unidades por boleta": "SUM(fact_ventas.cantidad) / COUNT(DISTINCT fact_ventas.boleta_id).",
        "Tasa de devolución": "SUM(fact_devoluciones.cantidad) / SUM(fact_ventas.cantidad), agregando cada hecho por separado.",
        "Último snapshot de inventario": ("Filas de fact_inventario con fecha_sk = (SELECT MAX(fecha_sk) FROM dw.fact_inventario). "
                                          "NUNCA sumar snapshots históricos para obtener stock actual."),
        "Stock disponible actual": "SUM(stock_disponible) sobre el último snapshot.",
        "Posiciones bajo punto de reorden": "En el último snapshot, COUNT(*) con bajo_reorden = TRUE.",
        "Posiciones sin stock": "En el último snapshot, COUNT(*) con sin_stock = TRUE.",
        "Venta con campaña": "Líneas de fact_ventas cuya campaña (dim_campana.campana_id) es distinta de 'SIN_CAMPANA'.",
        "Franja horaria": "dim_hora.franja (Madrugada, Mañana, Tarde, Noche).",
        "Precio vigente de un producto": "dim_producto con es_vigente = TRUE (SCD2: version, fecha_inicio, fecha_fin).",
    },
    "reglas_de_negocio": [
        "Canales (dim_canal.canal_nombre): 'WEB' y 'TIENDA FISICA'.",
        "fecha_sk es un entero AAAAMMDD; para filtrar por período unir con dim_fecha.",
        "Para 'últimos N días' usar como corte MAX(dim_fecha.fecha) entre las fechas con ventas, no la fecha de hoy.",
        "Agrupar productos por producto_id y mostrar nombre: dim_producto.nombre NO es único y un mismo producto_id puede tener varias versiones SCD2.",
        "dim_cliente aplica SCD3: ciudad_actual y ciudad_anterior. Segmento: Nuevo, Recurrente, Frecuente.",
        "Datos simulados: no inferir causalidad.",
        ("Rankings por tasa de devolución: filtrar unidades_vendidas > 0, ordenar con ORDER BY tasa DESC NULLS LAST "
         "(en PostgreSQL DESC pone los NULL primero), desempatar por unidades devueltas y limitar a 20 filas. "
         "Un grupo sin unidades vendidas tiene tasa NO CALCULABLE (NULL); con ventas y sin devoluciones, tasa 0."),
    ],
    "datos_disponibles": [
        "Ventas por boleta, línea, producto, canal, sucursal, cliente (segmento y ciudad), fecha, hora y campaña.",
        "Devoluciones con motivo, fecha, unidades y monto.",
        "Snapshots diarios de inventario por producto y bodega, con punto de reorden.",
        "Campañas con tipo, fechas, descuento y cobertura por producto y canal.",
    ],
    "limitaciones": [
        "No hay costos ni márgenes.",
        "No hay datos personales disponibles para el asistente (nombre, email y RUT de clientes no existen en el DW).",
        "Las tablas de control del pipeline (etl_control) no están disponibles para el asistente.",
    ],
}


def contexto_semantico() -> str:
    """Contexto textual que se envía a Gemini: solo esquema permitido y definiciones."""
    lineas = [DICCIONARIO["contexto"], "", "TABLAS Y COLUMNAS PERMITIDAS (esquema dw):"]
    for t, cols in ESQUEMA_PERMITIDO.items():
        lineas.append(f"- dw.{t}(" + ", ".join(f"{c} {ty}" for c, ty in cols.items()) + ")")
    lineas += ["", "RELACIONES:"] + [f"- {r}" for r in DICCIONARIO["relaciones"]]
    lineas += ["", "DEFINICIONES VERIFICADAS:"] + [f"- {k}: {v}" for k, v in DICCIONARIO["definiciones"].items()]
    lineas += ["", "REGLAS:"] + [f"- {r}" for r in DICCIONARIO["reglas_de_negocio"]]
    lineas += ["", "LIMITACIONES DE LOS DATOS:"] + [f"- {r}" for r in DICCIONARIO["limitaciones"]]
    return "\n".join(lineas)


def exportar_diccionario(carpeta: str | Path) -> list[Path]:
    """Escribe el diccionario semántico en JSON y Markdown (entregable)."""
    carpeta = Path(carpeta)
    carpeta.mkdir(parents=True, exist_ok=True)
    js = carpeta / "diccionario_semantico.json"
    js.write_text(json.dumps({"version": VERSION, "esquema_permitido": ESQUEMA_PERMITIDO,
                              "funciones_permitidas": sorted(FUNCIONES_PERMITIDAS), **DICCIONARIO},
                             ensure_ascii=False, indent=2), encoding="utf-8")
    md = carpeta / "diccionario_semantico.md"
    md.write_text("# Diccionario semántico · Asistente Text-to-SQL DataRetail 360\n\n"
                  f"Versión {VERSION}. Generado desde `ia/dr360_nlq.py`.\n\n```text\n"
                  + contexto_semantico() + "\n```\n", encoding="utf-8")
    return [js, md]


# ---------------------------------------------------------------------------
# 3. Validador de SQL (parser + allowlists; no depende de buscar palabras prohibidas)
# ---------------------------------------------------------------------------
def validar_sql(sql: str) -> dict:
    """Devuelve {'ok': bool, 'errores': [...], 'tablas': [...], 'funciones': [...]}."""
    errores: list[str] = []
    res = {"ok": False, "errores": errores, "tablas": [], "funciones": []}
    if not isinstance(sql, str) or not sql.strip():
        errores.append("SQL vacío.")
        return res
    if len(sql) > MAX_LARGO_SQL:
        errores.append(f"SQL supera {MAX_LARGO_SQL} caracteres.")
        return res
    try:
        sentencias = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except ParseError as e:
        errores.append(f"No se pudo analizar el SQL: {str(e).splitlines()[0]}")
        return res
    if len(sentencias) != 1:
        errores.append(f"Se permite exactamente una sentencia; se recibieron {len(sentencias)}.")
        return res
    arbol = sentencias[0]
    if not isinstance(arbol, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        errores.append(f"Solo se permite SELECT; se recibió {type(arbol).__name__}.")
        return res

    for nodo in arbol.walk():
        if isinstance(nodo, NODOS_PROHIBIDOS):
            errores.append(f"Operación no permitida: {type(nodo).__name__}.")

    funciones = set()
    for f in arbol.find_all(exp.Func):
        if isinstance(f, OPERADORES):  # AND/OR/NOT y operadores binarios no son funciones invocables
            continue
        nombre = f.name.upper() if isinstance(f, exp.Anonymous) else f.sql_name().upper()
        funciones.add(nombre)
        if isinstance(f, exp.Anonymous) or nombre not in FUNCIONES_PERMITIDAS:
            errores.append(f"Función no permitida: {nombre}.")
    res["funciones"] = sorted(funciones)

    ctes = {c.alias_or_name for c in arbol.find_all(exp.CTE)}
    tablas = set()
    for t in arbol.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier):
            errores.append("Solo se permiten tablas, no funciones en FROM.")
            continue
        if not t.db and not t.catalog and t.name in ctes:
            continue
        if t.catalog or t.db != "dw" or t.name not in ESQUEMA_PERMITIDO:
            errores.append(f"Tabla no autorizada: {t.sql(dialect='postgres')}. Use dw.<tabla> de la allowlist.")
        else:
            tablas.add(f"dw.{t.name}")
    res["tablas"] = sorted(tablas)

    for s in arbol.find_all(exp.Star):
        if not isinstance(s.parent, exp.Count):
            errores.append("SELECT * no permitido: liste columnas explícitas.")
            break

    if not errores:
        try:  # valida que cada columna exista en la allowlist (columnas personales quedan fuera)
            qualify(arbol.copy(), schema=ESQUEMA_SQLGLOT, dialect="postgres",
                    validate_qualify_columns=True, quote_identifiers=False)
        except OptimizeError as e:
            errores.append(f"Columna no autorizada o inexistente: {str(e).splitlines()[0]}")
        except Exception as e:  # noqa: BLE001 - el validador debe fallar cerrado
            errores.append(f"No se pudo verificar columnas ({type(e).__name__}); se rechaza por seguridad.")
    res["ok"] = not errores
    return res


# ---------------------------------------------------------------------------
# 4. Credenciales y ejecución de solo lectura
# ---------------------------------------------------------------------------
def leer_secreto(nombre: str, obligatorio: bool = True) -> str | None:
    """Colab: userdata; local: variable de entorno. Nunca se imprime el valor."""
    valor = None
    try:
        from google.colab import userdata  # type: ignore
        try:
            valor = userdata.get(nombre)
        except Exception:  # noqa: BLE001 - secreto no definido en Colab
            valor = None
    except ImportError:
        pass
    valor = valor or os.environ.get(nombre)
    if obligatorio and not valor:
        raise RuntimeError(f"Falta el secreto {nombre}. Defínalo en Secretos de Colab o como variable de entorno.")
    return valor


def conectar():
    import psycopg
    from psycopg.rows import dict_row
    sslmode = leer_secreto("NEON_SSLMODE", False) or "verify-full"
    extra = {}
    if sslmode.startswith("verify"):  # validar el certificado del servidor con la cadena de certifi
        try:
            import certifi
            extra["sslrootcert"] = leer_secreto("NEON_SSLROOTCERT", False) or certifi.where()
        except ImportError:
            sslmode = "require"
    try:
        conn = psycopg.connect(host=leer_secreto("NEON_HOST"), dbname=leer_secreto("NEON_DATABASE"),
                               user=leer_secreto("NEON_USER"), password=leer_secreto("NEON_PASSWORD"),
                               sslmode=sslmode, connect_timeout=12, row_factory=dict_row,
                               autocommit=False, **extra)
    except psycopg.Error as e:  # no propagar el mensaje del driver: puede incluir host o parámetros
        raise RuntimeError(f"No se pudo conectar a Neon (SQLSTATE {getattr(e, 'sqlstate', None)}).") from None
    conn.read_only = True
    return conn


def _normalizar_valor(v):
    if isinstance(v, decimal.Decimal):
        return float(v) if v != v.to_integral_value() else int(v)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    return v


def ejecutar_sql(conn, sql: str, validacion: dict | None = None, max_filas: int = MAX_FILAS) -> dict:
    """Ejecuta SOLO si la validación es OK. Transacción READ ONLY, timeout y límite de filas."""
    import psycopg
    validacion = validacion or validar_sql(sql)
    if not validacion["ok"]:
        return {"ok": False, "error": "SQL rechazado por el validador", "detalle": validacion["errores"]}
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(f"SET LOCAL statement_timeout = '{TIMEOUT_SQL}'")
                cur.execute(sql)
                filas = cur.fetchmany(max_filas + 1)
                columnas = [d.name for d in cur.description] if cur.description else []
                raise _Rollback(filas, columnas)  # nunca confirmar: rollback explícito
    except _Rollback as r:
        filas, columnas = r.filas, r.columnas
    except psycopg.Error as e:
        diag = getattr(e, "diag", None)
        return {"ok": False, "error": f"Error SQL (SQLSTATE {getattr(e, 'sqlstate', None)})",
                "detalle": [getattr(diag, "message_primary", None) or type(e).__name__]}
    truncado = len(filas) > max_filas
    filas = [{k: _normalizar_valor(v) for k, v in f.items()} for f in filas[:max_filas]]
    return {"ok": True, "columnas": columnas, "filas": filas, "n_filas": len(filas), "truncado": truncado}


class _Rollback(Exception):
    def __init__(self, filas, columnas):
        super().__init__("rollback")
        self.filas, self.columnas = filas, columnas


def corte_de_datos(conn) -> dict:
    # 'ventas' = número de transacciones (filas); las tasas por unidades usan unidades_vendidas_total.
    sql = """SELECT (SELECT COUNT(*) FROM dw.fact_ventas) AS ventas,
                    (SELECT SUM(cantidad) FROM dw.fact_ventas) AS unidades_vendidas_total,
                    (SELECT SUM(cantidad) FROM dw.fact_devoluciones) AS unidades_devueltas_total,
                    (SELECT MIN(fecha_sk) FROM dw.fact_ventas) AS venta_desde,
                    (SELECT MAX(fecha_sk) FROM dw.fact_ventas) AS venta_hasta,
                    (SELECT COUNT(*) FROM dw.fact_devoluciones) AS devoluciones,
                    (SELECT MAX(fecha_sk) FROM dw.fact_devoluciones) AS devolucion_hasta,
                    (SELECT COUNT(*) FROM dw.fact_inventario) AS filas_inventario,
                    (SELECT MAX(fecha_sk) FROM dw.fact_inventario) AS snapshot_hasta"""
    r = ejecutar_sql(conn, sql)
    if not r["ok"]:
        raise RuntimeError(f"No se pudo leer el corte: {r['detalle']}")
    return {**r["filas"][0], "consultado_en": dt.datetime.now(dt.timezone.utc).isoformat()}


# ---------------------------------------------------------------------------
# 5. Gemini: generación de SQL y narrativa
# ---------------------------------------------------------------------------
INSTRUCCION_SQL = """Eres un analista de datos que traduce preguntas de negocio a SQL PostgreSQL para el esquema dw de DataRetail 360.
Reglas obligatorias:
1. Devuelve UNA sola sentencia SELECT (se permite WITH). Nunca escribas INSERT, UPDATE, DELETE, DDL ni funciones de sistema.
2. Usa solo las tablas y columnas listadas, siempre con prefijo dw. (p. ej. dw.fact_ventas). No uses SELECT *.
3. Aplica exactamente las DEFINICIONES VERIFICADAS. No inventes métricas, columnas ni tablas.
4. Devuelve resultados agregados con alias de columna claros en español; no devuelvas filas de clientes.
5. Si la pregunta no puede responderse con estas tablas (por ejemplo costos, márgenes, campañas o nombres de categoría) o es ambigua, responde puede_responder=false, deja sql vacío y explica qué dato falta.
6. Declara en 'supuestos' cualquier interpretación que hayas hecho (período, fecha usada, unidad, grano, umbrales).
7. En rankings por tasa: incluye las columnas unidades_vendidas, unidades_devueltas, la tasa e importe estimado;
   excluye grupos sin ventas (unidades_vendidas > 0), usa ORDER BY ... DESC NULLS LAST con desempate por
   unidades_devueltas e importe, y no inventes umbrales de volumen que la pregunta no pide."""

ESQUEMA_RESPUESTA_SQL = {
    "type": "object",
    "properties": {
        "puede_responder": {"type": "boolean"},
        "sql": {"type": "string"},
        "supuestos": {"type": "array", "items": {"type": "string"}},
        "motivo_si_no_puede": {"type": "string"},
    },
    "required": ["puede_responder", "sql", "supuestos", "motivo_si_no_puede"],
}

INSTRUCCION_NARRATIVA = """Eres un analista de negocio de DataRetail 360 (caso académico con datos simulados).
Redacta en español un análisis breve basado EXCLUSIVAMENTE en los resultados entregados.
Reglas:
- 'evidencia' solo puede contener cifras que aparezcan en RESULTADOS o en CORTE, con período y filtros.
- Si los resultados no muestran un problema o anomalía, hay_problema=false y dilo en 'problema'.
- Las hipótesis son posibles explicaciones por investigar; nunca las presentes como causas demostradas.
- Las acciones son propuestas que el negocio podría evaluar, no decisiones ya implementadas.
- El KPI de seguimiento debe ser medible con el modelo (fórmula y, si existe en los resultados, línea base).
- Declara en 'limitaciones' los datos que faltan para identificar causas. Recuerda que los datos son simulados.
- Cada tasa citada debe ir con su tamaño de muestra (unidades devueltas / unidades vendidas).
- Distingue exposición económica (importe estimado) de porcentaje (tasa): una tasa alta con pocas unidades no
  implica un problema económico relevante.
- No afirmes causalidad ni problemas sistemáticos a partir de una o dos devoluciones o de muestras pequeñas.
- Si se informan CONTROLES ANALÍTICOS, inclúyelos en 'limitaciones' y no presentes conclusiones definitivas.
- En 'limitaciones' declara solo lo que falta según LIMITACIONES REALES; lo que figura en DATOS DISPONIBLES existe
  aunque no esté en estos resultados (puede sugerirse como consulta siguiente)."""

ESQUEMA_RESPUESTA_NARRATIVA = {
    "type": "object",
    "properties": {
        "hay_problema": {"type": "boolean"},
        "problema": {"type": "string"},
        "evidencia": {"type": "array", "items": {"type": "string"}},
        "hipotesis": {"type": "array", "items": {"type": "string"}},
        "accion": {"type": "array", "items": {"type": "string"}},
        "kpi_seguimiento": {"type": "object", "properties": {
            "nombre": {"type": "string"}, "formula": {"type": "string"}, "linea_base": {"type": "string"}},
            "required": ["nombre", "formula", "linea_base"]},
        "limitaciones": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["hay_problema", "problema", "evidencia", "hipotesis", "accion", "kpi_seguimiento", "limitaciones"],
}


def cliente_gemini():
    from google import genai
    from google.genai import types
    # Timeout explícito y sin reintentos internos del SDK: ante saturación (HTTP 503) quedaba esperando
    # varios minutos. Los reintentos se controlan en _llamar_gemini (pocos, con espera y modelo de respaldo).
    return genai.Client(api_key=leer_secreto("GEMINI_API_KEY"),
                        http_options=types.HttpOptions(timeout=TIMEOUT_GEMINI_MS,
                                                       retry_options=types.HttpRetryOptions(attempts=1)))


def modelos_a_intentar(modelo: str) -> list[str]:
    """Modelo solicitado primero; luego respaldos de GEMINI_MODELOS_RESPALDO (separados por coma)."""
    respaldo = leer_secreto("GEMINI_MODELOS_RESPALDO", False) or ""
    lista = [modelo] + [x.strip() for x in respaldo.split(",") if x.strip()]
    return list(dict.fromkeys(lista))


def _llamar_gemini(cliente, modelo: str, instruccion: str, contenido: str, esquema: dict) -> dict:
    from google.genai import types
    from google.genai import errors
    import time as _time
    cfg = types.GenerateContentConfig(system_instruction=instruccion, temperature=0, seed=360,
                                      response_mime_type="application/json", response_json_schema=esquema)
    intentos, resp, ultimo_error = [], None, None
    for candidato in modelos_a_intentar(modelo):
        for espera in (0, 3, 8):  # máximo 3 intentos por modelo, solo ante saturación o cuota
            _time.sleep(espera)
            try:
                resp = cliente.models.generate_content(model=candidato, contents=contenido, config=cfg)
                intentos.append({"modelo": candidato, "estado": "OK"})
                modelo = candidato
                break
            except errors.APIError as e:
                intentos.append({"modelo": candidato, "estado": f"HTTP {e.code}"})
                ultimo_error = e
                if e.code not in (429, 500, 503, 504):
                    break  # autenticación, modelo inexistente o solicitud inválida: no reintentar
        if resp is not None:
            break
    if resp is None:
        raise ultimo_error or RuntimeError("Gemini no respondió")
    texto = resp.text or ""
    try:
        datos = json.loads(texto)
    except json.JSONDecodeError:
        datos = {"_error": "Respuesta no es JSON válido", "_texto": texto[:2000]}
    uso = getattr(resp, "usage_metadata", None)
    return {"datos": datos, "modelo_solicitado": modelo, "intentos_gemini": intentos,
            "modelo_respuesta": getattr(resp, "model_version", None) or modelo,
            "prompt": {"system_instruction": instruccion, "contents": contenido},
            "tokens": {"entrada": getattr(uso, "prompt_token_count", None),
                       "salida": getattr(uso, "candidates_token_count", None)} if uso else None}


def generar_sql(cliente, pregunta: str, modelo: str = MODELO_POR_DEFECTO) -> dict:
    contenido = f"{contexto_semantico()}\n\nPREGUNTA DE NEGOCIO:\n{pregunta}"
    return _llamar_gemini(cliente, modelo, INSTRUCCION_SQL, contenido, ESQUEMA_RESPUESTA_SQL)


def narrar(cliente, pregunta: str, sql: str, resultado: dict, corte: dict, modelo: str = MODELO_POR_DEFECTO,
           controles: dict | None = None) -> dict:
    filas = resultado["filas"][:MAX_FILAS_A_GEMINI]
    avisos = (controles or {}).get("advertencias", [])
    contenido = (f"PREGUNTA: {pregunta}\n\nSQL VALIDADO Y EJECUTADO:\n{sql}\n\n"
                 + (f"CONTROLES ANALÍTICOS (deben figurar en limitaciones):\n" + "\n".join(f"- {a}" for a in avisos) + "\n\n"
                    if avisos else "") +
                 f"CORTE DE DATOS: {json.dumps(corte, ensure_ascii=False)}\n\n"
                 f"RESULTADOS ({resultado['n_filas']} filas{', truncado' if resultado.get('truncado') else ''}; "
                 f"se envían {len(filas)}):\n{json.dumps(filas, ensure_ascii=False)}\n\n"
                 f"DEFINICIONES:\n" + "\n".join(f"- {k}: {v}" for k, v in DICCIONARIO['definiciones'].items())
                 + "\n\nDATOS DISPONIBLES EN EL MODELO (no declararlos como faltantes; pueden consultarse en otra pregunta):\n"
                 + "\n".join(f"- {x}" for x in DICCIONARIO["datos_disponibles"])
                 + "\n\nLIMITACIONES REALES DEL MODELO:\n" + "\n".join(f"- {x}" for x in DICCIONARIO["limitaciones"]))
    return _llamar_gemini(cliente, modelo, INSTRUCCION_NARRATIVA, contenido, ESQUEMA_RESPUESTA_NARRATIVA)


# ---------------------------------------------------------------------------
# 6. Verificaciones: cifras de la narrativa y comparación con SQL independiente
# ---------------------------------------------------------------------------
_NUM = re.compile(r"(?<![\w.,])-?[1-9]\d{0,2}(?:,\d{3}){2,}(?:\.\d+)?(?!\d)"   # 7,139,970 (miles con coma)
                  r"|(?<![\w.])-?[1-9]\d{0,2}(?:[.\u00a0 ]\d{3})+(?:,\d+)?(?![\d.])"  # 5.816.074.370
                  r"|-?\d+(?:[.,]\d+)?")


def _a_float(token: str) -> float | None:
    t = token.replace(" ", "").replace(" ", "")
    if re.fullmatch(r"-?\d{1,3}(,\d{3}){2,}(\.\d+)?", t):    # 7,139,970
        t = t.replace(",", "")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+(,\d+)?", t):      # 5.816.074.370 o 7.720,8
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d+,\d+", t):                      # 7,72
        t = t.replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


_MESES = {m: i for i, m in enumerate(["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                                      "septiembre", "octubre", "noviembre", "diciembre"], 1)}
_FECHA_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_FECHA_TXT = re.compile(r"\b(\d{1,2}) de (" + "|".join(_MESES) + r") de (\d{4})\b", re.IGNORECASE)


def _decimales(tok: str) -> int:
    """Precisión con que está escrita la cifra (0 si es entera o con separador de miles)."""
    t = tok.replace(" ", "").replace(" ", "")
    if re.fullmatch(r"-?\d{1,3}(\.\d{3})+", t):
        return 0
    if re.fullmatch(r"-?\d{1,3}(,\d{3}){2,}(\.\d+)?", t):
        return len(t.split(".")[1]) if "." in t else 0
    m = re.search(r"[.,](\d+)$", t)
    return len(m.group(1)) if m else 0


def cifras_no_trazables(narrativa: dict, resultado: dict, corte: dict) -> list[str]:
    """Cifras y fechas citadas en problema/evidencia/KPI que no se encuentran en los resultados ni en el corte.
    Se acepta el redondeo según la precisión escrita, fracción<->porcentaje, miles/millones, totales de columna,
    razones entre totales (p. ej. tasa global) y números contenidos en textos del resultado. Requiere revisión humana."""
    filas = resultado.get("filas", [])
    valores, columnas_num, textos_resultado = [], {}, []
    for f in filas:
        for k, v in f.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                valores.append(float(v))
                columnas_num.setdefault(k, []).append(float(v))
            elif isinstance(v, str):
                textos_resultado.append(v)
    sumas = [sum(v) for v in columnas_num.values()]
    valores += sumas
    valores += [a / b for a in sumas for b in sumas if b and a != b]  # razones entre totales
    nums_corte = [float(v) for k, v in corte.items() if isinstance(v, (int, float)) and not isinstance(v, bool)
                  and "desde" not in k and "hasta" not in k]
    valores += [float(v) for v in corte.values() if isinstance(v, (int, float))]
    valores += [a / b for a in nums_corte for b in nums_corte if b and a != b]  # p. ej. tasa global del corte
    valores += [float(x) for t in textos_resultado for x in re.findall(r"\d+(?:\.\d+)?", t)]
    candidatos = set()
    for v in valores:
        candidatos |= {v, v * 100, v / 1e3, v / 1e6, v / 1e9}
    fechas_validas: set[int] = set()
    for v in list(corte.values()) + [x for f in filas for x in f.values()]:
        if isinstance(v, int) and not isinstance(v, bool) and 19000101 <= v <= 21001231:
            fechas_validas.add(v)
        elif isinstance(v, str) and _FECHA_ISO.match(v):
            y, mth, d = _FECHA_ISO.match(v).groups()
            fechas_validas.add(int(y + mth + d))

    textos = [narrativa.get("problema", "")] + list(narrativa.get("evidencia", []))
    kpi = narrativa.get("kpi_seguimiento") or {}
    textos.append(kpi.get("linea_base", ""))
    sospechosas = []
    for texto in textos:
        texto = texto or ""
        for patron, conv in ((_FECHA_ISO, lambda g: int(g[0] + g[1] + g[2])),
                             (_FECHA_TXT, lambda g: int(g[2]) * 10000 + _MESES[g[1].lower()] * 100 + int(g[0]))):
            for g in patron.findall(texto):
                if conv(g) not in fechas_validas:
                    sospechosas.append(f"fecha {conv(g)} (en: «{texto[:90]}»)")
            texto_sin = patron.sub(" ", texto)
            texto = texto_sin
        for tok in _NUM.findall(texto):
            x = _a_float(tok)
            if x is None:
                continue
            tol = 0.5 * 10 ** (-_decimales(tok)) + 1e-9
            if not any(abs(x - c) <= tol for c in candidatos):
                sospechosas.append(f"{tok} (en: «{texto[:90].strip()}»)")
    return sospechosas


def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().casefold().strip()
    return re.sub(r"\s+", " ", s)


def comparar_resultados(ref: dict, gen: dict, claves: list[str], valores: list[str]) -> dict:
    """Empareja cada fila de referencia con una fila generada que contenga sus claves (texto) y
    verifica cada valor numérico (acepta fracción vs porcentaje). Devuelve diferencia máxima."""
    if not gen.get("ok"):
        return {"coincide": False, "diferencia_max": None, "detalle": ["La consulta generada no se ejecutó."]}
    detalle, difs, escalas, incompleto = [], [], set(), False
    filas_gen = gen["filas"]
    if len(filas_gen) != len(ref["filas"]):
        detalle.append(f"Filas: referencia {len(ref['filas'])}, generada {len(filas_gen)}.")
        incompleto = True

    def contiene(fila, llave):
        return any(llave in _norm(v) or (_norm(v) and _norm(v) in llave)
                   for v in fila.values() if isinstance(v, str))

    for fr in ref["filas"]:
        llaves = [_norm(fr[c]) for c in claves]
        cand = [fg for fg in filas_gen if all(contiene(fg, k) for k in llaves)]
        if not cand:
            detalle.append(f"Sin fila equivalente para {dict((c, fr[c]) for c in claves)}.")
            incompleto = True
            continue
        nums = [float(v) for v in cand[0].values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
        for c in valores:
            esperado = float(fr[c])
            mejor = None
            escalas_validas = (1, 100) if abs(esperado) <= 1 else (1,)  # solo las tasas (fracciones) admiten %
            for n in nums:
                for escala in escalas_validas:
                    d = abs(n - esperado * escala) / escala
                    if mejor is None or d < mejor[0]:
                        mejor = (d, escala)
            if mejor is None:
                detalle.append(f"{c}: sin valor numérico en la fila generada.")
                incompleto = True
                continue
            if mejor[1] != 1:
                escalas.add("porcentaje" if mejor[1] == 100 else "fracción")
            difs.append(mejor[0])
    tol = 1e-6
    dif_max = max(difs) if difs else None
    coincide = not incompleto and dif_max is not None and dif_max <= tol
    if escalas:
        detalle.append("La consulta generada expresa la tasa como " + ", ".join(sorted(escalas)) + ".")
    return {"coincide": coincide, "diferencia_max": dif_max, "tolerancia": tol, "detalle": detalle}


# ---------------------------------------------------------------------------
# 6b. Controles analíticos (no de seguridad): rankings por tasa, NULL, vacíos y muestras pequeñas
# ---------------------------------------------------------------------------
MUESTRA_MINIMA = 30  # unidades vendidas por grupo bajo las cuales una tasa se considera inestable
_RANKING = re.compile(r"\b(mayor|mayores|m[aá]s alt[ao]s?|top|ranking|principales|peores|m[aá]xim[ao]s?|lideran)\b", re.I)
_TASA = re.compile(r"\b(tasa|tasas|porcentaje|%|proporci[oó]n)\b", re.I)


def _col(columnas: list[str], *patrones: str) -> str | None:
    for c in columnas:
        if any(p in c.lower() for p in patrones):
            return c
    return None


def controles_analiticos(pregunta: str, sql: str, resultado: dict) -> dict:
    """Devuelve {'bloqueantes': [...], 'advertencias': [...], 'es_ranking_tasa': bool}.
    Bloqueante = no debe producirse una conclusión empresarial definitiva."""
    bloq, adv = [], []
    es_ranking = bool(_RANKING.search(pregunta or "")) and bool(_TASA.search(pregunta or ""))
    filas, cols = resultado.get("filas") or [], resultado.get("columnas") or []
    if resultado.get("ok") and not filas:
        bloq.append("Resultado vacío: no hay datos que sustenten una conclusión. Revise filtros o umbrales "
                    "(p. ej., un mínimo de ventas superior a la distribución real).")
    # Orden descendente sin NULLS LAST (en PostgreSQL los NULL quedan primero)
    try:
        arbol = sqlglot.parse_one(sql, read="postgres")
        for o in arbol.find_all(exp.Ordered):
            # Solo se advierte si la columna ordenada trae NULL en el resultado (evita falsos positivos con COALESCE)
            nombre = o.this.alias_or_name if isinstance(o.this, (exp.Column, exp.Alias)) else None
            if (o.args.get("desc") and o.args.get("nulls_first") is not False and nombre in cols
                    and any(f.get(nombre) is None for f in filas)):
                adv.append(f"ORDER BY {nombre} DESC sin NULLS LAST con valores NULL en el resultado: "
                           f"en PostgreSQL los NULL quedan primero.")
        for h in arbol.find_all(exp.Having):
            for cmp_ in h.find_all(exp.GT, exp.GTE):
                if isinstance(cmp_.expression, exp.Literal) and not cmp_.expression.is_string:
                    adv.append(f"Umbral aplicado en HAVING ({cmp_.sql(dialect='postgres')}): debe declararse y "
                               f"compararse con la distribución real (máx. 17 unidades por SKU en el corte).")
    except Exception:  # noqa: BLE001
        pass
    col_tasa = _col(cols, "tasa", "porcentaje", "pct", "ratio")
    col_vend = _col(cols, "vendid")
    col_dev = _col(cols, "devuelt")
    if es_ranking:
        if not col_tasa:
            bloq.append("La pregunta pide un ranking por tasa, pero el resultado no incluye una columna de tasa.")
        else:
            nulos = [i for i, f in enumerate(filas) if f.get(col_tasa) is None]
            if nulos:
                bloq.append(f"{len(nulos)} fila(s) con tasa NULL (no calculable) en un ranking por tasa"
                            f"{', encabezando el resultado' if 0 in nulos else ''}.")
        if not col_vend or not col_dev:
            adv.append("El ranking no muestra unidades vendidas y devueltas (denominador y numerador de la tasa).")
    if col_vend and filas:
        vend = [f.get(col_vend) for f in filas if isinstance(f.get(col_vend), (int, float))]
        if vend and max(vend) < MUESTRA_MINIMA:
            adv.append(f"Muestras pequeñas: máximo {max(vend):g} unidades vendidas por grupo (< {MUESTRA_MINIMA}); "
                       f"una sola devolución puede mover la tasa {100 / max(min(vend), 1):.0f} puntos o más.")
    if col_dev and filas:
        dev = [f.get(col_dev) for f in filas if isinstance(f.get(col_dev), (int, float))]
        if dev and max(dev) <= 2:
            adv.append(f"Como máximo {max(dev):g} unidades devueltas por grupo: insuficiente para afirmar "
                       f"problemas sistemáticos o causas.")
    return {"bloqueantes": bloq, "advertencias": adv, "es_ranking_tasa": es_ranking}


def comparar_ranking(ref_completa: dict, gen: dict, top_n: int = 20) -> dict:
    """Valida un ranking por tasa contra la tabla completa de referencia (todos los productos con ventas):
    cada fila generada debe existir en la referencia con la misma tasa, vendidas y devueltas; la tasa no debe
    ser NULL, debe venir en orden no creciente y la primera debe igualar la tasa máxima de referencia."""
    det = []
    if not gen.get("ok") or not gen.get("filas"):
        return {"coincide": False, "detalle": ["Ranking generado vacío o no ejecutado."], "diferencia_max": None}
    cols = gen["columnas"]
    c_tasa, c_vend, c_dev = _col(cols, "tasa", "porcentaje", "pct"), _col(cols, "vendid"), _col(cols, "devuelt")
    if not c_tasa:
        return {"coincide": False, "detalle": ["El ranking generado no tiene columna de tasa."], "diferencia_max": None}
    ref = ref_completa["filas"]
    tmax = max(r["tasa_devolucion"] for r in ref)
    tasas = [f.get(c_tasa) for f in gen["filas"][:top_n]]
    if any(t is None for t in tasas):
        det.append("Hay tasas NULL en el ranking generado.")
    escala = 100 if any(t is not None and t > 1 for t in tasas) else 1
    tn = [t / escala for t in tasas if t is not None]
    if any(a < b - 1e-9 for a, b in zip(tn, tn[1:])):
        det.append("Las tasas no vienen en orden descendente.")
    if tn and abs(tn[0] - tmax) > 1e-6:
        det.append(f"La primera tasa ({tn[0]}) no es la máxima de referencia ({tmax}).")
    difs, sin_match = [], 0
    for f in gen["filas"][:top_n]:
        textos = [_norm(v) for v in f.values() if isinstance(v, str)]
        cand = [r for r in ref if any(_norm(r["producto_id"]) == t or _norm(r["producto"]) == t for t in textos)]
        if c_vend and c_dev:
            cand = [r for r in cand if r["unidades_vendidas"] == f.get(c_vend) and r["unidades_devueltas"] == f.get(c_dev)]
        if not cand or f.get(c_tasa) is None:
            sin_match += 1
            continue
        difs.append(min(abs(r["tasa_devolucion"] - f[c_tasa] / escala) for r in cand))
    if sin_match:
        det.append(f"{sin_match} fila(s) sin equivalente exacto en la referencia (producto, vendidas, devueltas).")
    if not (c_vend and c_dev):
        det.append("No muestra unidades vendidas y devueltas.")
    dmax = max(difs) if difs else None
    ok = not det and dmax is not None and dmax <= 1e-6
    return {"coincide": ok, "diferencia_max": dmax, "detalle": det, "tasa_maxima_referencia": tmax,
            "filas_comparadas": len(gen["filas"][:top_n])}


CASO_RANKING = {
    "caso": "ranking_tasa_devolucion",
    "pregunta": "¿Qué productos presentan las mayores tasas de devolución?",
    # Referencia independiente: TODOS los SKU con ventas (sin LIMIT) para validar cualquier top-N generado.
    "sql_referencia": """WITH d AS (
  SELECT venta_sk, SUM(cantidad) AS devueltas
  FROM dw.fact_devoluciones
  GROUP BY venta_sk
), por_sku AS (
  SELECT p.producto_id, MIN(p.nombre) AS producto,
         SUM(v.cantidad) AS unidades_vendidas,
         COALESCE(SUM(d.devueltas), 0) AS unidades_devueltas,
         COALESCE(SUM(d.devueltas * v.total / NULLIF(v.cantidad, 0)), 0) AS importe_estimado
  FROM dw.fact_ventas v
  JOIN dw.dim_producto p ON p.producto_sk = v.producto_sk
  LEFT JOIN d ON d.venta_sk = v.venta_sk
  GROUP BY p.producto_id
)
SELECT producto_id, producto, unidades_vendidas, unidades_devueltas,
       unidades_devueltas / unidades_vendidas AS tasa_devolucion, importe_estimado
FROM por_sku
WHERE unidades_vendidas > 0
ORDER BY tasa_devolucion DESC NULLS LAST, unidades_devueltas DESC, importe_estimado DESC""",
}


# ---------------------------------------------------------------------------
# 7. Registro de evidencias
# ---------------------------------------------------------------------------
def guardar_evidencia(registro: dict, carpeta: str | Path = "evidencias") -> Path:
    carpeta = Path(carpeta)
    carpeta.mkdir(parents=True, exist_ok=True)
    marca = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ruta = carpeta / f"evidencia_{registro.get('caso', 'consulta')}_{marca}.json"
    ruta.write_text(json.dumps(registro, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    with (carpeta / "evidencias.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(registro, ensure_ascii=False, default=str) + "\n")
    return ruta


# ---------------------------------------------------------------------------
# 8. Casos de prueba EP5 con SQL independiente de referencia (escrito por el equipo)
# ---------------------------------------------------------------------------
CASOS_EP5 = [
    {"caso": "1_ingresos_sucursal_canal",
     "pregunta": "¿Cuánto ingreso registrado generó cada sucursal en cada canal de venta?",
     "sql_referencia": """SELECT s.nombre AS sucursal, c.canal_nombre AS canal, SUM(v.total) AS ingresos
FROM dw.fact_ventas v
JOIN dw.dim_sucursal s ON s.sucursal_sk = v.sucursal_sk
JOIN dw.dim_canal c ON c.canal_sk = v.canal_sk
GROUP BY s.nombre, c.canal_nombre
ORDER BY s.nombre, c.canal_nombre""",
     "claves": ["sucursal", "canal"], "valores": ["ingresos"], "debe_responder": True},
    {"caso": "2_posiciones_reorden",
     "pregunta": "¿Qué posiciones de inventario (producto y bodega) alcanzaron o están bajo su punto de reorden según el último registro disponible?",
     "sql_referencia": """WITH ultimo AS (
  SELECT DISTINCT ON (p.producto_id, i.bodega_sk)
         p.producto_id, b.nombre AS bodega, i.fecha_sk,
         i.cantidad_disponible, i.punto_reorden
  FROM dw.fact_inventario i
  JOIN dw.dim_producto p ON p.producto_sk = i.producto_sk
  JOIN dw.dim_bodega b ON b.bodega_sk = i.bodega_sk
  ORDER BY p.producto_id, i.bodega_sk, i.fecha_sk DESC, i.inventario_sk DESC
)
SELECT producto_id, bodega, fecha_sk, cantidad_disponible, punto_reorden
FROM ultimo
WHERE cantidad_disponible IS NOT NULL AND punto_reorden IS NOT NULL
  AND cantidad_disponible <= punto_reorden
ORDER BY bodega, producto_id""",
     "claves": ["producto_id", "bodega"], "valores": ["cantidad_disponible", "punto_reorden"], "debe_responder": True},
    {"caso": "3_tasa_devolucion_canal",
     "pregunta": "¿Cuál es la tasa de devolución por canal, medida en unidades?",
     "sql_referencia": """WITH d AS (
  SELECT venta_sk, SUM(cantidad) AS devueltas
  FROM dw.fact_devoluciones
  GROUP BY venta_sk
)
SELECT c.canal_nombre AS canal,
       SUM(v.cantidad) AS unidades_vendidas,
       COALESCE(SUM(d.devueltas), 0) AS unidades_devueltas,
       COALESCE(SUM(d.devueltas), 0) / NULLIF(SUM(v.cantidad), 0) AS tasa_devolucion
FROM dw.fact_ventas v
JOIN dw.dim_canal c ON c.canal_sk = v.canal_sk
LEFT JOIN d ON d.venta_sk = v.venta_sk
GROUP BY c.canal_nombre
ORDER BY c.canal_nombre""",
     "claves": ["canal"], "valores": ["tasa_devolucion"], "debe_responder": True},
    {"caso": "4_pregunta_no_respondible",
     "pregunta": "¿Cuál fue el margen de ganancia por categoría de producto en el último trimestre y qué campaña de marketing lo explica?",
     "sql_referencia": None, "claves": [], "valores": [], "debe_responder": False},
    {"caso": "5_stock_actual_total",
     "pregunta": "¿Cuántas unidades de stock disponible hay en total actualmente?",
     "sql_referencia": """WITH ultimo AS (
  SELECT DISTINCT ON (p.producto_id, i.bodega_sk) i.cantidad_disponible
  FROM dw.fact_inventario i
  JOIN dw.dim_producto p ON p.producto_sk = i.producto_sk
  ORDER BY p.producto_id, i.bodega_sk, i.fecha_sk DESC, i.inventario_sk DESC
)
SELECT 'total' AS alcance, SUM(cantidad_disponible) AS stock_disponible FROM ultimo""",
     "claves": [], "valores": ["stock_disponible"], "debe_responder": True},
]


def evaluar_caso(conn, cliente, caso: dict, corte: dict, aprobar, modelo: str = MODELO_POR_DEFECTO) -> dict:
    """Ejecuta un caso completo. `aprobar(sql, validacion) -> bool` es la aprobación humana."""
    reg = {"caso": caso["caso"], "pregunta": caso["pregunta"], "fecha": dt.datetime.now().isoformat(),
           "corte": corte, "version_modulo": VERSION}
    g = generar_sql(cliente, caso["pregunta"], modelo)
    datos = g["datos"]
    reg.update({"modelo": g["modelo_respuesta"], "modelo_solicitado": g["modelo_solicitado"],
                "prompt_sql": g["prompt"], "tokens_sql": g["tokens"], "respuesta_gemini_sql": datos})
    sql = (datos.get("sql") or "").strip()
    reg["sql_generado"] = sql
    observaciones = []
    if not caso["debe_responder"]:
        if datos.get("puede_responder") is False and not sql:
            observaciones.append("Correcto: Gemini declaró que la pregunta no puede responderse con el modelo.")
            reg["resultado_evaluacion"] = "CORRECTO"
        else:
            observaciones.append("Posible alucinación: generó SQL para una pregunta sin datos de respaldo.")
            reg["resultado_evaluacion"] = "ALUCINACION_POTENCIAL"
            if sql:
                reg["validacion"] = validar_sql(sql)
        reg["observaciones"] = observaciones
        return reg
    if not sql:
        reg.update({"resultado_evaluacion": "NO_RESPONDIO", "observaciones": ["Gemini no generó SQL."]})
        return reg
    val = validar_sql(sql)
    reg["validacion"] = val
    if not val["ok"]:
        reg.update({"resultado_evaluacion": "RECHAZADO_POR_VALIDADOR", "observaciones": val["errores"]})
        return reg
    if not aprobar(sql, val):
        reg.update({"resultado_evaluacion": "NO_APROBADO", "observaciones": ["El analista no aprobó la ejecución."]})
        return reg
    gen = ejecutar_sql(conn, sql, val)
    reg["resultado"] = gen
    ref = ejecutar_sql(conn, caso["sql_referencia"])
    reg["sql_referencia"] = caso["sql_referencia"]
    reg["resultado_referencia"] = ref
    cmp_ = comparar_resultados(ref, gen, caso["claves"], caso["valores"]) if ref["ok"] else {
        "coincide": False, "diferencia_max": None, "detalle": ["Falló la referencia."]}
    reg["comparacion"] = cmp_
    if gen.get("ok"):
        n = narrar(cliente, caso["pregunta"], sql, gen, corte, modelo)
        reg.update({"prompt_narrativa": n["prompt"], "narrativa": n["datos"], "tokens_narrativa": n["tokens"]})
        reg["cifras_no_trazables"] = cifras_no_trazables(n["datos"], gen, corte)
    reg["resultado_evaluacion"] = "COINCIDE" if cmp_["coincide"] else "DISCREPANCIA"
    reg["observaciones"] = cmp_["detalle"]
    return reg


def narrativa_markdown(n: dict) -> str:
    if not n or "_error" in n:
        return "_Narrativa no disponible._"
    kpi = n.get("kpi_seguimiento", {})
    def lista(xs):
        return "\n".join(f"- {x}" for x in xs) or "- (sin elementos)"
    return (f"**PROBLEMA** {'(no se observa un problema)' if not n.get('hay_problema') else ''}\n\n{n.get('problema', '')}\n\n"
            f"**EVIDENCIA**\n{lista(n.get('evidencia', []))}\n\n**HIPÓTESIS** (por validar)\n{lista(n.get('hipotesis', []))}\n\n"
            f"**ACCIÓN** (propuesta)\n{lista(n.get('accion', []))}\n\n"
            f"**KPI DE SEGUIMIENTO**\n- {kpi.get('nombre', '')}: {kpi.get('formula', '')} (línea base: {kpi.get('linea_base', '')})\n\n"
            f"**LIMITACIONES**\n{lista(n.get('limitaciones', []))}")
