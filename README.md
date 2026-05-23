# INSPECTORIA v11.0

## Despliegue en Railway (gratis)

1. Crea cuenta en https://railway.app
2. Nuevo proyecto → "Deploy from GitHub repo"
3. Sube esta carpeta a un repositorio de GitHub
4. Railway detecta automáticamente el Procfile y despliega

## Agregar PDFs después del despliegue

Los PDFs van en:
- `normas_pdf/` → normas técnicas (API, ASME, ISO, etc.)
- `capacitaciones_pdf/` → materiales de capacitación

**IMPORTANTE:** En Railway los archivos no persisten entre reinicios.
Para PDFs permanentes usa Railway Volumes o sube los PDFs al repo.

## Variables de entorno (opcionales)

Ninguna requerida. El puerto lo asigna Railway automáticamente.
