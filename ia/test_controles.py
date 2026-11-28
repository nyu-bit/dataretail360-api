"""Pruebas de los controles analíticos para rankings por tasa (caso «mayores tasas de devolución»).

  python -m pytest ia/test_controles.py -q
Las pruebas de integración usan Neon real (solo lectura) y se omiten sin credenciales.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dr360_nlq as m  # noqa: E402

PREGUNTA = "¿Qué productos presentan las mayores tasas de devolución?"
COLS = ["producto", "unidades_vendidas", "unidades_devueltas", "tasa_devolucion"]


def res(filas, cols=COLS):
    return {"ok": True, "columnas": cols, "filas": filas, "n_filas": len(filas), "truncado": False}


def test_detecta_ranking_por_tasa():
    assert m.controles_analiticos(PREGUNTA, "SELECT 1 AS a", res([]))["es_ranking_tasa"]
    assert not m.controles_analiticos("¿Ingresos por canal?", "SELECT 1 AS a", res([]))["es_ranking_tasa"]


def test_tasa_null_en_ranking_es_bloqueante():
    filas = [{"producto": "A", "unidades_vendidas": 0, "unidades_devueltas": 0, "tasa_devolucion": None},
             {"producto": "B", "unidades_vendidas": 2, "unidades_devueltas": 2, "tasa_devolucion": 1.0}]
    c = m.controles_analiticos(PREGUNTA, "SELECT 1 AS a", res(filas))
    assert any("NULL" in b and "encabezando" in b for b in c["bloqueantes"])


def test_resultado_vacio_es_bloqueante():
    c = m.controles_analiticos(PREGUNTA, "SELECT 1 AS a", res([]))
    assert any("vacío" in b for b in c["bloqueantes"])


def test_order_desc_sin_nulls_last_y_umbral_having_generan_advertencia():
    sql = ("SELECT p.nombre AS producto, SUM(v.cantidad) AS unidades_vendidas FROM dw.fact_ventas v "
           "JOIN dw.dim_producto p ON p.producto_sk = v.producto_sk GROUP BY p.nombre "
           "HAVING SUM(v.cantidad) >= 20 ORDER BY unidades_vendidas DESC")
    filas = [{"producto": "x", "unidades_vendidas": None}, {"producto": "y", "unidades_vendidas": 25}]
    adv = " ".join(m.controles_analiticos("¿Ventas por producto?", sql,
                                          res(filas, ["producto", "unidades_vendidas"]))["advertencias"])
    assert "NULLS LAST" in adv and "HAVING" in adv


def test_desempate_desc_sin_nulos_no_genera_falso_positivo():
    """Regresión: columnas con COALESCE (sin NULL en el resultado) no deben advertir por NULLS LAST."""
    sql = ("SELECT p AS producto, v AS unidades_vendidas, d AS unidades_devueltas, t AS tasa_devolucion FROM x "
           "ORDER BY tasa_devolucion DESC NULLS LAST, unidades_devueltas DESC")
    filas = [{"producto": "B", "unidades_vendidas": 40, "unidades_devueltas": 4, "tasa_devolucion": 0.1}]
    adv = m.controles_analiticos(PREGUNTA, sql, res(filas))["advertencias"]
    assert not any("NULLS LAST" in a for a in adv)


def test_cifras_con_miles_en_coma_y_decimales_en_punto():
    r = res([{"producto": "E", "unidades_vendidas": 5, "unidades_devueltas": 3, "tasa_devolucion": 0.6,
              "importe": 7139970}], COLS + ["importe"])
    narr = {"problema": "", "evidencia": ["3 de 5 (tasa 0.6) con importe 7,139,970 CLP"], "kpi_seguimiento": {}}
    assert m.cifras_no_trazables(narr, r, {}) == []
    narr_mal = {"problema": "", "evidencia": ["importe 7,139,990 CLP"], "kpi_seguimiento": {}}
    assert m.cifras_no_trazables(narr_mal, r, {})


def test_nulls_last_explicito_no_advierte():
    sql = "SELECT a AS tasa_devolucion FROM t ORDER BY a DESC NULLS LAST"
    adv = m.controles_analiticos("¿Ventas?", sql, res([], ["tasa_devolucion"]))["advertencias"]
    assert not any("NULLS LAST" in a for a in adv)


def test_muestra_pequena_y_pocas_devoluciones():
    filas = [{"producto": "B", "unidades_vendidas": 2, "unidades_devueltas": 2, "tasa_devolucion": 1.0}]
    adv = " ".join(m.controles_analiticos(PREGUNTA, "SELECT 1 AS a", res(filas))["advertencias"])
    assert "Muestras pequeñas" in adv and "insuficiente" in adv


def test_ranking_sin_denominador_advierte():
    filas = [{"producto": "B", "tasa_devolucion": 1.0}]
    adv = m.controles_analiticos(PREGUNTA, "SELECT 1 AS a", res(filas, ["producto", "tasa_devolucion"]))["advertencias"]
    assert any("denominador" in a for a in adv)


def test_cero_devoluciones_no_es_null():
    filas = [{"producto": "Z", "unidades_vendidas": 5, "unidades_devueltas": 0, "tasa_devolucion": 0.0}]
    c = m.controles_analiticos(PREGUNTA, "SELECT 1 AS a", res(filas))
    assert not any("NULL" in b for b in c["bloqueantes"])


def test_comparar_ranking_rechaza_null_y_orden():
    ref = res([{"producto_id": "P1", "producto": "Uno", "unidades_vendidas": 1, "unidades_devueltas": 1, "tasa_devolucion": 1.0},
               {"producto_id": "P2", "producto": "Dos", "unidades_vendidas": 4, "unidades_devueltas": 2, "tasa_devolucion": 0.5}])
    malo = res([{"producto": "Tres", "unidades_vendidas": 0, "unidades_devueltas": 0, "tasa_devolucion": None},
                {"producto": "Dos", "unidades_vendidas": 4, "unidades_devueltas": 2, "tasa_devolucion": 0.5}])
    bueno = res([{"producto": "P1", "unidades_vendidas": 1, "unidades_devueltas": 1, "tasa_devolucion": 100.0},
                 {"producto": "P2", "unidades_vendidas": 4, "unidades_devueltas": 2, "tasa_devolucion": 50.0}])
    assert not m.comparar_ranking(ref, malo)["coincide"]
    r = m.comparar_ranking(ref, bueno)
    assert r["coincide"] and r["diferencia_max"] == 0


def test_diccionario_documenta_reglas_de_ranking():
    ctx = m.contexto_semantico()
    assert "NULLS LAST" in ctx and "unidades_vendidas > 0" in ctx and "NO CALCULABLE" in ctx
    assert "no es único" in ctx.lower() or "NO es" in ctx


neon = pytest.mark.skipif(not os.environ.get("NEON_PASSWORD"), reason="Sin credenciales Neon")


@pytest.fixture(scope="module")
def conn():
    c = m.conectar()
    yield c
    c.close()


@neon
def test_referencia_neon_hechos_verificados(conn):
    r = m.ejecutar_sql(conn, m.CASO_RANKING["sql_referencia"], max_filas=5000)
    assert r["ok"] and not r["truncado"] and r["n_filas"] == 895
    assert max(f["unidades_vendidas"] for f in r["filas"]) == 17
    assert all(f["tasa_devolucion"] is not None for f in r["filas"])
    assert r["filas"][0]["tasa_devolucion"] == 1
    assert sum(1 for f in r["filas"] if f["tasa_devolucion"] >= 0.5) == 31


@neon
def test_neon_reproduce_fallo_null_primero_y_lo_bloquea(conn):
    """Ranking desde dim_producto con LEFT JOIN y DESC sin NULLS LAST: los SKU sin ventas encabezan con tasa NULL."""
    sql = """WITH d AS (SELECT venta_sk, SUM(cantidad) AS dev FROM dw.fact_devoluciones GROUP BY venta_sk)
SELECT p.producto_id, p.nombre AS producto, SUM(v.cantidad) AS unidades_vendidas,
       SUM(d.dev) AS unidades_devueltas, SUM(d.dev) / SUM(v.cantidad) AS tasa_devolucion
FROM dw.dim_producto p
LEFT JOIN dw.fact_ventas v ON v.producto_sk = p.producto_sk
LEFT JOIN d ON d.venta_sk = v.venta_sk
GROUP BY p.producto_id, p.nombre
ORDER BY tasa_devolucion DESC
LIMIT 10"""
    assert m.validar_sql(sql)["ok"]  # válido para seguridad...
    r = m.ejecutar_sql(conn, sql)
    assert r["filas"][0]["tasa_devolucion"] is None  # ...pero analíticamente incorrecto
    c = m.controles_analiticos(PREGUNTA, sql, r)
    assert any("NULL" in b for b in c["bloqueantes"])
    assert any("NULLS LAST" in a for a in c["advertencias"])
