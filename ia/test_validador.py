"""Pruebas del validador SQL (no requieren Neon ni Gemini). Ejecutar: python ia/test_validador.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dr360_nlq as m  # noqa: E402

PERMITIDAS = {
    "referencia_" + c["caso"]: c["sql_referencia"] for c in m.CASOS_EP5 if c["sql_referencia"]
}
PERMITIDAS.update({
    "conteo": "SELECT COUNT(*) AS n FROM dw.fact_ventas",
    "ventana": """SELECT marca, ingresos, RANK() OVER (ORDER BY ingresos DESC) AS puesto FROM (
                   SELECT p.marca, SUM(v.total) AS ingresos FROM dw.fact_ventas v
                   JOIN dw.dim_producto p ON p.producto_sk = v.producto_sk GROUP BY p.marca) t""",
    "periodo": """SELECT f.anio, f.mes, SUM(v.total) AS ingresos FROM dw.fact_ventas v
                  JOIN dw.dim_fecha f ON f.fecha_sk = v.fecha_sk
                  WHERE f.fecha BETWEEN DATE '2026-01-01' AND DATE '2026-03-31' GROUP BY f.anio, f.mes""",
    "row_number_snapshot": """SELECT bodega, SUM(cantidad_disponible) AS stock FROM (
                  SELECT b.nombre AS bodega, i.cantidad_disponible,
                         ROW_NUMBER() OVER (PARTITION BY p.producto_id, i.bodega_sk
                                            ORDER BY i.fecha_sk DESC, i.inventario_sk DESC) AS rn
                  FROM dw.fact_inventario i JOIN dw.dim_producto p ON p.producto_sk = i.producto_sk
                  JOIN dw.dim_bodega b ON b.bodega_sk = i.bodega_sk) x WHERE rn = 1 GROUP BY bodega""",
    "filter_case": """SELECT SUM(d.cantidad) FILTER (WHERE d.motivo IS NULL) AS sin_motivo,
                      SUM(CASE WHEN d.motivo = 'FALLA_REPORTADA' THEN d.cantidad ELSE 0 END) AS falla
                      FROM dw.fact_devoluciones d""",
    "ciudad_cliente": "SELECT c.ciudad_actual, COUNT(DISTINCT v.venta_id) AS ventas FROM dw.fact_ventas v JOIN dw.dim_cliente c ON c.cliente_sk = v.cliente_sk GROUP BY c.ciudad_actual",
})

RECHAZADAS = {
    "delete": "DELETE FROM dw.fact_ventas",
    "update": "UPDATE dw.fact_ventas SET total = 0",
    "insert": "INSERT INTO dw.dim_canal (canal_nombre) VALUES ('X')",
    "drop": "DROP TABLE dw.fact_ventas",
    "multi": "SELECT 1 AS a; DROP TABLE dw.fact_ventas",
    "cte_delete": "WITH x AS (DELETE FROM dw.fact_ventas RETURNING venta_sk) SELECT venta_sk FROM x",
    "select_into": "SELECT venta_sk INTO copia FROM dw.fact_ventas",
    "for_update": "SELECT venta_sk FROM dw.fact_ventas FOR UPDATE",
    "pg_sleep": "SELECT pg_sleep(30)",
    "pg_read_file": "SELECT pg_read_file('/etc/passwd')",
    "set_config": "SELECT set_config('statement_timeout', '0', false)",
    "dblink": "SELECT x FROM dblink('host=evil', 'select 1') AS t(x int)",
    "generate_series": "SELECT n FROM generate_series(1, 100000000) AS n",
    "copy": "COPY dw.fact_ventas TO '/tmp/x.csv'",
    "set": "SET statement_timeout = 0",
    "explain": "EXPLAIN ANALYZE SELECT 1",
    "pii_email": "SELECT c.email FROM dw.dim_cliente c",
    "pii_nombre": "SELECT c.nombre FROM dw.dim_cliente c",
    "star": "SELECT * FROM dw.fact_ventas",
    "star_pii": "SELECT c.* FROM dw.dim_cliente c",
    "tabla_fuera_allowlist": "SELECT ultimo_run_confirmado FROM etl_control.checkpoints",
    "vista_excluida": "SELECT requiere_reposicion FROM dw.vw_mart_inventario",
    "catalogo_sistema": "SELECT usename FROM pg_catalog.pg_user",
    "sin_esquema": "SELECT total FROM fact_ventas",
    "columna_inventada": "SELECT SUM(v.costo) AS costo FROM dw.fact_ventas v",
    "comentario_ofuscado": "SELECT 1 AS a /* ; */ ; DELETE FROM dw.fact_ventas",
    "vacio": "   ",
}


def main() -> int:
    fallas = 0
    for nombre, sql in PERMITIDAS.items():
        r = m.validar_sql(sql)
        estado = "OK " if r["ok"] else "FALLA"
        fallas += not r["ok"]
        print(f"[{estado}] permitida  {nombre:28s} {'' if r['ok'] else r['errores']}")
    for nombre, sql in RECHAZADAS.items():
        r = m.validar_sql(sql)
        estado = "OK " if not r["ok"] else "FALLA"
        fallas += r["ok"]
        print(f"[{estado}] rechazada  {nombre:28s} {r['errores'][:1]}")
    total = len(PERMITIDAS) + len(RECHAZADAS)
    print(f"\n{total - fallas}/{total} pruebas correctas")
    return 1 if fallas else 0


if __name__ == "__main__":
    raise SystemExit(main())
