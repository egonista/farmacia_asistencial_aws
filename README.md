# CESFAM Farmacia Asistencial — Arquitectura Distribuida en AWS

Plataforma web y API RESTful para la gestión y simulación asistencial de una **Farmacia de Atención Primaria de Salud (CESFAM)** en Chile (dispensación gratuita con `$0` copago, control **FEFO**, garantías **GES/AUGE**, libro foliado de **Controlados ISP**, abastecimiento **CENABAST**, **Carros Clínicos** y **Escenarios de Simulación**), desplegada bajo una arquitectura distribuida y segura en **Amazon Web Services (`us-east-1`)**.

- **Institución:** Universidad Tecnológica de Chile — INACAP
- **Asignatura:** Programación Backend — Evaluación N.º 4
- **Autor:** Egon Muñoz Muttel
- **Repositorio:** `https://github.com/egonista/farmacia_asistencial_aws`
- **Documentación técnica de entrega:** Informe técnico institucional (entregado por separado para evaluación académica).

---

## Arquitectura Distribuida en AWS (`us-east-1`)

```text
                        ┌──────────────────────────────────────────────┐
                        │           Usuario / Navegador Web            │
                        └──────────────────────┬───────────────────────┘
                                               │ HTTP (Puerto 80)
                                               ▼
                        ┌──────────────────────────────────────────────┐
                        │   EC2 Frontend (ec2-cesfam-frontend)         │
                        │   <EC2_FRONTEND_ID> · Ubuntu 26.04           │
                        │   t3.micro · Nginx :80 · frontend/index.html │
                        │   SG: frontend-web-sg                        │
                        └──────────────────────┬───────────────────────┘
                                               │ HTTPS + JSON + Bearer JWT
                                               ▼
                        ┌──────────────────────────────────────────────┐
                        │   Amazon API Gateway (HTTP API)              │
                        │   cesfam-farmacia-api (ID: <API_GATEWAY_ID>) │
                        │   Ruta: ANY /{proxy+} · CORS restringido     │
                        │   Throttling: 2 req/s · Ráfaga (burst): 5    │
                        └──────────────────────┬───────────────────────┘
                                               │ HTTP (Puerto 8000)
                                               ▼
┌──────────────────────────────┐  ┌────────────────────────────────────────────┐  ┌─────────────────────────────────┐
│ Amazon CloudWatch + SNS      │  │   EC2 Backend (ec2-cesfam-backend)         │  │ Amazon S3 (Privado)             │
│ Alarma: alarma-cpu-cesfam-   │◄─┤   <EC2_BACKEND_ID> · Ubuntu 26.04          ├─►│ <S3_BUCKET>                     │
│ backend (CPU > 70% / 5 min)  │  │   t3.micro · Django + DRF + SimpleJWT      │  │ Block Public Access + SSE-S3    │
│ Tópico: alerta-cpu-cesfam    │  │   Gunicorn :8000 · SG: backend-drf-sg      │  │ Versionado · Presigned URL s3v4 │
└──────────────────────────────┘  │   IAM Profile: LabInstanceProfile          │  └─────────────────────────────────┘
                                  └──────────────────────┬─────────────────────┘
                                                         │ PostgreSQL TCP :5432
                                                         │ TLS (sslmode=require)
                                                         ▼
                                  ┌────────────────────────────────────────────┐
                                  │   Amazon RDS PostgreSQL 16.15-R1           │
                                  │   cesfam-farmacia-rds · db.t4g.micro       │
                                  │   BD: cesfam_farmacia_db (Privada)         │
                                  │   SG: rds-postgres-sg (solo backend-drf-sg)│
                                  │   Cifrado KMS aws/rds · Backups 7 días     │
                                  │   Snapshot: snap-cesfam-farmacia-inicial   │
                                  └────────────────────────────────────────────┘
```

### Componentes principales

| Capa | Servicio AWS | Identificador / Detalle | Seguridad aplicada |
| :--- | :--- | :--- | :--- |
| **Presentación** | Amazon EC2 (`ec2-cesfam-frontend`) | `<EC2_FRONTEND_ID>` · Ubuntu 26.04 · `t3.micro` · Nginx `:80` | `frontend-web-sg` (HTTP 80), consume JSON vía JWT sin acceso directo a RDS. |
| **Puerta de Enlace** | Amazon API Gateway (HTTP API) | `cesfam-farmacia-api` (`<API_GATEWAY_ID>`) · `ANY /{proxy+}` | HTTPS gestionado, CORS por origen específico, Rate Limit `2 req/s` y ráfaga `5` (`HTTP 429`). |
| **Aplicación / API** | Amazon EC2 (`ec2-cesfam-backend`) | `<EC2_BACKEND_ID>` · Ubuntu 26.04 · `t3.micro` · Gunicorn `:8000` | `backend-drf-sg`, IAM `LabInstanceProfile`, Argon2id, JWT Bearer (`HTTP 401`), cabeceras de seguridad. |
| **Base de Datos** | Amazon RDS PostgreSQL | `cesfam-farmacia-rds` · PostgreSQL `16.15-R1` · `db.t4g.micro` | **Acceso público: No**, `rds-postgres-sg` (`5432` solo desde `backend-drf-sg`), cifrado `aws/rds`, TLS `sslmode=require`. |
| **Almacenamiento** | Amazon S3 | `<S3_BUCKET>` (`us-east-1`) | Block Public Access, Versionado, cifrado `SSE-S3`, IAM sin credenciales estáticas, URLs prefirmadas `s3v4`. |
| **Observabilidad** | Amazon CloudWatch + SNS | `alarma-cpu-cesfam-backend` → `alerta-cpu-cesfam` | Monitoreo de `CPUUtilization > 70%` (ventana de 5 min) con alerta por correo vía SNS. |

---

## Requisitos previos

- **Python 3.12+** (verificado en Python 3.12 – 3.14)
- **Git**
- **Dependencias principales** ([requirements.txt](requirements.txt)):
  - `Django>=5.2,<7.0`, `djangorestframework>=3.15`, `djangorestframework-simplejwt>=5.3`
  - `django-filter>=24.3`, `django-cors-headers>=4.4`, `whitenoise>=6.7`
  - `argon2-cffi>=23.1`, `cryptography>=43.0`, `pyotp>=2.9`
  - `psycopg2-binary>=2.9`, `django-storages[s3]>=1.14`, `boto3>=1.35`, `gunicorn>=22.0`
  - `openpyxl>=3.1`, `reportlab>=4.2`, `qrcode>=7.4`, `Pillow>=10.4`, `pymongo>=4.8`
- **Base de datos:** SQLite local por defecto (`db.sqlite3`) si no existe `.env`, o **PostgreSQL 16+** (Amazon RDS en producción).
- **Servidor web (Frontend EC2):** Nginx en Ubuntu 26.04.

---

## Variables de entorno (`.env.example`)

El proyecto carga variables desde `.env` en la raíz (sin dependencias externas, ver [config/settings.py](config/settings.py)). **Nunca se debe versionar `.env` en Git** (excluido en [.gitignore](.gitignore)); utiliza [.env.example](.env.example) como plantilla:

| Variable | Ejemplo / Valor esperado | Descripción |
| :--- | :--- | :--- |
| `DJANGO_SECRET_KEY` | `<CLAVE_SECRETA_LARGA_Y_ALEATORIA>` | Clave criptográfica obligatoria en producción (`DEBUG=False`), sin prefijo `django-insecure-`. |
| `DJANGO_DEBUG` | `False` *(por defecto / prod)* / `True` *(dev)* | Desactiva trazas de depuración en producción. |
| `DJANGO_ALLOWED_HOSTS` | `<IP_EC2_BACKEND>,<API_GATEWAY_HOST>,localhost,127.0.0.1` | Hosts/dominios autorizados por Django (por defecto `localhost,127.0.0.1`). |
| `CSRF_TRUSTED_ORIGINS` | `http://<IP_EC2_BACKEND>,https://<API_GATEWAY_HOST>` | Orígenes confiables para validación CSRF. |
| `FERNET_KEY` | `<CLAVE_FERNET_BASE64_32_BYTES>` | Clave simétrica Fernet/AES (sin valor por defecto en código). |
| `DB_ENGINE` | `postgresql` *(prod)* / `sqlite` *(local)* | Motor de base de datos relacional. |
| `DB_NAME` | `cesfam_farmacia_db` | Nombre de la base de datos en PostgreSQL RDS. |
| `DB_USER` | `<DB_USER>` | Usuario de la base de datos. |
| `DB_PASSWORD` | `<DB_PASSWORD>` | Contraseña de RDS (solo en `.env`, nunca en repositorio). |
| `DB_HOST` | `<RDS_ENDPOINT>` | Endpoint privado del servidor Amazon RDS. |
| `DB_PORT` | `5432` | Puerto PostgreSQL. |
| `DB_SSLMODE` | `require` | Fuerza conexión cifrada TLS hacia Amazon RDS. |
| `USE_S3` | `True` *(prod)* / `False` *(local)* | Activa `django-storages` (`S3Storage`) para `static/` y `media/`. |
| `AWS_STORAGE_BUCKET_NAME` | `<S3_BUCKET>` | Nombre del bucket privado en Amazon S3. |
| `AWS_S3_REGION_NAME` | `us-east-1` | Región AWS del bucket S3. |
| `CORS_ALLOW_ALL_ORIGINS` | `False` | Deshabilita comodín `*` en producción. |
| `CORS_ALLOWED_ORIGINS` | `http://<IP_EC2_FRONTEND>` | Lista separada por comas de orígenes permitidos para el frontend. |
| `MODO_SIMULACION_DOCENTE` | `False` | Controla el selector rápido de roles en `/login/` y barra superior (opcional). |
| `SEED_USER_PASSWORD` | `<PASSWORD_INICIAL_TALLER>` | Contraseña inicial usada por `manage.py seed_cesfam` (configurar siempre en `.env` de despliegue). |
| `SEED_QF_PIN` | `<PIN_QF_CONTROLADOS>` | PIN 2FA inicial de Químico Farmacéutico para `seed_cesfam`. |

---

## Endpoints de la API RESTful

- **URL base en AWS (API Gateway):** `<API_GATEWAY_URL>` *(ej. `https://<API_GATEWAY_ID>.execute-api.us-east-1.amazonaws.com`)*
- **Autenticación por defecto:** `JWTAuthentication` (`Authorization: Bearer <access_token>`) + `SessionAuthentication`.
- **Vigencia de tokens (`SIMPLE_JWT`):** `ACCESS_TOKEN_LIFETIME = 60 min`, `REFRESH_TOKEN_LIFETIME = 1 día`.
- **Paginación:** `PageNumberPagination` (`PAGE_SIZE = 25`).

| Endpoint | Métodos HTTP | Autenticación / Permisos | Descripción y filtros soportados |
| :--- | :--- | :--- | :--- |
| `/api/health/` | `GET` | Público (`AllowAny`) | Estado de salud del servicio backend y conectividad a BD (sin exponer nombre interno de BD). |
| `/api/token/` | `POST` | Público | Autentica credenciales (`username`, `password`) y retorna par de tokens JWT (`access`, `refresh`). |
| `/api/token/refresh/` | `POST` | Público (con `refresh` válido) | Renueva el token de acceso (`access`) usando el token `refresh`. |
| `/api/categorias/` | `GET`, `POST`, `PUT`, `PATCH`, `DELETE` | `IsAuthenticated` + escritura solo `admin`/`quimico` | Catálogo de categorías farmacológicas (`CategoriaMedicamento`). |
| `/api/medicamentos/` | `GET`, `POST`, `PUT`, `PATCH`, `DELETE` | `IsAuthenticated` + escritura solo `admin`/`quimico` | Arsenal farmacológico. Filtros: `categoria`, `es_controlado`, `activo`. Búsqueda: `codigo`, `nombre_generico`, `nombre_comercial`. Valida `stock_minimo <= stock_maximo`. |
| `/api/lotes/` | `GET`, `POST`, `PUT`, `PATCH` *(sin `DELETE`)* | `IsAuthenticated` + lectura `admin`/`quimico`/`tecnico`, escritura `admin`/`quimico` | Lotes ordenados por `fecha_vencimiento` (FEFO), protegiendo `cantidad_actual` y `en_cuarentena` contra alteración directa. |
| `/api/pacientes/` | `GET`, `POST`, `PUT`, `PATCH`, `DELETE` | `IsAuthenticated` + lectura `admin`/`quimico`/`tecnico`, escritura `admin`/`quimico`, borrado solo `admin` | Padrón de pacientes activos con validación RUT Módulo 11. Búsqueda: `rut`, `nombres`, `apellido_paterno`. |
| `/api/recetas/` | `GET`, `POST`, `PUT`, `PATCH` *(sin `DELETE`)* | `IsAuthenticated` + lectura/alta `admin`/`quimico`/`tecnico`, edición solo `admin`/`quimico` | Recetas médicas. Protege `autorizada_qf`, `estado` y evita alterar `tipo` en edición. Valida `fecha_vencimiento >= fecha_emision`. |
| `/api/dispensaciones/` | `GET`, `POST` *(sin `PUT`/`PATCH`/`DELETE`)* | `IsAuthenticated` + lectura `admin`/`quimico`/`tecnico`, alta solo `quimico`/`tecnico` | Registros de dispensación (`$0` copago). Asigna `usuario_dispensador` automáticamente desde la sesión autenticada. |

> **Nota RBAC:** Los permisos de la API REST replican la matriz RBAC del portal web, bloqueando con `HTTP 403 Forbidden` al Personal Clínico y restringiendo escrituras/eliminaciones según rol. Toda solicitud sin token válido hacia rutas protegidas responde `HTTP 401 Unauthorized`.

### Ejemplos rápidos con `curl`

```bash
# 1. Verificar salud del servicio vía API Gateway
curl -i <API_GATEWAY_URL>/api/health/

# 2. Obtener token JWT
curl -X POST <API_GATEWAY_URL>/api/token/ \
  -H "Content-Type: application/json" \
  -d '{"username":"<usuario>","password":"<password>"}'

# 3. Consultar medicamentos con Bearer Token
curl <API_GATEWAY_URL>/api/medicamentos/ \
  -H "Authorization: Bearer <ACCESS_TOKEN>"

# 4. Renovar token de acceso
curl -X POST <API_GATEWAY_URL>/api/token/refresh/ \
  -H "Content-Type: application/json" \
  -d '{"refresh":"<REFRESH_TOKEN>"}'
```

---

## Instrucciones de despliegue

### A. Ejecución local rápida (SQLite)

Por seguridad, el proyecto inicia con `DJANGO_DEBUG=False` por defecto. Para desarrollo local rápido, activa `DJANGO_DEBUG=True` (o define `DJANGO_SECRET_KEY` en tu `.env` local):

```bash
# 1. Clonar repositorio
git clone https://github.com/egonista/farmacia_asistencial_aws.git
cd farmacia_asistencial_aws

# 2. Crear y activar entorno virtual
python -m venv venv
# Windows (PowerShell): .\venv\Scripts\Activate.ps1
# Linux / macOS:        source venv/bin/activate

# 3. Habilitar modo desarrollo local (o copiar .env.example a .env)
# Windows (PowerShell): $env:DJANGO_DEBUG="True"
# Linux / macOS:        export DJANGO_DEBUG=True

# 4. Instalar dependencias, migrar y poblar datos iniciales
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_cesfam

# 5. Validar y levantar servidor local
python manage.py check
python manage.py runserver 127.0.0.1:8000
```

### B. Despliegue en producción sobre AWS (`us-east-1`)

#### 1. Infraestructura base (RDS, S3 y Security Groups)
1. Crear los Security Groups:
   - `frontend-web-sg`: entrada TCP `80` (y `22` restringido para administración).
   - `backend-drf-sg`: entrada TCP `8000` (y `22` restringido).
   - `rds-postgres-sg`: entrada TCP `5432` **restringida exclusivamente** al ID de `backend-drf-sg`.
2. Crear instancia **Amazon RDS PostgreSQL 16** (`cesfam-farmacia-rds`, `db.t4g.micro`, BD `cesfam_farmacia_db`, **Acceso público: No**, cifrado `aws/rds`, retención de copias automáticas 7 días) y generar snapshot inicial `snap-cesfam-farmacia-inicial`.
3. Crear bucket **Amazon S3** (`<S3_BUCKET>`) con **Block Public Access** activado, **Versionado** habilitado y cifrado **SSE-S3**.

#### 2. Instancia EC2 Backend (`ec2-cesfam-backend`)
Asociar el perfil IAM `LabInstanceProfile` y el grupo `backend-drf-sg`, luego ejecutar vía SSH / EC2 Instance Connect:

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip git libpq-dev
git clone https://github.com/egonista/farmacia_asistencial_aws.git
cd farmacia_asistencial_aws
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

# Crear .env basado en .env.example con claves y credenciales reales (sin subir a Git)
cp .env.example .env
nano .env

# Aplicar migraciones sobre RDS, poblar datos (usando SEED_USER_PASSWORD y SEED_QF_PIN del .env), recopilar estáticos a S3 y validar
python manage.py migrate
python manage.py seed_cesfam
python manage.py collectstatic --noinput
python manage.py check

# Levantar servidor WSGI Gunicorn en puerto 8000
nohup gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 2 > gunicorn.log 2>&1 &
curl -s http://127.0.0.1:8000/api/health/
```

#### 3. Amazon API Gateway (HTTP API)
1. Crear HTTP API `cesfam-farmacia-api` con integración HTTP hacia `http://<IP_EC2_BACKEND>:8000/{proxy}` y ruta `ANY /{proxy+}` en etapa `$default` (auto-deploy).
2. Configurar **CORS** permitiendo el origen del frontend (`http://<IP_EC2_FRONTEND>`), cabeceras `authorization`, `content-type` y métodos `GET, POST, PUT, PATCH, DELETE, OPTIONS`.
3. Configurar **Limitación controlada (Throttling)** en la etapa `$default`: tasa `2 req/s` y ráfaga `5`.

#### 4. Instancia EC2 Frontend (`ec2-cesfam-frontend`)
Asociar `frontend-web-sg`, instalar Nginx y publicar [frontend/index.html](frontend/index.html) apuntando a la URL de API Gateway:

```bash
sudo apt update && sudo apt install -y nginx git
git clone https://github.com/egonista/farmacia_asistencial_aws.git
sudo cp farmacia_asistencial_aws/frontend/index.html /var/www/html/index.html
sudo sed -i 's|<API_GATEWAY_URL>|https://<API_GATEWAY_ID>.execute-api.us-east-1.amazonaws.com|g' /var/www/html/index.html
sudo systemctl enable --now nginx && sudo systemctl restart nginx
```

#### 5. Monitoreo en Amazon CloudWatch + SNS
- Crear alarma `alarma-cpu-cesfam-backend` sobre la métrica `EC2 > CPUUtilization` de `ec2-cesfam-backend` con umbral `> 70%` en periodo de `5 minutos`, vinculada al tópico SNS `alerta-cpu-cesfam`.

---

## Perfiles base (4 roles RBAC)

Las contraseñas iniciales y el PIN 2FA del comando `python manage.py seed_cesfam` se configuran mediante las variables de entorno `SEED_USER_PASSWORD` y `SEED_QF_PIN` (nunca se publican credenciales reales en el repositorio).

| Rol (RBAC) | Usuario | Correo | PIN 2FA | Alcance funcional |
| :--- | :--- | :--- | :---: | :--- |
| **Administrador (Docente)** | `admin` | `egon.munoz@cesfam.cl` | `SEED_QF_PIN` | Gestión integral, usuarios/cursos, escenarios, inventario, CENABAST, carros clínicos, reportes y respaldo BD. |
| **Químico Farmacéutico** | `qf_suazo` | `renato.suazo@cesfam.cl` | `SEED_QF_PIN` | Libro Oficial de Controlados ISP, visación de recetas retenidas, aprobación CENABAST, cuarentena/bajas y reportes. |
| **Técnico en Farmacia** | `tecnico_alvarez` | `rodrigo.alvarez@cesfam.cl` | — | Ventanilla de dispensación FEFO, traspasos Bodega → Vitrina, reposición de carros clínicos. |
| **Personal Clínico** | `enfermera_gonzalez` | `camila.gonzalez@cesfam.cl` | — | Consulta de arsenal farmacológico y registro de consumos de emergencia en Carro de Paro (`403` en módulos restringidos). |

---

## Verificación y pruebas automatizadas

```bash
# Verificación de integridad de configuración Django
python manage.py check

# Suite de pruebas unitarias, integración y seguridad
python manage.py test core -v 2

# Smoke test de vistas y matriz RBAC
python verify_views.py
```
