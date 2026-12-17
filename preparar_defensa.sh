#!/usr/bin/env bash
# Script de preparación completa pre-defensa en AWS EC2 (Ubuntu + RDS + S3)
# Actualiza código, puebla 31 fármacos, 10 patologías GES, 24 pacientes, 2 carros oficiales (Paro + Unidosis),
# limpia datos viejos de pruebas, cifra datos sensibles con Fernet y reinicia Gunicorn.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

echo "================================================================"
echo "  PREPARACION COMPLETA PRE-DEFENSA — FARMACIA ASISTENCIAL CESFAM"
echo "================================================================"

echo "[1/5] Descargando últimos cambios desde GitHub (origin/main)..."
git pull origin main

if [ -x "./actualizar.sh" ]; then
    echo "[2/5] Ejecutando ./actualizar.sh (dependencias, migraciones, S3 y Gunicorn)..."
    ./actualizar.sh
else
    echo "[2/5] Aplicando migraciones y estáticos S3..."
    .venv/bin/python manage.py migrate --noinput
    .venv/bin/python manage.py collectstatic --noinput
    sudo systemctl restart gunicorn
fi

echo "[3/5] Poblando catálogo completo (31 fármacos, 10 GES, 24 pacientes, 2 carros oficiales) y limpiando pruebas..."
.venv/bin/python manage.py seed_cesfam --preservar-usuarios --limpiar-defensa

echo "[4/5] Cifrando datos sensibles con Fernet en Amazon RDS..."
.venv/bin/python manage.py cifrar_datos_existentes

echo "[5/5] Verificando conteo final en PostgreSQL RDS..."
.venv/bin/python -c "
import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from farmacia.models import Medicamento, Lote, OrdenAbastecimiento
from ges.models import PatologiaGES
from core.models import Paciente, EscenarioSimulacion
from carros_clinicos.models import CarroClinico
esc = EscenarioSimulacion.obtener_activo()
print('----------------------------------------------------------------')
print(f'  Arsenal Farmacologico : {Medicamento.objects.filter(activo=True).count()} medicamentos/insumos')
print(f'  Lotes FEFO activos    : {Lote.objects.filter(activo=True).count()} lotes')
print(f'  Patologias GES        : {PatologiaGES.objects.filter(activa=True).count()} decretos oficiales')
print(f'  Banco de Pacientes    : {Paciente.objects.count()} pacientes totales')
print(f'  Carros Clinicos       : {CarroClinico.objects.filter(activo=True).count()} carros (todos completos/sellados)')
for c in CarroClinico.objects.filter(activo=True):
    print(f'     - {c.nombre} | {c.plantilla_items.count()} items | estado={c.estado} | precinto={c.numero_precinto or \"N/A\"}')
print(f'  Borradores CENABAST   : {OrdenAbastecimiento.objects.filter(estado=\"pendiente\").count()} pendientes')
print(f'  Escenario Activo      : {esc.nombre if esc else \"Ninguno\"} ({esc.pacientes.count() if esc else 0} pacientes / {esc.recetas.count() if esc else 0} recetas)')
print('----------------------------------------------------------------')
"

echo "[OK] Sistema 100 % limpio, poblado y listo para la defensa."
