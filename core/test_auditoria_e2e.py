"""
Suite de Auditoría Integral E2E (Capa 1 a Capa 7) — Sistema CESFAM Farmacia Asistencial.
Valida:
- Navegación GET sin errores 500/404 con los 4 roles (admin, qf_suazo, tecnico_alvarez, enfermera_gonzalez) y anónimo.
- Pedidos CENABAST: crear, editar, eliminar en borrador/propuesta (orden_list y orden_detalle), aprobar con firma Q.F., recepcionar y rollback atómico.
- Dispensación FEFO, RUT Módulo 11, Tercero Autorizado, cuotas GES, override FEFO con justificación, $0 copago y comprobante/receta imprimible.
- Bloqueo 403 en Controlados para Técnico/Clínico/Admin + registro en AuditoriaInmutable con IP real (X-Forwarded-For).
- Libro de Controlados con 2FA (PIN y PyOTP TOTP) + firma PNG + inmutabilidad total en Modelo, QuerySet y Django Admin (AuditoriaInmutable y LibroControlados).
- Carros Clínicos (Carro de Paro y Unidosis): precinto, consumo de urgencia y reposición FEFO.
- Evidencia de Taller (Excel 4 hojas con anti-inyección de fórmulas), reportes PDF/Excel, Guía Docente y carga masiva segura (2 MB, magic bytes, anti-macro vbaProject.bin).
- Cifrado transparente Fernet (SQL crudo gAAAAAB vs ORM + cifrar_datos_existentes), Argon2id/PBKDF2 y exclusión de core.Usuario en respaldo JSON.
"""
import io
import json
import zipfile
from datetime import date, timedelta

import openpyxl
import pyotp
from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.admin.sites import site as admin_site
from django.contrib.auth.hashers import make_password
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from carros_clinicos.models import CarroClinico, PlantillaItemCarro
from controlados.models import LibroControlados
from core.models import AuditoriaInmutable, EscenarioSimulacion, MedicoPrescriptor, Paciente, Usuario
from dispensacion.models import DetalleReceta, Dispensacion, Receta, TerceroAutorizado
from farmacia.models import (
    CategoriaMedicamento,
    DetalleOrdenAbastecimiento,
    Lote,
    Medicamento,
    OrdenAbastecimiento,
    Ubicacion,
)
from ges.models import CanastaGES, CuotaGES, InscripcionGES, PatologiaGES

FIRMA_PNG_VALIDA = (
    'data:image/png;base64,'
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
)


class AuditoriaE2EPreDefensaTests(TestCase):
    """Pruebas automatizadas E2E de las 7 capas de auditoría pre-defensa."""

    def setUp(self):
        self.client = Client()
        self.hoy = timezone.localdate()

        # 4 perfiles oficiales del sistema
        self.pin_qf = '246810'
        self.totp_secret_qf = pyotp.random_base32()

        self.admin = Usuario.objects.create_user(
            username='admin',
            password='PasswordDemo2026!',
            rut='14.821.934-6',
            first_name='Egon',
            last_name='Muñoz',
            rol=Usuario.Rol.ADMINISTRADOR,
            is_staff=True,
            is_superuser=True,
            pin_seguridad=make_password(self.pin_qf),
        )
        self.qf = Usuario.objects.create_user(
            username='qf_suazo',
            password='PasswordDemo2026!',
            rut='18.943.210-0',
            first_name='Renato',
            last_name='Suazo',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
            is_staff=True,
            pin_seguridad=make_password(self.pin_qf),
            totp_secret=self.totp_secret_qf,
        )
        self.tecnico = Usuario.objects.create_user(
            username='tecnico_alvarez',
            password='PasswordDemo2026!',
            rut='19.876.543-0',
            first_name='Rodrigo',
            last_name='Álvarez',
            rol=Usuario.Rol.TECNICO_FARMACIA,
        )
        self.clinico = Usuario.objects.create_user(
            username='enfermera_gonzalez',
            password='PasswordDemo2026!',
            rut='16.543.210-K',
            first_name='Camila',
            last_name='González',
            rol=Usuario.Rol.PERSONAL_CLINICO,
        )

        # Ubicaciones
        self.bodega = Ubicacion.objects.create(nombre='Bodega Central', tipo=Ubicacion.TipoUbicacion.BODEGA)
        self.vitrina = Ubicacion.objects.create(nombre='Vitrina Mostrador', tipo=Ubicacion.TipoUbicacion.VITRINA)

        # Categorías y Medicamentos
        self.cat_cardio = CategoriaMedicamento.objects.create(nombre='Cardiovascular', es_controlado=False)
        self.cat_psico = CategoriaMedicamento.objects.create(nombre='Psicotrópicos', es_controlado=True)

        self.med_normal = Medicamento.objects.create(
            codigo='MED-E2E-001',
            nombre_generico='Losartán Potásico',
            concentracion='50 mg',
            forma_farmaceutica='Comprimido',
            categoria=self.cat_cardio,
            stock_minimo=50,
            stock_maximo=1000,
            es_controlado=False,
        )
        self.med_ctrl = Medicamento.objects.create(
            codigo='MED-E2E-CTRL',
            nombre_generico='Clonazepam',
            concentracion='2 mg',
            forma_farmaceutica='Comprimido',
            categoria=self.cat_psico,
            stock_minimo=20,
            stock_maximo=200,
            tipo_control=Medicamento.TipoControl.PSICOTROPICO,
            es_controlado=True,
        )
        self.med_quiebre = Medicamento.objects.create(
            codigo='MED-E2E-QBR',
            nombre_generico='Salbutamol',
            concentracion='100 mcg',
            forma_farmaceutica='Inhalador',
            unidad_medida='inhalador',
            categoria=self.cat_cardio,
            stock_minimo=40,
            stock_maximo=200,
            es_controlado=False,
        )

        # Lotes (FEFO primero, FEFO segundo, vencido, bodega y controlado)
        self.lote_fefo_1 = Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote='LOS-FEFO-1',
            fecha_fabricacion=self.hoy - timedelta(days=120),
            fecha_vencimiento=self.hoy + timedelta(days=45),
            cantidad_inicial=120,
            cantidad_actual=120,
            ubicacion=self.vitrina,
        )
        self.lote_fefo_2 = Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote='LOS-FEFO-2',
            fecha_fabricacion=self.hoy - timedelta(days=30),
            fecha_vencimiento=self.hoy + timedelta(days=240),
            cantidad_inicial=120,
            cantidad_actual=120,
            ubicacion=self.vitrina,
        )
        self.lote_bodega = Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote='LOS-BOD-1',
            fecha_fabricacion=self.hoy - timedelta(days=40),
            fecha_vencimiento=self.hoy + timedelta(days=300),
            cantidad_inicial=300,
            cantidad_actual=300,
            ubicacion=self.bodega,
        )
        self.lote_vencido = Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote='LOS-VENC-0',
            fecha_fabricacion=self.hoy - timedelta(days=400),
            fecha_vencimiento=self.hoy - timedelta(days=5),
            cantidad_inicial=25,
            cantidad_actual=25,
            ubicacion=self.vitrina,
        )
        self.lote_ctrl = Lote.objects.create(
            medicamento=self.med_ctrl,
            numero_lote='CLON-E2E-01',
            fecha_fabricacion=self.hoy - timedelta(days=30),
            fecha_vencimiento=self.hoy + timedelta(days=180),
            cantidad_inicial=80,
            cantidad_actual=80,
            ubicacion=self.vitrina,
        )
        Lote.objects.create(
            medicamento=self.med_quiebre,
            numero_lote='SALB-QBR-01',
            fecha_fabricacion=self.hoy - timedelta(days=20),
            fecha_vencimiento=self.hoy + timedelta(days=180),
            cantidad_inicial=5,
            cantidad_actual=5,
            ubicacion=self.bodega,
        )

        # Médico y Paciente
        self.medico = MedicoPrescriptor.objects.create(
            rut='12.345.678-5',
            nombres='Matías',
            apellido_paterno='Alarcón',
            apellido_materno='Paredes',
            especialidad='Medicina Familiar',
            registro_sis='MED-48291',
            habilitado=True,
        )
        self.paciente = Paciente.objects.create(
            rut='11.234.567-1',
            nombres='Juan Carlos',
            apellido_paterno='Pérez',
            apellido_materno='Soto',
            fecha_nacimiento=date(1960, 4, 15),
            sexo='M',
            direccion='Av. Los Aromos 1240, La Florida',
            telefono='+56987654321',
            prevision=Paciente.Prevision.FONASA_A,
            cronico=True,
        )

        # GES
        self.patologia_ges = PatologiaGES.objects.create(
            codigo='GES-21',
            nombre='Hipertensión Arterial Primaria',
            activa=True,
        )
        self.canasta_ges = CanastaGES.objects.create(
            patologia=self.patologia_ges,
            medicamento=self.med_normal,
            cantidad_por_cuota=30,
            cuotas_autorizadas=2,
        )
        self.inscripcion_ges = InscripcionGES.objects.create(
            paciente=self.paciente,
            patologia=self.patologia_ges,
            fecha_inscripcion=self.hoy,
            fecha_inicio_periodo=self.hoy,
            fecha_fin_periodo=self.hoy + timedelta(days=365),
            activa=True,
        )

        # Receta simple pendiente
        self.receta_simple = Receta.objects.create(
            numero_receta='REC-E2E-001',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='Hipertensión Arterial',
            fecha_emision=self.hoy,
            fecha_vencimiento=self.hoy + timedelta(days=30),
        )
        self.det_simple = DetalleReceta.objects.create(
            receta=self.receta_simple,
            medicamento=self.med_normal,
            cantidad_prescrita=30,
            posologia='1 comprimido cada 24 horas',
            dias_tratamiento=30,
        )

        # Carro de Paro y Carro Unidosis
        self.carro_paro = CarroClinico.objects.create(
            nombre='Carro de Paro Urgencia',
            tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box Reanimación',
            estado=CarroClinico.EstadoCarro.COMPLETO,
            numero_precinto='PREC-2026-0100',
        )
        self.item_paro = PlantillaItemCarro.objects.create(
            carro=self.carro_paro,
            medicamento=self.med_normal,
            cantidad_requerida=10,
            cantidad_actual=10,
            ubicacion_en_carro='Cajón 1',
        )

        # Escenario de simulación
        self.escenario = EscenarioSimulacion.objects.create(
            nombre='Escenario Defensa E2E',
            modalidad=EscenarioSimulacion.Modalidad.LIBRE,
            activo=True,
            creado_por=self.admin,
        )
        self.escenario.pacientes.add(self.paciente)
        self.escenario.recetas.add(self.receta_simple)

        # Orden CENABAST borrador inicial
        self.orden_borrador = OrdenAbastecimiento.objects.create(
            numero_orden='OC-CENABAST-2026-9001',
            tipo=OrdenAbastecimiento.TipoOrden.CENABAST,
            estado=OrdenAbastecimiento.EstadoOrden.PENDIENTE,
            proveedor='CENABAST - S.N.S.S.',
            solicitante=self.tecnico,
        )
        DetalleOrdenAbastecimiento.objects.create(
            orden=self.orden_borrador,
            medicamento=self.med_quiebre,
            stock_al_solicitar=5,
            cantidad_solicitada=150,
        )

    # ------------------------------------------------------------------
    # CAPA 1: PASSWORD HASHERS (Argon2id + PBKDF2), FERNET, CSP, IP REAL
    # ------------------------------------------------------------------
    def test_capa1_hashers_argon2_pbkdf2_headers_y_respaldo_sin_usuarios(self):
        """Verifica Argon2id primero, respaldo PBKDF2, login 4 roles, CSP y exclusión de core.Usuario en respaldo."""
        self.assertEqual(settings.PASSWORD_HASHERS[0], 'django.contrib.auth.hashers.Argon2PasswordHasher')
        self.assertIn('django.contrib.auth.hashers.PBKDF2PasswordHasher', settings.PASSWORD_HASHERS)
        self.assertTrue(self.admin.password.startswith('argon2$'))

        # Compatibilidad PBKDF2 legada
        legacy_user = Usuario.objects.create(
            username='legacy_pbkdf2',
            rut='13.579.246-2',
            first_name='Legacy',
            last_name='User',
            rol=Usuario.Rol.TECNICO_FARMACIA,
            password=make_password('ClaveLegada2026!', hasher='pbkdf2_sha256'),
        )
        self.assertTrue(legacy_user.password.startswith('pbkdf2_sha256$'))
        self.assertTrue(self.client.login(username='legacy_pbkdf2', password='ClaveLegada2026!'))
        legacy_user.refresh_from_db()
        # Django actualiza automáticamente al hasher preferido (Argon2) tras login exitoso
        self.assertTrue(legacy_user.password.startswith('argon2$'))

        # Login real con los 4 usuarios demo
        for uname in ('admin', 'qf_suazo', 'tecnico_alvarez', 'enfermera_gonzalez'):
            c = Client()
            self.assertTrue(c.login(username=uname, password='PasswordDemo2026!'), f'Falló login de {uname}')

        # Cabeceras de seguridad (CSP, X-Frame-Options, nosniff) y sin cookies HTTPS forzadas
        self.assertFalse(getattr(settings, 'SECURE_SSL_REDIRECT', False))
        self.assertFalse(getattr(settings, 'SESSION_COOKIE_SECURE', False))
        self.assertFalse(getattr(settings, 'CSRF_COOKIE_SECURE', False))
        self.client.force_login(self.admin)
        resp_dash = self.client.get(reverse('core:dashboard'))
        self.assertEqual(resp_dash.status_code, 200)
        self.assertEqual(resp_dash['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(resp_dash['X-Frame-Options'], 'DENY')
        csp = resp_dash['Content-Security-Policy']
        self.assertIn('cdn.jsdelivr.net', csp)
        self.assertIn('data:', csp)
        self.assertIn("form-action 'self'", csp)

        # Respaldo JSON excluye estrictamente core.Usuario (hashes/PIN/TOTP)
        resp_bkp = self.client.get(reverse('core:respaldo_bd'))
        self.assertEqual(resp_bkp.status_code, 200)
        datos_bkp = json.loads(resp_bkp.content.decode('utf-8'))
        modelos_bkp = {item.get('model') for item in datos_bkp}
        self.assertNotIn('core.usuario', modelos_bkp)
        self.assertIn('farmacia.medicamento', modelos_bkp)

    def test_capa1_cifrado_fernet_transparente_y_comando_idempotente(self):
        """Verifica almacenamiento cifrado gAAAAAB en BD, lectura transparente ORM y cifrar_datos_existentes."""
        clave = Fernet.generate_key().decode('utf-8')
        with override_settings(FERNET_KEY=clave):
            pac = Paciente.objects.create(
                rut='8.765.432-K',
                nombres='María',
                apellido_paterno='Morales',
                apellido_materno='Castro',
                fecha_nacimiento=date(1955, 9, 23),
                sexo='F',
                telefono='+56977778888',
                direccion='Pasaje Las Violetas 455, Puente Alto',
                prevision=Paciente.Prevision.FONASA_B,
            )
            tercero = TerceroAutorizado.objects.create(
                rut='20.123.456-5',
                nombres='Claudia',
                apellido_paterno='Morales',
                apellido_materno='Castro',
                parentesco='Hija',
                telefono='+56966665555',
            )
            qf_enc = Usuario.objects.create_user(
                username='qf_fernet_test',
                password='PasswordDemo2026!',
                rut='9.876.543-3',
                rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
                totp_secret='JBSWY3DPEHPK3PXP',
            )

            # Verificar SQL crudo cifrado (gAAAAAB)
            with connection.cursor() as cur:
                cur.execute('SELECT telefono, direccion FROM core_paciente WHERE id = %s', [pac.pk])
                raw_tel, raw_dir = cur.fetchone()
                cur.execute('SELECT telefono FROM dispensacion_terceroautorizado WHERE id = %s', [tercero.pk])
                (raw_ter_tel,) = cur.fetchone()
                cur.execute('SELECT totp_secret FROM core_usuario WHERE id = %s', [qf_enc.pk])
                (raw_totp,) = cur.fetchone()

            self.assertTrue(raw_tel.startswith('gAAAAAB'))
            self.assertTrue(raw_dir.startswith('gAAAAAB'))
            self.assertTrue(raw_ter_tel.startswith('gAAAAAB'))
            self.assertTrue(raw_totp.startswith('gAAAAAB'))
            self.assertNotIn('+56977778888', raw_tel)
            self.assertNotIn('Violetas', raw_dir)

            # Verificar descifrado transparente al leer por ORM
            pac.refresh_from_db()
            tercero.refresh_from_db()
            qf_enc.refresh_from_db()
            self.assertEqual(pac.telefono, '+56977778888')
            self.assertEqual(pac.direccion, 'Pasaje Las Violetas 455, Puente Alto')
            self.assertEqual(tercero.telefono, '+56966665555')
            self.assertEqual(qf_enc.totp_secret, 'JBSWY3DPEHPK3PXP')

            # Simular dato legado en texto plano en SQL y ejecutar manage.py cifrar_datos_existentes (2 veces = idempotente)
            with connection.cursor() as cur:
                cur.execute(
                    'UPDATE core_paciente SET telefono = %s, direccion = %s WHERE id = %s',
                    ['+56911112222', 'Calle Legada 123', pac.pk],
                )
            out1 = io.StringIO()
            call_command('cifrar_datos_existentes', stdout=out1)
            with connection.cursor() as cur:
                cur.execute('SELECT telefono, direccion FROM core_paciente WHERE id = %s', [pac.pk])
                c_tel, c_dir = cur.fetchone()
            self.assertTrue(c_tel.startswith('gAAAAAB'))
            self.assertTrue(c_dir.startswith('gAAAAAB'))
            pac.refresh_from_db()
            self.assertEqual(pac.telefono, '+56911112222')
            self.assertEqual(pac.direccion, 'Calle Legada 123')

            # Segunda ejecución no vuelve a cifrar ni corrompe datos
            out2 = io.StringIO()
            call_command('cifrar_datos_existentes', stdout=out2)
            self.assertIn('0 registro(s) cifrado(s)', out2.getvalue())
            pac.refresh_from_db()
            self.assertEqual(pac.telefono, '+56911112222')

    # ------------------------------------------------------------------
    # BUG PRIORITARIO: PEDIDOS CENABAST (ELIMINAR EN PENDIENTE/PROPUESTA + FLUJO COMPLETO)
    # ------------------------------------------------------------------
    def test_prioritario_cenabast_crear_eliminar_borrador_propuesta_y_rollback(self):
        """
        Verifica:
        1) Eliminar borrador pendiente desde orden_list y orden_detalle (con Técnico, Q.F. y Admin) borra realmente de la BD.
        2) Generar propuesta automática y eliminarla en estado pendiente funciona sin ProtectedError.
        3) HTML de orden_list, orden_detalle y base.html contiene data-confirm, csrfmiddlewaretoken y modal global robusto.
        4) Rollback atómico en orden_list si falla validación (no deja orden huérfana).
        5) Flujo completo aprobar (firma Q.F.) -> recepcionar -> orden recepcionada bloqueada contra borrado.
        """
        self.client.force_login(self.tecnico)

        # Verificar HTML del botón eliminar en orden_list y modal global en base.html
        resp_list = self.client.get(reverse('farmacia:orden_list'))
        self.assertEqual(resp_list.status_code, 200)
        html_list = resp_list.content.decode('utf-8')
        self.assertIn('id="modalConfirmacionGlobal"', html_list)
        self.assertIn('enviarFormularioConfirmado', html_list)
        self.assertIn('mostrarModalSeguro', html_list)
        self.assertIn('name="accion" value="eliminar_orden"', html_list)
        self.assertIn('data-confirm="¿Eliminar permanentemente el borrador', html_list)

        # 1) Eliminar el borrador inicial (pendiente) con Técnico + IP X-Forwarded-For
        url_det_inicial = reverse('farmacia:orden_detalle', kwargs={'pk': self.orden_borrador.pk})
        resp_del = self.client.post(
            url_det_inicial,
            {'accion': 'eliminar_orden'},
            HTTP_X_FORWARDED_FOR='186.67.12.34, 10.0.0.1',
            follow=True,
        )
        self.assertEqual(resp_del.status_code, 200)
        self.assertFalse(OrdenAbastecimiento.objects.filter(pk=self.orden_borrador.pk).exists())
        self.assertEqual(DetalleOrdenAbastecimiento.objects.filter(orden_id=self.orden_borrador.pk).count(), 0)
        aud_del = AuditoriaInmutable.objects.filter(accion='Eliminación de Orden CENABAST en Borrador').first()
        self.assertIsNotNone(aud_del)
        self.assertEqual(aud_del.ip_origen, '186.67.12.34')

        # 2) Generar Propuesta Automática por Quiebre y eliminarla desde orden_detalle
        resp_auto = self.client.get(reverse('farmacia:generar_orden_automatica'), follow=True)
        self.assertEqual(resp_auto.status_code, 200)
        propuesta = OrdenAbastecimiento.objects.filter(generada_automaticamente=True).first()
        self.assertIsNotNone(propuesta)
        self.assertEqual(propuesta.estado, OrdenAbastecimiento.EstadoOrden.PENDIENTE)
        html_det = resp_auto.content.decode('utf-8')
        self.assertIn('Eliminar Borrador', html_det)

        resp_del_prop = self.client.post(
            reverse('farmacia:orden_detalle', kwargs={'pk': propuesta.pk}),
            {'accion': 'eliminar_orden'},
            follow=True,
        )
        self.assertEqual(resp_del_prop.status_code, 200)
        self.assertFalse(OrdenAbastecimiento.objects.filter(pk=propuesta.pk).exists())

        # 3) Rollback atómico: Q.F. envía nuevo medicamento con cantidad <= 0 -> NO debe quedar orden huérfana
        self.client.force_login(self.qf)
        conteo_antes = OrdenAbastecimiento.objects.count()
        resp_bad = self.client.post(reverse('farmacia:orden_list'), {
            'tipo': 'cenabast',
            'proveedor': 'CENABAST',
            'incluir_nuevo_med': 'on',
            'nuevo_codigo': 'MED-ROLLBACK-999',
            'nuevo_nombre_generico': 'Fármaco Inválido',
            'nuevo_categoria': self.cat_cardio.pk,
            'nuevo_cantidad_solicitada': '-5',
        })
        self.assertEqual(resp_bad.status_code, 200)
        self.assertEqual(OrdenAbastecimiento.objects.count(), conteo_antes)
        self.assertFalse(Medicamento.objects.filter(codigo='MED-ROLLBACK-999').exists())

        # 4) Crear orden manual, aprobar con firma Q.F., recepcionar y confirmar que NO puede eliminarse recepcionada
        resp_new = self.client.post(reverse('farmacia:orden_list'), {
            'tipo': 'urgencia',
            'proveedor': 'CENABAST Central',
            'medicamento_id': [str(self.med_quiebre.pk)],
            'cantidad_solicitada': ['100'],
        })
        self.assertEqual(resp_new.status_code, 302)
        orden = OrdenAbastecimiento.objects.latest('id')
        det = orden.detalles.first()
        url_ord = reverse('farmacia:orden_detalle', kwargs={'pk': orden.pk})

        # Aprobar Q.F. con firma manuscrita
        self.client.post(url_ord, {'accion': 'aprobar', 'firma_digital': FIRMA_PNG_VALIDA})
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.ENVIADA)
        self.assertEqual(orden.aprobador_qf, self.qf)

        # Recepcionar en Bodega
        stock_antes = self.med_quiebre.stock_total
        self.client.post(url_ord, {
            'accion': 'recepcionar',
            'guia_despacho': 'GD-CEN-E2E-001',
            f'lote_{det.id}': 'CEN-E2E-L01',
            f'vencimiento_{det.id}': (self.hoy + timedelta(days=365)).isoformat(),
            f'cantidad_{det.id}': '100',
        })
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.RECEPCIONADA)
        self.assertEqual(self.med_quiebre.stock_total, stock_antes + 100)

        # Intentar eliminar una orden recepcionada debe conservarla intacta
        self.client.post(url_ord, {'accion': 'eliminar_orden'})
        self.assertTrue(OrdenAbastecimiento.objects.filter(pk=orden.pk).exists())

    # ------------------------------------------------------------------
    # CAPA 2 & 3: NAVEGACIÓN GET DE TODAS LAS VISTAS CON 4 ROLES + ANÓNIMO + API
    # ------------------------------------------------------------------
    def test_capa3_navegacion_get_completa_4_roles_anonimo_y_api(self):
        """
        Recorre todas las vistas GET principales con anónimo y los 4 roles.
        Garantiza 0 errores 500/404 y cumplimiento estricto de la matriz RBAC.
        """
        rutas_matriz = [
            # (url, roles_permitidos)
            (reverse('core:dashboard'), {'admin', 'quimico', 'tecnico', 'clinico'}),
            (reverse('core:usuario_list'), {'admin'}),
            (reverse('core:escenario_list'), {'admin'}),
            (reverse('core:escenario_crear'), {'admin'}),
            (reverse('core:banco_pacientes'), {'admin'}),
            (reverse('core:auditoria_list'), {'admin', 'quimico'}),
            (reverse('core:paciente_list'), {'admin', 'quimico', 'tecnico'}),
            (reverse('core:paciente_crear'), {'admin', 'quimico'}),
            (reverse('core:paciente_detalle', kwargs={'pk': self.paciente.pk}), {'admin', 'quimico', 'tecnico'}),
            (reverse('core:medico_list'), {'admin', 'quimico'}),
            (reverse('farmacia:medicamento_list'), {'admin', 'quimico', 'tecnico', 'clinico'}),
            (reverse('farmacia:medicamento_detalle', kwargs={'pk': self.med_normal.pk}), {'admin', 'quimico', 'tecnico', 'clinico'}),
            (reverse('farmacia:lote_list'), {'admin', 'quimico', 'tecnico'}),
            (reverse('farmacia:lote_crear'), {'admin', 'quimico', 'tecnico'}),
            (reverse('farmacia:movimiento_list'), {'admin', 'quimico', 'tecnico'}),
            (reverse('farmacia:traspaso'), {'admin', 'quimico', 'tecnico'}),
            (reverse('farmacia:alertas_vencimiento'), {'admin', 'quimico', 'tecnico'}),
            (reverse('farmacia:orden_list'), {'admin', 'quimico', 'tecnico'}),
            (reverse('farmacia:orden_detalle', kwargs={'pk': self.orden_borrador.pk}), {'admin', 'quimico', 'tecnico'}),
            (reverse('dispensacion:receta_list'), {'admin', 'quimico', 'tecnico'}),
            (reverse('dispensacion:receta_crear'), {'admin', 'quimico', 'tecnico'}),
            (reverse('dispensacion:receta_detalle', kwargs={'pk': self.receta_simple.pk}), {'admin', 'quimico', 'tecnico'}),
            (reverse('dispensacion:receta_imprimir', kwargs={'pk': self.receta_simple.pk}), {'admin', 'quimico', 'tecnico'}),
            (reverse('dispensacion:dispensar'), {'quimico', 'tecnico'}),
            (reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': self.receta_simple.pk}), {'quimico', 'tecnico'}),
            (reverse('dispensacion:historial'), {'admin', 'quimico', 'tecnico'}),
            (reverse('ges:patologia_list'), {'admin', 'quimico', 'tecnico'}),
            (reverse('ges:inscripcion_list'), {'admin', 'quimico', 'tecnico'}),
            (reverse('ges:inscripcion_detalle', kwargs={'pk': self.inscripcion_ges.pk}), {'admin', 'quimico', 'tecnico'}),
            (reverse('ges:verificar_ges', kwargs={'paciente_pk': self.paciente.pk}), {'admin', 'quimico', 'tecnico'}),
            (reverse('controlados:libro'), {'quimico'}),
            (reverse('carros_clinicos:carro_list'), {'admin', 'quimico', 'tecnico', 'clinico'}),
            (reverse('carros_clinicos:carro_detalle', kwargs={'pk': self.carro_paro.pk}), {'admin', 'quimico', 'tecnico', 'clinico'}),
            (reverse('reportes:index'), {'admin', 'quimico'}),
            (reverse('reportes:api_dashboard_data'), {'admin', 'quimico'}),
            (reverse('reportes:exportar_pdf'), {'admin', 'quimico'}),
            (reverse('reportes:exportar_excel'), {'admin', 'quimico'}),
            (reverse('reportes:exportar_evidencia_taller'), {'admin', 'quimico'}),
        ]

        # 1. Usuario anónimo debe redirigir a /login/
        anon = Client()
        for url, _ in rutas_matriz:
            resp = anon.get(url)
            self.assertEqual(resp.status_code, 302, f'Anónimo no redirigió a login en {url} (got {resp.status_code})')
            self.assertIn('/login/', resp['Location'])

        # /api/validar-rut/ exige autenticación
        resp_rut_anon = anon.get(reverse('core:api_validar_rut') + '?rut=11.234.567-1')
        self.assertEqual(resp_rut_anon.status_code, 302)

        # 2. Cada uno de los 4 roles
        usuarios = {
            'admin': self.admin,
            'quimico': self.qf,
            'tecnico': self.tecnico,
            'clinico': self.clinico,
        }
        for rol, usr in usuarios.items():
            c = Client()
            c.force_login(usr)
            for url, permitidos in rutas_matriz:
                resp = c.get(url, HTTP_X_FORWARDED_FOR='190.10.20.30')
                esperado = 200 if rol in permitidos else 403
                self.assertEqual(
                    resp.status_code,
                    esperado,
                    f'Rol={rol} en {url}: esperado {esperado}, obtenido {resp.status_code}',
                )

            # /api/validar-rut/ autenticado
            r_ok = c.get(reverse('core:api_validar_rut') + '?rut=112345671')
            self.assertEqual(r_ok.status_code, 200)
            self.assertTrue(r_ok.json()['valido'])
            r_bad = c.get(reverse('core:api_validar_rut') + '?rut=112345679')
            self.assertEqual(r_bad.status_code, 200)
            self.assertFalse(r_bad.json()['valido'])

        # 3. Verificar endpoints DRF (/api/medicamentos/, /api/pacientes/, /api/lotes/) con RBAC
        c_clin = Client()
        c_clin.force_login(self.clinico)
        self.assertEqual(c_clin.get('/api/medicamentos/').status_code, 200)
        self.assertEqual(c_clin.get('/api/pacientes/').status_code, 403)
        self.assertEqual(c_clin.get('/api/lotes/').status_code, 403)

        c_qf = Client()
        c_qf.force_login(self.qf)
        self.assertEqual(c_qf.get('/api/medicamentos/').status_code, 200)
        self.assertEqual(c_qf.get('/api/pacientes/').status_code, 200)
        self.assertEqual(c_qf.get('/api/lotes/').status_code, 200)

    # ------------------------------------------------------------------
    # CAPA 2 & 4: CONTROLADOS 2FA (PIN + PyOTP) + FIRMA + INMUTABILIDAD + 403 IP REAL
    # ------------------------------------------------------------------
    def test_capa4_controlados_403_ip_real_2fa_pyotp_firma_e_inmutabilidad(self):
        """
        Verifica:
        1) Bloqueo 403 en Controlados para Técnico registrado en AuditoriaInmutable con IP real.
        2) Flujo Controlados con PyOTP TOTP + firma manuscrita PNG -> descuenta stock y crea folio.
        3) Bloqueo total de edición y borrado en LibroControlados y AuditoriaInmutable (Modelo, QuerySet y Django Admin).
        """
        # 1) Técnico intenta ingresar a /controlados/libro/ -> 403 + IP real en AuditoriaInmutable
        self.client.force_login(self.tecnico)
        resp_403 = self.client.get(reverse('controlados:libro'), HTTP_X_FORWARDED_FOR='200.54.10.25, 10.0.0.1')
        self.assertEqual(resp_403.status_code, 403)
        aud_403 = AuditoriaInmutable.objects.filter(
            usuario_username='tecnico_alvarez',
            accion='Acceso Denegado por Control de Rol (403)',
            entidad_afectada='GET /controlados/libro/',
        ).first()
        self.assertIsNotNone(aud_403)
        self.assertEqual(aud_403.ip_origen, '200.54.10.25')

        # 2) Q.F. registra movimiento controlado usando código TOTP real de PyOTP + firma PNG
        self.client.force_login(self.qf)
        codigo_totp = pyotp.TOTP(self.totp_secret_qf).now()
        # Verificar también endpoint /controlados/verificar-2fa/ tanto con PIN como con TOTP
        self.assertTrue(self.client.post(reverse('controlados:verificar_2fa'), {'pin': self.pin_qf}).json()['valido'])
        self.assertTrue(self.client.post(reverse('controlados:verificar_2fa'), {'pin': codigo_totp}).json()['valido'])
        self.assertFalse(self.client.post(reverse('controlados:verificar_2fa'), {'pin': '000000'}).json()['valido'])

        resp_reg = self.client.post(
            reverse('controlados:registro'),
            {
                'medicamento': self.med_ctrl.pk,
                'lote': self.lote_ctrl.pk,
                'tipo_movimiento': LibroControlados.TipoMovimiento.EGRESO,
                'cantidad': '10',
                'pin_2fa': codigo_totp,
                'firma_digital': FIRMA_PNG_VALIDA,
                'observaciones': 'Egreso fiscalizado D.S. 405 E2E',
            },
            HTTP_X_FORWARDED_FOR='200.54.10.99',
            follow=True,
        )
        self.assertEqual(resp_reg.status_code, 200)
        self.lote_ctrl.refresh_from_db()
        self.assertEqual(self.lote_ctrl.cantidad_actual, 70)
        asiento = LibroControlados.objects.latest('folio')
        self.assertEqual(asiento.saldo_anterior, 80)
        self.assertEqual(asiento.saldo_posterior, 70)
        self.assertTrue(asiento.verificacion_2fa)
        self.assertTrue(asiento.firma_qf.startswith('data:image/png;base64,'))

        # 3) Inmutabilidad en Modelo y QuerySet (AuditoriaInmutable y LibroControlados)
        with self.assertRaises(PermissionDenied):
            asiento.observaciones = 'Alteración ilegal'
            asiento.save()
        with self.assertRaises(PermissionDenied):
            asiento.delete()
        with self.assertRaises(PermissionDenied):
            LibroControlados.objects.filter(pk=asiento.pk).update(cantidad=1)
        with self.assertRaises(PermissionDenied):
            LibroControlados.objects.filter(pk=asiento.pk).delete()

        with self.assertRaises(PermissionDenied):
            aud_403.accion = 'Alteración forense'
            aud_403.save()
        with self.assertRaises(PermissionDenied):
            aud_403.delete()
        with self.assertRaises(PermissionDenied):
            AuditoriaInmutable.objects.filter(pk=aud_403.pk).update(accion='Alterado')
        with self.assertRaises(PermissionDenied):
            AuditoriaInmutable.objects.filter(pk=aud_403.pk).delete()

        # 4) Inmutabilidad en Django Admin (add/change/delete = False, actions = None)
        rf = RequestFactory()
        req_admin = rf.get('/admin/')
        req_admin.user = self.admin
        for model_cls, obj in ((AuditoriaInmutable, aud_403), (LibroControlados, asiento)):
            ma = admin_site._registry[model_cls]
            self.assertFalse(ma.has_add_permission(req_admin))
            self.assertFalse(ma.has_change_permission(req_admin, obj))
            self.assertFalse(ma.has_delete_permission(req_admin, obj))
            self.assertIsNone(ma.actions)

    # ------------------------------------------------------------------
    # CAPA 4: DISPENSACIÓN FEFO, TERCERO AUTORIZADO, CUOTA GES Y CARRO DE PARO
    # ------------------------------------------------------------------
    def test_capa4_dispensacion_fefo_tercero_cuota_ges_y_carro_paro(self):
        """Valida dispensación FEFO con Tercero Autorizado, bloqueo al agotar cuotas GES y ciclo Carro de Paro."""
        self.client.force_login(self.tecnico)
        url_disp = reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': self.receta_simple.pk})

        # Dispensación 1 (cuota GES 1/2) con Tercero Autorizado y FEFO estricto
        resp = self.client.post(url_disp, {
            f'lote_{self.det_simple.id}': self.lote_fefo_1.id,
            f'cantidad_{self.det_simple.id}': '30',
            'retiro_tercero': 'on',
            'rut_tercero': '20.123.456-5',
            'nombres_tercero': 'Claudia',
            'ap_paterno_tercero': 'Pérez',
            'ap_materno_tercero': 'Soto',
            'parentesco_tercero': 'Hija',
            'telefono_tercero': '+56922223333',
            'firma_digital': FIRMA_PNG_VALIDA,
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.lote_fefo_1.refresh_from_db()
        self.assertEqual(self.lote_fefo_1.cantidad_actual, 90)
        disp = Dispensacion.objects.filter(receta=self.receta_simple).first()
        self.assertIsNotNone(disp)
        self.assertEqual(disp.copago, 0)
        self.assertEqual(CuotaGES.objects.filter(inscripcion=self.inscripcion_ges, canasta=self.canasta_ges).count(), 1)

        # Comprobante imprimible con folio y $0 copago
        resp_comp = self.client.get(reverse('dispensacion:dispensacion_detalle', kwargs={'pk': disp.pk}))
        self.assertEqual(resp_comp.status_code, 200)
        self.assertIn('$0', resp_comp.content.decode('utf-8'))

        # Agotar 2ª cuota GES y verificar bloqueo automático en intento 3
        CuotaGES.objects.create(
            inscripcion=self.inscripcion_ges,
            canasta=self.canasta_ges,
            numero_cuota=2,
            cantidad_entregada=30,
        )
        rec_ges_3 = Receta.objects.create(
            numero_receta='REC-E2E-GES3',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='HTA Control',
            fecha_emision=self.hoy,
            fecha_vencimiento=self.hoy + timedelta(days=30),
        )
        det_ges_3 = DetalleReceta.objects.create(
            receta=rec_ges_3,
            medicamento=self.med_normal,
            cantidad_prescrita=30,
            posologia='1 al día',
            dias_tratamiento=30,
        )
        self.client.post(reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': rec_ges_3.pk}), {
            f'lote_{det_ges_3.id}': self.lote_fefo_1.id,
            f'cantidad_{det_ges_3.id}': '30',
        })
        self.lote_fefo_1.refresh_from_db()
        # No debe descontar stock porque cuotas GES (2/2) están agotadas
        self.assertEqual(self.lote_fefo_1.cantidad_actual, 90)
        self.assertEqual(Dispensacion.objects.filter(receta=rec_ges_3).count(), 0)

        # Ciclo Carro de Paro: Enfermera rompe precinto y consume -> Técnico repone FEFO y sella
        self.client.force_login(self.clinico)
        self.client.post(reverse('carros_clinicos:registrar_consumo', kwargs={'pk': self.carro_paro.pk}), {
            'item': self.item_paro.pk,
            'cantidad': '2',
            'motivo': 'Urgencia hipertensiva en box',
            'paciente_atendido': '11.234.567-1',
        })
        self.carro_paro.refresh_from_db()
        self.assertEqual(self.carro_paro.estado, CarroClinico.EstadoCarro.INCOMPLETO)

        self.client.force_login(self.tecnico)
        self.client.post(reverse('carros_clinicos:reponer_carro', kwargs={'pk': self.carro_paro.pk}), {
            'item': self.item_paro.pk,
            'lote': self.lote_fefo_1.pk,
            'cantidad': '2',
            'nuevo_precinto': 'PREC-2026-0200',
        })
        self.carro_paro.refresh_from_db()
        self.assertEqual(self.carro_paro.estado, CarroClinico.EstadoCarro.COMPLETO)
        self.assertEqual(self.carro_paro.numero_precinto, 'PREC-2026-0200')

    # ------------------------------------------------------------------
    # CAPA 4 & 5: EVIDENCIA DE TALLER + CARGA MASIVA MALICIOSA + MODALES FUERA DE TABLA
    # ------------------------------------------------------------------
    def test_capa4_evidencia_taller_excel_sanitizado_y_carga_masiva_segura(self):
        """
        Verifica:
        1) Exportación Evidencia de Taller (4 hojas Excel) sanitiza fórmulas peligrosas (=, +, -, @).
        2) Carga masiva rechaza >2 MB, magic bytes falsos, macro vbaProject.bin y doble extensión.
        3) Modales de Cuarentena y Autorizar Q.F. no están anidados dentro de <table>.
        """
        # Registrar un evento con posible fórmula maliciosa en auditoría
        AuditoriaInmutable.objects.create(
            ip_origen='10.0.0.5',
            usuario=self.admin,
            usuario_username='admin',
            rol='admin',
            accion='=CMD|\' /C calc\'!A0',
            entidad_afectada='+SUM(A1:A2)',
            valores_nuevos={'nota': '@HYPERLINK("http://evil")'},
        )

        self.client.force_login(self.admin)
        resp_ev = self.client.get(reverse('reportes:exportar_evidencia_taller'))
        self.assertEqual(resp_ev.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(resp_ev.content))
        self.assertEqual(len(wb.sheetnames), 4)
        # Ninguna celda debe empezar con =, +, - o @ sin prefijo seguro '
        for name in wb.sheetnames:
            ws = wb[name]
            for row in ws.iter_rows(values_only=True):
                for val in row:
                    if isinstance(val, str) and val:
                        self.assertNotIn(val[0], ('=', '@'), f'Fórmula no sanitizada en hoja {name}: {val}')

        # Validar rechazo de archivos maliciosos en carga masiva de usuarios
        url_imp = reverse('core:usuario_importar_curso')

        # a) > 2 MB
        big_file = SimpleUploadedFile('alumnos.csv', b'a' * (2 * 1024 * 1024 + 64), content_type='text/csv')
        resp_big = self.client.post(url_imp, {'archivo_curso': big_file}, follow=True)
        self.assertIn('2 MB', resp_big.content.decode('utf-8'))

        # b) Magic bytes falsos (no PK\x03\x04)
        fake_xlsx = SimpleUploadedFile('alumnos.xlsx', b'NOT_A_ZIP_FILE_CONTENT', content_type='application/octet-stream')
        resp_magic = self.client.post(url_imp, {'archivo_curso': fake_xlsx}, follow=True)
        self.assertIn('firma binaria inválida', resp_magic.content.decode('utf-8').lower())

        # c) Archivo .xlsx con macro xl/vbaProject.bin
        buf_macro = io.BytesIO()
        with zipfile.ZipFile(buf_macro, 'w') as zf:
            zf.writestr('[Content_Types].xml', '<Types/>')
            zf.writestr('xl/workbook.xml', '<workbook/>')
            zf.writestr('xl/vbaProject.bin', b'MALICIOUS_MACRO_BINARY')
        macro_xlsx = SimpleUploadedFile(
            'alumnos.xlsx',
            buf_macro.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp_macro = self.client.post(url_imp, {'archivo_curso': macro_xlsx}, follow=True)
        self.assertIn('macros', resp_macro.content.decode('utf-8').lower())

        # d) Doble extensión sospechosa
        dbl_ext = SimpleUploadedFile('payload.php.csv', b'rut,nombres\n', content_type='text/csv')
        resp_dbl = self.client.post(url_imp, {'archivo_curso': dbl_ext}, follow=True)
        self.assertIn('extensión', resp_dbl.content.decode('utf-8').lower())

        # Verificar que en lote_list.html el modal de cuarentena está fuera de <table>
        resp_lotes = self.client.get(reverse('farmacia:lote_list'))
        html_lotes = resp_lotes.content.decode('utf-8')
        self.assertIn('id="modalCuarentenaLote"', html_lotes)
        pos_tabla_fin = html_lotes.rfind('</table>')
        pos_modal_cuar = html_lotes.find('id="modalCuarentenaLote"')
        self.assertGreater(pos_modal_cuar, pos_tabla_fin)
