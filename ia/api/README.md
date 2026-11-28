# API Asistente DR360 (prueba de concepto)

API local FastAPI que conecta el visual «Asistente DR360» de Power BI con el motor `ia/dr360_nlq.py` (Gemini, validación con sqlglot y Neon en solo lectura).

## Endpoints

| Método | Ruta | Autenticación | Función |
|---|---|---|---|
| GET | `/salud` | No | Estado mínimo; no devuelve datos sensibles |
| GET | `/sesion` | Código | Comprueba el código de sesión |
| POST | `/consultar` | Código | `{pregunta}`: Gemini genera el SQL, la API lo valida y devuelve el SQL y un `id` de aprobación de un solo uso que vence en 5 min. Si el SQL es rechazado o la pregunta no se puede responder, no se emite `id` |
| POST | `/ejecutar` | Código | `{id}`: ejecuta solo el SQL guardado en el servidor para ese `id`, después de revalidarlo. Devuelve resultados, narrativa P→E→H→A→KPI y cifras no trazables. Si el cliente envía SQL, se ignora |

## Controles

- Se reutilizan el validador de sqlglot, el usuario `dataretail_bi` (solo `SELECT`), la transacción `READ ONLY`, el `statement_timeout` de 15 s y el límite de 200 filas.
- **Código de sesión aleatorio:** se genera al iniciar la API y solo aparece en la consola del operador. Se compara por hash. Vence a las 8 h o al detener la API. Tras 5 intentos fallidos por minuto, el cliente queda bloqueado.
- **Límite de uso:** 10 llamadas por minuto por cliente.
- **Errores genéricos:** no se muestran mensajes del driver ni de Gemini. Los registros guardan solo método, ruta, estado y origen.
- **CORS restringido:** por defecto solo admite el origen `null`, propio del iframe aislado de los visuales. Incluye `Access-Control-Allow-Private-Network`. Se configura con `DR360_CORS_ORIGINS`.
- **Superficie mínima:** sin `/docs` ni `/openapi.json`. En local escucha solo en `127.0.0.1`. Si existe `PORT` (Render), escucha en `0.0.0.0` y exige `DR360_CODIGO_ACCESO`.

**Límite de este esquema:** el código de sesión es un secreto compartido por sesión, no una identidad por usuario. Sirve para una demo local; un despliegue público necesitaría autenticación por usuario.

## Ejecutar

Requiere Python 3.13, `fastapi uvicorn google-genai sqlglot "psycopg[binary]" certifi python-dotenv` y las variables `NEON_*` y `GEMINI_API_KEY` (en el entorno o en el `.env` local, nunca versionado).

```
python ia/api/app.py          # muestra el código de sesión en consola
python -m pytest ia/api/test_api.py -q
```
