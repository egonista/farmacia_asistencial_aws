"""
Comando de inicialización y población de datos para el Sistema CESFAM Farmacia.
Puebla PostgreSQL y MongoDB con datos clínicos chilenos realistas.
Autores: Egon Muñoz Muttel y Renato Suazo Burgos - INACAP 2026.
"""
import os
import secrets
from datetime import date, timedelta, datetime, timezone
import pyotp
from django.core.management.base import BaseCommand
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.db.models import Q

from core.models import (
    SeccionCurso, Usuario, Paciente, MedicoPrescriptor, AuditoriaInmutable, AlertaSistema, EscenarioSimulacion
)
from core.utils import formatear_rut, registrar_auditoria
from farmacia.models import (
    CategoriaMedicamento, Medicamento, Ubicacion, Lote, MovimientoStock, OrdenAbastecimiento
)
from dispensacion.models import (
    Receta, DetalleReceta, TerceroAutorizado, Dispensacion, DetalleDispensacion
)
from ges.models import PatologiaGES, CanastaGES, InscripcionGES, CuotaGES
from controlados.models import LibroControlados
from carros_clinicos.models import (
    CarroClinico, PlantillaItemCarro, ConsumoCarroClinico, ReposicionCarro
)
from core.mongo_client import get_mongo_db


class Command(BaseCommand):
    help = 'Puebla PostgreSQL y MongoDB con datos chilenos realistas para CESFAM Farmacia'

    def add_arguments(self, parser):
        parser.add_argument(
            '--preservar-usuarios',
            action='store_true',
            help='No sobrescribe contraseñas ni PINs de cuentas ya existentes en la base de datos.',
        )
        parser.add_argument(
            '--limpiar-defensa',
            action='store_true',
            help='Limpia borradores de prueba CENABAST, deja el Carro de Paro sellado y activa el escenario de Defensa 8 Minutos.',
        )

    @transaction.atomic
    def handle(self, *args, **options):
        preservar_usuarios = bool(options.get('preservar_usuarios'))
        limpiar_defensa = bool(options.get('limpiar_defensa'))
        self.stdout.write(self.style.NOTICE("=== Iniciando Seed CESFAM Farmacia ==="))

        hoy = date.today()

        # ----------------------------------------------------
        # 1. USUARIOS (RBAC - 4 Roles) Y SECCIONES / CURSOS
        # ----------------------------------------------------
        self.stdout.write("1. Creando secciones y usuarios con RBAC...")

        secciones_base = [
            ('Docencia', 'Equipo docente y coordinación del simulador CESFAM'),
            ('AP-N4-C1', 'Sección base de simulación clínica INACAP'),
        ]
        for nom_sec, desc_sec in secciones_base:
            if not SeccionCurso.objects.filter(nombre__iexact=nom_sec).exists():
                SeccionCurso.objects.create(nombre=nom_sec, descripcion=desc_sec, activa=True)

        # Credenciales parametrizadas por entorno (sin secretos quemados en código fuente)
        seed_password_env = os.environ.get('SEED_USER_PASSWORD', '').strip()
        seed_qf_pin_env = os.environ.get('SEED_QF_PIN', '').strip()
        seed_password = seed_password_env or secrets.token_urlsafe(12)
        seed_qf_pin = seed_qf_pin_env or f'{secrets.randbelow(900000) + 100000}'
        credenciales_autogeneradas = not seed_password_env or not seed_qf_pin_env
        if credenciales_autogeneradas:
            self.stdout.write(self.style.WARNING(
                "  [AVISO] SEED_USER_PASSWORD y/o SEED_QF_PIN no definidos en .env; "
                "se generaron credenciales efímeras aleatorias para cuentas nuevas."
            ))

        # PIN hasheado para 2FA de Químico Farmacéutico
        pin_hash = make_password(seed_qf_pin)

        usuarios_data = [
            {
                'username': 'admin',
                'rut': '14.821.934-6',
                'first_name': 'Egon',
                'last_name': 'Muñoz Muttel',
                'email': 'egon.munoz@cesfam.cl',
                'seccion': 'Docencia',
                'rol': Usuario.Rol.ADMINISTRADOR,
                'is_staff': True,
                'is_superuser': True,
                'pin_seguridad': pin_hash,
            },
            {
                'username': 'qf_suazo',
                'rut': '18.943.210-0',
                'first_name': 'Renato',
                'last_name': 'Suazo Burgos',
                'email': 'renato.suazo@cesfam.cl',
                'seccion': 'AP-N4-C1',
                'rol': Usuario.Rol.QUIMICO_FARMACEUTICO,
                'is_staff': True,
                'is_superuser': False,
                'pin_seguridad': pin_hash,
            },
            {
                'username': 'tecnico_alvarez',
                'rut': '19.876.543-0',
                'first_name': 'Rodrigo',
                'last_name': 'Álvarez Castro',
                'email': 'rodrigo.alvarez@cesfam.cl',
                'seccion': 'AP-N4-C1',
                'rol': Usuario.Rol.TECNICO_FARMACIA,
                'is_staff': False,
                'is_superuser': False,
            },
            {
                'username': 'enfermera_gonzalez',
                'rut': '16.543.210-K',
                'first_name': 'Camila',
                'last_name': 'González Soto',
                'email': 'camila.gonzalez@cesfam.cl',
                'seccion': 'AP-N4-C1',
                'rol': Usuario.Rol.PERSONAL_CLINICO,
                'is_staff': False,
                'is_superuser': False,
            },
        ]

        usuarios_creados = {}
        for u_data in usuarios_data:
            user = Usuario.objects.filter(
                Q(username=u_data['username']) | Q(rut=u_data['rut'])
            ).first()
            created = False
            if not user:
                user = Usuario.objects.create(
                    username=u_data['username'],
                    rut=u_data['rut'],
                    first_name=u_data['first_name'],
                    last_name=u_data['last_name'],
                    email=u_data['email'],
                    seccion=u_data.get('seccion', ''),
                    rol=u_data['rol'],
                    is_staff=u_data['is_staff'],
                    is_superuser=u_data['is_superuser'],
                    pin_seguridad=u_data.get('pin_seguridad', ''),
                )
                created = True
            elif not user.seccion and u_data.get('seccion'):
                user.seccion = u_data['seccion']
                user.save(update_fields=['seccion'])
            if created or not preservar_usuarios:
                user.set_password(seed_password)
                if u_data.get('pin_seguridad'):
                    user.pin_seguridad = u_data['pin_seguridad']
                user.save()
            elif not user.has_usable_password():
                user.set_password(seed_password)
                user.save()
            usuarios_creados[u_data['username']] = user
            self.stdout.write(f"  - Usuario {user.username} ({user.get_rol_display()}) OK")

        # ----------------------------------------------------
        # 2. MÉDICOS PRESCRIPTORES HABILITADOS
        # ----------------------------------------------------
        self.stdout.write("2. Creando médicos prescriptores habilitados...")
        medicos_data = [
            {
                'rut': '12.345.678-5',
                'nombres': 'Matías Ignacio',
                'apellido_paterno': 'Alarcón',
                'apellido_materno': 'Paredes',
                'especialidad': 'Medicina Familiar y Comunitaria',
                'registro_sis': 'MED-48291',
                'habilitado': True,
            },
            {
                'rut': '15.432.109-8',
                'nombres': 'Francisca Andrea',
                'apellido_paterno': 'Valenzuela',
                'apellido_materno': 'Tapia',
                'especialidad': 'Medicina General APS',
                'registro_sis': 'MED-61024',
                'habilitado': True,
            },
            {
                'rut': '10.876.543-7',
                'nombres': 'Jorge Hernán',
                'apellido_paterno': 'Silva',
                'apellido_materno': 'Morales',
                'especialidad': 'Medicina Interna',
                'registro_sis': 'MED-30588',
                'habilitado': True,
            },
        ]
        medicos_creados = []
        for m_data in medicos_data:
            med, _ = MedicoPrescriptor.objects.get_or_create(
                rut=m_data['rut'],
                defaults=m_data
            )
            medicos_creados.append(med)
            self.stdout.write(f"  - Dr(a). {med} OK")

        # ----------------------------------------------------
        # 3. PACIENTES FONASA CON RUT VÁLIDO (MÓDULO 11)
        # ----------------------------------------------------
        self.stdout.write("3. Creando pacientes beneficiarios FONASA/PRAIS...")
        pacientes_data = [
            {
                'rut': '11.234.567-1',
                'nombres': 'Juan Carlos',
                'apellido_paterno': 'Pérez',
                'apellido_materno': 'Soto',
                'fecha_nacimiento': date(1958, 4, 15),
                'sexo': 'M',
                'direccion': 'Av. Los Aromos 1240, La Florida',
                'telefono': '+56987654321',
                'email': 'juan.perez@correo.cl',
                'prevision': Paciente.Prevision.FONASA_A,
                'cronico': True,
            },
            {
                'rut': '8.765.432-K',
                'nombres': 'María Eugenia',
                'apellido_paterno': 'Morales',
                'apellido_materno': 'Castro',
                'fecha_nacimiento': date(1952, 9, 23),
                'sexo': 'F',
                'direccion': 'Pasaje Las Violetas 455, Puente Alto',
                'telefono': '+56976543210',
                'email': 'maria.morales@correo.cl',
                'prevision': Paciente.Prevision.FONASA_B,
                'cronico': True,
            },
            {
                'rut': '13.579.246-2',
                'nombres': 'Carlos Alberto',
                'apellido_paterno': 'Silva',
                'apellido_materno': 'Rojas',
                'fecha_nacimiento': date(1974, 2, 8),
                'sexo': 'M',
                'direccion': 'Calle San Martín 890, Santiago',
                'telefono': '+56965432109',
                'email': 'carlos.silva@correo.cl',
                'prevision': Paciente.Prevision.FONASA_C,
                'cronico': True,
            },
            {
                'rut': '9.876.543-3',
                'nombres': 'Ana Luisa',
                'apellido_paterno': 'Carrasco',
                'apellido_materno': 'Vera',
                'fecha_nacimiento': date(1963, 11, 30),
                'sexo': 'F',
                'direccion': 'Av. Central 312, Maipú',
                'telefono': '+56954321098',
                'email': 'ana.carrasco@correo.cl',
                'prevision': Paciente.Prevision.FONASA_D,
                'cronico': False,
            },
            {
                'rut': '7.654.321-6',
                'nombres': 'Pedro Alfonso',
                'apellido_paterno': 'Tapia',
                'apellido_materno': 'Vega',
                'fecha_nacimiento': date(1948, 6, 12),
                'sexo': 'M',
                'direccion': 'Calle Yungay 102, San Joaquín',
                'telefono': '+56943210987',
                'email': 'pedro.tapia@correo.cl',
                'prevision': Paciente.Prevision.PRAIS,
                'cronico': True,
            },
            # 6 Pacientes Crónicos GES adicionales (APS Temuco / La Araucanía)
            {
                'rut': '14.218.390-0',
                'nombres': 'Marcela Andrea',
                'apellido_paterno': 'Gutiérrez',
                'apellido_materno': 'Palma',
                'fecha_nacimiento': date(1981, 3, 19),
                'sexo': 'F',
                'direccion': 'Av. Alemania 1420, Temuco',
                'telefono': '+56982341101',
                'email': 'marcela.gutierrez@correo.cl',
                'prevision': Paciente.Prevision.FONASA_B,
                'cronico': True,
            },
            {
                'rut': '10.892.451-9',
                'nombres': 'Roberto Esteban',
                'apellido_paterno': 'Lagos',
                'apellido_materno': 'Venegas',
                'fecha_nacimiento': date(1967, 8, 5),
                'sexo': 'M',
                'direccion': 'Calle Manuel Montt 615, Temuco',
                'telefono': '+56982341102',
                'email': 'roberto.lagos@correo.cl',
                'prevision': Paciente.Prevision.FONASA_A,
                'cronico': True,
            },
            {
                'rut': '16.745.218-3',
                'nombres': 'Camila Fernanda',
                'apellido_paterno': 'Rojas',
                'apellido_materno': 'Sandoval',
                'fecha_nacimiento': date(1988, 10, 27),
                'sexo': 'F',
                'direccion': 'Av. Pablo Neruda 2180, Temuco',
                'telefono': '+56982341103',
                'email': 'camila.rojas@correo.cl',
                'prevision': Paciente.Prevision.FONASA_C,
                'cronico': True,
            },
            {
                'rut': '11.938.472-9',
                'nombres': 'Jorge Hernán',
                'apellido_paterno': 'Alarcón',
                'apellido_materno': 'Muñoz',
                'fecha_nacimiento': date(1961, 1, 14),
                'sexo': 'M',
                'direccion': 'Calle Claro Solar 940, Temuco',
                'telefono': '+56982341104',
                'email': 'jorge.alarcon@correo.cl',
                'prevision': Paciente.Prevision.FONASA_A,
                'cronico': True,
            },
            {
                'rut': '8.432.195-8',
                'nombres': 'Elena del Carmen',
                'apellido_paterno': 'Paredes',
                'apellido_materno': 'Soto',
                'fecha_nacimiento': date(1950, 7, 3),
                'sexo': 'F',
                'direccion': 'Pasaje Los Copihues 318, Padre Las Casas',
                'telefono': '+56982341105',
                'email': 'elena.paredes@correo.cl',
                'prevision': Paciente.Prevision.PRAIS,
                'cronico': True,
            },
            {
                'rut': '13.209.874-3',
                'nombres': 'Claudio Alejandro',
                'apellido_paterno': 'Vergara',
                'apellido_materno': 'Díaz',
                'fecha_nacimiento': date(1976, 12, 9),
                'sexo': 'M',
                'direccion': 'Av. Pedro de Valdivia 1750, Temuco',
                'telefono': '+56982341106',
                'email': 'claudio.vergara@correo.cl',
                'prevision': Paciente.Prevision.FONASA_B,
                'cronico': True,
            },
            # 4 Pacientes Crónicos GES adicionales (-> 24 pacientes totales en Banco de Pacientes)
            {
                'rut': '9.145.283-9',
                'nombres': 'Manuel Antonio',
                'apellido_paterno': 'Riquelme',
                'apellido_materno': 'Figueroa',
                'fecha_nacimiento': date(1953, 5, 22),
                'sexo': 'M',
                'direccion': 'Calle Bernardo O\'Higgins 1180, Temuco',
                'telefono': '+56982341107',
                'email': 'manuel.riquelme@correo.cl',
                'prevision': Paciente.Prevision.FONASA_A,
                'cronico': True,
            },
            {
                'rut': '15.632.841-3',
                'nombres': 'Francisca Javiera',
                'apellido_paterno': 'Morales',
                'apellido_materno': 'Escobar',
                'fecha_nacimiento': date(1984, 11, 8),
                'sexo': 'F',
                'direccion': 'Av. Recabarren 2950, Temuco',
                'telefono': '+56982341108',
                'email': 'francisca.morales@correo.cl',
                'prevision': Paciente.Prevision.FONASA_B,
                'cronico': True,
            },
            {
                'rut': '7.984.312-1',
                'nombres': 'Teresa del Pilar',
                'apellido_paterno': 'Fuentealba',
                'apellido_materno': 'Navarrete',
                'fecha_nacimiento': date(1949, 2, 17),
                'sexo': 'F',
                'direccion': 'Calle Las Encinas 430, Temuco',
                'telefono': '+56982341109',
                'email': 'teresa.fuentealba@correo.cl',
                'prevision': Paciente.Prevision.FONASA_A,
                'cronico': True,
            },
            {
                'rut': '12.487.935-3',
                'nombres': 'Andrés Felipe',
                'apellido_paterno': 'Carrasco',
                'apellido_materno': 'Medina',
                'fecha_nacimiento': date(1973, 9, 14),
                'sexo': 'M',
                'direccion': 'Av. Caupolicán 1890, Temuco',
                'telefono': '+56982341110',
                'email': 'andres.carrasco@correo.cl',
                'prevision': Paciente.Prevision.FONASA_C,
                'cronico': True,
            },
        ]
        pacientes_creados = []
        for p_data in pacientes_data:
            pac, _ = Paciente.objects.get_or_create(
                rut=p_data['rut'],
                defaults=p_data
            )
            pacientes_creados.append(pac)
            self.stdout.write(f"  - Paciente {pac.nombre_completo} ({pac.rut}) OK")

        # ----------------------------------------------------
        # 4. UBICACIONES FÍSICAS DE STOCK
        # ----------------------------------------------------
        self.stdout.write("4. Creando ubicaciones físicas...")
        bodega, _ = Ubicacion.objects.get_or_create(
            nombre='Bodega Central de Farmacia',
            defaults={
                'tipo': Ubicacion.TipoUbicacion.BODEGA,
                'descripcion': 'Almacén general y recepción de remesas CENABAST',
            }
        )
        vitrina, _ = Ubicacion.objects.get_or_create(
            nombre='Vitrina de Dispensación Mostrador',
            defaults={
                'tipo': Ubicacion.TipoUbicacion.VITRINA,
                'descripcion': 'Stock circulante para atención ambulatoria directa',
            }
        )

        # ----------------------------------------------------
        # 5. CATEGORÍAS Y MEDICAMENTOS DEL ARSENAL
        # ----------------------------------------------------
        self.stdout.write("5. Creando categorías y medicamentos del arsenal APS...")
        cat_cardio, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Cardiovascular / Antihipertensivos',
            defaults={'descripcion': 'Manejo de HTA en APS', 'es_controlado': False}
        )
        cat_metab, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Metabolismo / Antidiabéticos',
            defaults={'descripcion': 'Manejo de Diabetes Mellitus', 'es_controlado': False}
        )
        cat_analg, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Analgésicos y Antipiréticos',
            defaults={'descripcion': 'Alivio del dolor e inflamación', 'es_controlado': False}
        )
        cat_ctrl, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Psicotrópicos y Estupefacientes (D.S. 404/405)',
            defaults={'descripcion': 'Sujetos a control y libro foliado', 'es_controlado': True}
        )
        cat_urg, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Fármacos de Emergencia y Carro de Paro',
            defaults={'descripcion': 'Reanimación cardiopulmonar en box', 'es_controlado': False}
        )
        cat_resp, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Respiratorio / Broncodilatadores (GES Asma/EPOC)',
            defaults={'descripcion': 'Tratamiento de crisis bronquiales y asma/EPOC', 'es_controlado': False}
        )
        cat_resp_dup = CategoriaMedicamento.objects.filter(nombre='Respiratorio / Broncodilatadores').first()
        if cat_resp_dup:
            Medicamento.objects.filter(categoria=cat_resp_dup).update(categoria=cat_resp)
            cat_resp_dup.delete()
        cat_insumos, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Insumos Clínicos',
            defaults={'descripcion': 'Soluciones parenterales estériles y material clínico descartable APS', 'es_controlado': False}
        )
        cat_atb, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Antibióticos y Antimicrobianos',
            defaults={'descripcion': 'Tratamiento de infecciones bacterianas ambulatorias en APS', 'es_controlado': False}
        )
        cat_gast, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Gastrointestinal',
            defaults={'descripcion': 'Inhibidores de bomba de protones y protección gástrica APS', 'es_controlado': False}
        )
        cat_smental, _ = CategoriaMedicamento.objects.get_or_create(
            nombre='Salud Mental (GES Depresión)',
            defaults={'descripcion': 'Antidepresivos y tratamientos GES de salud mental ambulatoria', 'es_controlado': False}
        )

        # Medicamento 1: Losartán (Demostración FEFO con 4 lotes)
        med_losartan, _ = Medicamento.objects.get_or_create(
            codigo='MED-CARD-001',
            defaults={
                'nombre_generico': 'Losartán Potásico',
                'nombre_comercial': 'Cozaar / Genérico CENABAST',
                'concentracion': '50 mg',
                'forma_farmaceutica': 'Comprimido recubierto',
                'unidad_medida': Medicamento.UnidadMedida.COMPRIMIDO,
                'categoria': cat_cardio,
                'stock_minimo': 100,
                'stock_maximo': 2000,
                'es_controlado': False,
            }
        )

        # Medicamento 2: Metformina (GES Diabetes)
        med_metformina, _ = Medicamento.objects.get_or_create(
            codigo='MED-MET-001',
            defaults={
                'nombre_generico': 'Metformina Clorhidrato',
                'nombre_comercial': 'Glucophage / Genérico CENABAST',
                'concentracion': '850 mg',
                'forma_farmaceutica': 'Comprimido',
                'unidad_medida': Medicamento.UnidadMedida.COMPRIMIDO,
                'categoria': cat_metab,
                'stock_minimo': 100,
                'stock_maximo': 2500,
                'es_controlado': False,
            }
        )

        # Medicamento 3: Paracetamol
        med_paracetamol, _ = Medicamento.objects.get_or_create(
            codigo='MED-ANAL-001',
            defaults={
                'nombre_generico': 'Paracetamol',
                'nombre_comercial': 'Tylenol / Kitadol',
                'concentracion': '500 mg',
                'forma_farmaceutica': 'Comprimido',
                'unidad_medida': Medicamento.UnidadMedida.COMPRIMIDO,
                'categoria': cat_analg,
                'stock_minimo': 50,
                'stock_maximo': 1500,
                'es_controlado': False,
            }
        )

        # Medicamento 4: Clonazepam (Psicotrópico D.S. 405)
        med_clonazepam, _ = Medicamento.objects.get_or_create(
            codigo='MED-CTRL-001',
            defaults={
                'nombre_generico': 'Clonazepam',
                'nombre_comercial': 'Rivotril / Ravotril',
                'concentracion': '2 mg',
                'forma_farmaceutica': 'Comprimido ranurado',
                'unidad_medida': Medicamento.UnidadMedida.COMPRIMIDO,
                'categoria': cat_ctrl,
                'stock_minimo': 30,
                'stock_maximo': 500,
                'es_controlado': True,
            }
        )

        # Medicamento 5: Morfina (Estupefaciente D.S. 404)
        med_morfina, _ = Medicamento.objects.get_or_create(
            codigo='MED-CTRL-002',
            defaults={
                'nombre_generico': 'Morfina Clorhidrato',
                'nombre_comercial': 'Morfina ISP',
                'concentracion': '10 mg/ml',
                'forma_farmaceutica': 'Ampolla inyectable 1 ml',
                'unidad_medida': Medicamento.UnidadMedida.AMPOLLA,
                'categoria': cat_ctrl,
                'stock_minimo': 20,
                'stock_maximo': 300,
                'es_controlado': True,
            }
        )

        # Medicamentos Carro de Paro: Adrenalina, Amiodarona, Atropina
        med_adrenalina, _ = Medicamento.objects.get_or_create(
            codigo='MED-URG-001',
            defaults={
                'nombre_generico': 'Adrenalina (Epinefrina)',
                'nombre_comercial': 'Adrenalina Biol',
                'concentracion': '1 mg/ml (1:1000)',
                'forma_farmaceutica': 'Ampolla 1 ml',
                'unidad_medida': Medicamento.UnidadMedida.AMPOLLA,
                'categoria': cat_urg,
                'stock_minimo': 20,
                'stock_maximo': 200,
                'es_controlado': False,
            }
        )
        med_amiodarona, _ = Medicamento.objects.get_or_create(
            codigo='MED-URG-002',
            defaults={
                'nombre_generico': 'Amiodarona Clorhidrato',
                'nombre_comercial': 'Atlansil',
                'concentracion': '150 mg/3ml',
                'forma_farmaceutica': 'Ampolla inyectable',
                'unidad_medida': Medicamento.UnidadMedida.AMPOLLA,
                'categoria': cat_urg,
                'stock_minimo': 15,
                'stock_maximo': 150,
                'es_controlado': False,
            }
        )
        med_atropina, _ = Medicamento.objects.get_or_create(
            codigo='MED-URG-003',
            defaults={
                'nombre_generico': 'Atropina Sulfato',
                'nombre_comercial': 'Atropina Sanderson',
                'concentracion': '1 mg/ml',
                'forma_farmaceutica': 'Ampolla 1 ml',
                'unidad_medida': Medicamento.UnidadMedida.AMPOLLA,
                'categoria': cat_urg,
                'stock_minimo': 20,
                'stock_maximo': 200,
                'es_controlado': False,
            }
        )
        med_salbutamol, _ = Medicamento.objects.get_or_create(
            codigo='MED-RESP-001',
            defaults={
                'nombre_generico': 'Salbutamol Sulfato',
                'nombre_comercial': 'Aerolin / Genérico CENABAST',
                'concentracion': '100 mcg/dosis',
                'forma_farmaceutica': 'Inhalador presurizado (200 dosis)',
                'unidad_medida': Medicamento.UnidadMedida.INHALADOR,
                'categoria': cat_resp,
                'stock_minimo': 25,
                'stock_maximo': 300,
                'es_controlado': False,
            }
        )

        # Insumos Clínicos (RF-03)
        ins_suero, _ = Medicamento.objects.get_or_create(
            codigo='INS-CLI-001',
            defaults={
                'nombre_generico': 'Suero Fisiológico NaCl',
                'nombre_comercial': 'Cloruro de Sodio 0,9% Matraz / CENABAST',
                'concentracion': '0,9% (500 ml)',
                'forma_farmaceutica': 'Matraz solución estéril',
                'unidad_medida': Medicamento.UnidadMedida.FRASCO,
                'categoria': cat_insumos,
                'stock_minimo': 40,
                'stock_maximo': 600,
                'requiere_receta': False,
                'es_controlado': False,
            }
        )
        if ins_suero.nombre_generico != 'Suero Fisiológico NaCl' or ins_suero.concentracion != '0,9% (500 ml)':
            ins_suero.nombre_generico = 'Suero Fisiológico NaCl'
            ins_suero.concentracion = '0,9% (500 ml)'
            ins_suero.save(update_fields=['nombre_generico', 'concentracion'])
        ins_jeringa, _ = Medicamento.objects.get_or_create(
            codigo='INS-CLI-002',
            defaults={
                'nombre_generico': 'Jeringa Desechable 5 ml con aguja',
                'nombre_comercial': 'Jeringa Estéril 21G x 1½"',
                'concentracion': '5 ml (21G)',
                'forma_farmaceutica': 'Insumo estéril desechable',
                'unidad_medida': Medicamento.UnidadMedida.UNIDAD,
                'categoria': cat_insumos,
                'stock_minimo': 100,
                'stock_maximo': 2000,
                'requiere_receta': False,
                'es_controlado': False,
            }
        )

        # Ampliación realista del Arsenal Farmacológico APS/CESFAM Chile (+20 fármacos -> 31 totales)
        arsenal_ampliado_spec = [
            # Cardiovascular (GES-01 / Prevención CV / Urgencia)
            ('MED-CARD-002', 'Enalapril Maleato', 'Enalapril Genérico CENABAST', '10 mg', 'Comprimido', Medicamento.UnidadMedida.COMPRIMIDO, cat_cardio, 120, 1800, False, Medicamento.TipoControl.NINGUNO, 360, 150, 290, 95),
            ('MED-CARD-003', 'Amlodipino Besilato', 'Norvasc / Genérico CENABAST', '5 mg', 'Comprimido', Medicamento.UnidadMedida.COMPRIMIDO, cat_cardio, 100, 1500, False, Medicamento.TipoControl.NINGUNO, 300, 120, 320, 110),
            ('MED-CARD-004', 'Atorvastatina Cálcica', 'Lipitor / Genérico CENABAST', '20 mg', 'Comprimido recubierto', Medicamento.UnidadMedida.COMPRIMIDO, cat_cardio, 120, 1800, False, Medicamento.TipoControl.NINGUNO, 360, 150, 340, 120),
            ('MED-CARD-005', 'Ácido Acetilsalicílico (AAS)', 'Cardioaspirina / CENABAST', '100 mg', 'Comprimido', Medicamento.UnidadMedida.COMPRIMIDO, cat_cardio, 120, 1800, False, Medicamento.TipoControl.NINGUNO, 400, 180, 365, 135),
            ('MED-CARD-006', 'Furosemida', 'Lasix / Ampolla CENABAST', '20 mg/2ml', 'Ampolla inyectable', Medicamento.UnidadMedida.AMPOLLA, cat_urg, 20, 250, False, Medicamento.TipoControl.NINGUNO, 60, 25, 310, 105),
            # Metabolismo y Endocrinología (GES-02 / GES-76 / Carro de Paro)
            ('MED-MET-002', 'Glibenclamida', 'Euglucon / Genérico CENABAST', '5 mg', 'Comprimido', Medicamento.UnidadMedida.COMPRIMIDO, cat_metab, 100, 1500, False, Medicamento.TipoControl.NINGUNO, 300, 120, 300, 90),
            ('MED-MET-003', 'Levotiroxina Sódica', 'Eutirox / Genérico CENABAST', '50 mcg', 'Comprimido', Medicamento.UnidadMedida.COMPRIMIDO, cat_metab, 120, 1600, False, Medicamento.TipoControl.NINGUNO, 360, 150, 330, 115),
            ('MED-MET-004', 'Glucosa Hipertónica 30%', 'Glucosa 30% Ampolla 20 ml / CENABAST', '30% (20 ml)', 'Ampolla inyectable', Medicamento.UnidadMedida.AMPOLLA, cat_urg, 15, 200, False, Medicamento.TipoControl.NINGUNO, 50, 20, 350, 125),
            # Respiratorio (GES-61 Asma / GES-38 EPOC)
            ('MED-RESP-002', 'Budesonida', 'Budesonida Inhalador CENABAST', '200 mcg/dosis', 'Inhalador presurizado (200 dosis)', Medicamento.UnidadMedida.INHALADOR, cat_resp, 20, 250, False, Medicamento.TipoControl.NINGUNO, 60, 25, 280, 88),
            ('MED-RESP-003', 'Bromuro de Ipratropio', 'Atrovent / Inhalador CENABAST', '20 mcg/dosis', 'Inhalador presurizado (200 dosis)', Medicamento.UnidadMedida.INHALADOR, cat_resp, 20, 250, False, Medicamento.TipoControl.NINGUNO, 55, 20, 295, 100),
            # Analgésicos, Antiinflamatorios y Gastrointestinal (GES-41 / GES-08)
            ('MED-ANAL-002', 'Ibuprofeno', 'Ibuprofeno Genérico CENABAST', '400 mg', 'Comprimido recubierto', Medicamento.UnidadMedida.COMPRIMIDO, cat_analg, 150, 2200, False, Medicamento.TipoControl.NINGUNO, 450, 180, 315, 105),
            ('MED-ANAL-003', 'Tramadol Clorhidrato', 'Tramal / Genérico CENABAST', '50 mg', 'Cápsula', Medicamento.UnidadMedida.CAPSULA, cat_analg, 60, 900, False, Medicamento.TipoControl.NINGUNO, 200, 90, 275, 95),
            ('MED-GAST-001', 'Omeprazol', 'Omeprazol Genérico CENABAST', '20 mg', 'Cápsula gastrorresistente', Medicamento.UnidadMedida.CAPSULA, cat_gast, 150, 2200, False, Medicamento.TipoControl.NINGUNO, 420, 180, 345, 130),
            # Antibióticos / Antimicrobianos APS
            ('MED-ATB-001', 'Amoxicilina Trihidrato', 'Amoval / Genérico CENABAST', '500 mg', 'Cápsula', Medicamento.UnidadMedida.CAPSULA, cat_atb, 120, 1800, False, Medicamento.TipoControl.NINGUNO, 360, 150, 260, 75),
            ('MED-ATB-002', 'Azitromicina Dihidrato', 'Zithromax / Genérico CENABAST', '500 mg', 'Comprimido recubierto', Medicamento.UnidadMedida.COMPRIMIDO, cat_atb, 60, 900, False, Medicamento.TipoControl.NINGUNO, 180, 72, 290, 100),
            # Salud Mental (GES-34) y Psicotrópico Urgencia (D.S. 405)
            ('MED-SM-001', 'Sertralina Clorhidrato', 'Altruline / Genérico CENABAST', '50 mg', 'Comprimido recubierto', Medicamento.UnidadMedida.COMPRIMIDO, cat_smental, 100, 1400, False, Medicamento.TipoControl.NINGUNO, 300, 120, 325, 110),
            ('MED-CTRL-003', 'Diazepam', 'Valium / Ampolla ISP CENABAST', '10 mg/2ml', 'Ampolla inyectable', Medicamento.UnidadMedida.AMPOLLA, cat_ctrl, 15, 180, True, Medicamento.TipoControl.PSICOTROPICO, 40, 20, 310, 105),
            # Emergencia y Carro de Paro (Protocolo Reanimación Adulto MINSAL)
            ('MED-URG-004', 'Lidocaína Clorhidrato 2%', 'Lidocaína 2% Sin Epinefrina / CENABAST', '100 mg/5ml', 'Ampolla inyectable', Medicamento.UnidadMedida.AMPOLLA, cat_urg, 15, 200, False, Medicamento.TipoControl.NINGUNO, 50, 20, 335, 120),
            ('MED-URG-005', 'Hidrocortisona Succinato Sódico', 'Solu-Cortef / CENABAST', '100 mg', 'Frasco ampolla liofilizado', Medicamento.UnidadMedida.FRASCO, cat_urg, 15, 200, False, Medicamento.TipoControl.NINGUNO, 50, 20, 320, 110),
            ('MED-URG-006', 'Clorfenamina Maleato', 'Clorfenamina Ampolla / CENABAST', '10 mg/ml', 'Ampolla inyectable', Medicamento.UnidadMedida.AMPOLLA, cat_urg, 15, 200, False, Medicamento.TipoControl.NINGUNO, 50, 20, 305, 95),
        ]
        meds_ampliados = {}
        for (cod, nom, com, conc, forma, unid, cat_obj, smin, smax, es_ctrl, tctrl, _, _, _, _) in arsenal_ampliado_spec:
            m_obj, _ = Medicamento.objects.get_or_create(
                codigo=cod,
                defaults={
                    'nombre_generico': nom,
                    'nombre_comercial': com,
                    'concentracion': conc,
                    'forma_farmaceutica': forma,
                    'unidad_medida': unid,
                    'categoria': cat_obj,
                    'stock_minimo': smin,
                    'stock_maximo': smax,
                    'es_controlado': es_ctrl,
                    'tipo_control': tctrl,
                },
            )
            meds_ampliados[cod] = m_obj

        # ----------------------------------------------------
        # 6. LOTES Y ALGORITMO FEFO (Multi-Lote)
        # ----------------------------------------------------
        self.stdout.write("6. Creando lotes para demostración del algoritmo FEFO...")

        # Losartán: 4 lotes diseñados para demostrar FEFO y bloqueo de vencido
        def registrar_kardex_inicial(lote):
            if not MovimientoStock.objects.filter(lote=lote).exists():
                MovimientoStock.objects.create(
                    lote=lote,
                    tipo=MovimientoStock.TipoMovimiento.INGRESO,
                    cantidad=lote.cantidad_inicial,
                    cantidad_anterior=0,
                    cantidad_posterior=lote.cantidad_inicial,
                    motivo=f'Ingreso inicial / Remesa CENABAST — Lote {lote.numero_lote}',
                    usuario=usuarios_creados['qf_suazo'],
                    ubicacion_destino=lote.ubicacion,
                )

        lotes_losartan = [
            {
                'numero_lote': 'LOS-2026-A1',
                'fecha_fabricacion': hoy - timedelta(days=340),
                'fecha_vencimiento': hoy + timedelta(days=20),  # Vence en 20 días (Próximo a vencer - FEFO First)
                'cantidad_inicial': 300,
                'cantidad_actual': 120,
                'ubicacion': vitrina,
                'proveedor': 'Laboratorio Chile / CENABAST',
            },
            {
                'numero_lote': 'LOS-2026-B2',
                'fecha_fabricacion': hoy - timedelta(days=200),
                'fecha_vencimiento': hoy + timedelta(days=75),  # Vence en 75 días
                'cantidad_inicial': 500,
                'cantidad_actual': 400,
                'ubicacion': vitrina,
                'proveedor': 'Laboratorio Chile / CENABAST',
            },
            {
                'numero_lote': 'LOS-2026-C3',
                'fecha_fabricacion': hoy - timedelta(days=50),
                'fecha_vencimiento': hoy + timedelta(days=360), # Vence en 360 días
                'cantidad_inicial': 800,
                'cantidad_actual': 800,
                'ubicacion': bodega,
                'proveedor': 'Laboratorio Chile / CENABAST',
            },
            {
                'numero_lote': 'LOS-2025-VENC',
                'fecha_fabricacion': hoy - timedelta(days=700),
                'fecha_vencimiento': hoy - timedelta(days=15),  # VENCIDO hace 15 días (Bloqueo)
                'cantidad_inicial': 100,
                'cantidad_actual': 30,
                'ubicacion': bodega,
                'proveedor': 'Laboratorio Saval',
            },
        ]
        for l_data in lotes_losartan:
            lote_obj, _ = Lote.objects.get_or_create(
                medicamento=med_losartan,
                numero_lote=l_data['numero_lote'],
                ubicacion=l_data['ubicacion'],
                defaults=l_data
            )
            registrar_kardex_inicial(lote_obj)

        # Metformina: 2 lotes
        lote_met_1, _ = Lote.objects.get_or_create(
            medicamento=med_metformina,
            numero_lote='MET-2026-01',
            ubicacion=vitrina,
            defaults={
                'numero_lote': 'MET-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=180),
                'fecha_vencimiento': hoy + timedelta(days=45),  # Vence en 45 días
                'cantidad_inicial': 600,
                'cantidad_actual': 250,
                'ubicacion': vitrina,
                'proveedor': 'CENABAST / Mintlab',
            }
        )
        registrar_kardex_inicial(lote_met_1)
        lote_met_2, _ = Lote.objects.get_or_create(
            medicamento=med_metformina,
            numero_lote='MET-2026-02',
            ubicacion=bodega,
            defaults={
                'numero_lote': 'MET-2026-02',
                'fecha_fabricacion': hoy - timedelta(days=60),
                'fecha_vencimiento': hoy + timedelta(days=400),
                'cantidad_inicial': 1200,
                'cantidad_actual': 1200,
                'ubicacion': bodega,
                'proveedor': 'CENABAST / Mintlab',
            }
        )
        registrar_kardex_inicial(lote_met_2)

        # Paracetamol: 2 lotes
        lote_para_1, _ = Lote.objects.get_or_create(
            medicamento=med_paracetamol,
            numero_lote='PAR-2026-01',
            ubicacion=vitrina,
            defaults={
                'numero_lote': 'PAR-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=90),
                'fecha_vencimiento': hoy + timedelta(days=85),
                'cantidad_inicial': 800,
                'cantidad_actual': 350,
                'ubicacion': vitrina,
                'proveedor': 'Laboratorio Mintlab',
            }
        )
        registrar_kardex_inicial(lote_para_1)

        # Clonazepam (Controlado): 1 lote
        lote_clona, _ = Lote.objects.get_or_create(
            medicamento=med_clonazepam,
            numero_lote='CLO-2026-01',
            ubicacion=vitrina,
            defaults={
                'numero_lote': 'CLO-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=100),
                'fecha_vencimiento': hoy + timedelta(days=180),
                'cantidad_inicial': 200,
                'cantidad_actual': 80,
                'ubicacion': vitrina,
                'proveedor': 'Laboratorio Roche / CENABAST',
            }
        )
        registrar_kardex_inicial(lote_clona)

        # Morfina (Controlado): lote en Bodega + dotación controlada en Vitrina para Receta Cheque
        lote_morfina, _ = Lote.objects.get_or_create(
            medicamento=med_morfina,
            numero_lote='MOR-2026-01',
            ubicacion=bodega,
            defaults={
                'numero_lote': 'MOR-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=120),
                'fecha_vencimiento': hoy + timedelta(days=240),
                'cantidad_inicial': 100,
                'cantidad_actual': 45,
                'ubicacion': bodega,
                'proveedor': 'Laboratorio Sanderson ISP',
            }
        )
        registrar_kardex_inicial(lote_morfina)
        lote_morfina_vit, _ = Lote.objects.get_or_create(
            medicamento=med_morfina,
            numero_lote='MOR-2026-V1',
            ubicacion=vitrina,
            defaults={
                'numero_lote': 'MOR-2026-V1',
                'fecha_fabricacion': hoy - timedelta(days=90),
                'fecha_vencimiento': hoy + timedelta(days=210),
                'cantidad_inicial': 20,
                'cantidad_actual': 15,
                'ubicacion': vitrina,
                'proveedor': 'Laboratorio Sanderson ISP',
            }
        )
        registrar_kardex_inicial(lote_morfina_vit)

        # Urgencias: Adrenalina, Amiodarona, Atropina
        lote_adrena, _ = Lote.objects.get_or_create(
            medicamento=med_adrenalina,
            numero_lote='ADR-2026-01',
            ubicacion=bodega,
            defaults={
                'numero_lote': 'ADR-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=60),
                'fecha_vencimiento': hoy + timedelta(days=280),
                'cantidad_inicial': 150,
                'cantidad_actual': 80,
                'ubicacion': bodega,
                'proveedor': 'Laboratorio Sanderson',
            }
        )
        registrar_kardex_inicial(lote_adrena)
        lote_amioda, _ = Lote.objects.get_or_create(
            medicamento=med_amiodarona,
            numero_lote='AMI-2026-01',
            ubicacion=bodega,
            defaults={
                'numero_lote': 'AMI-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=80),
                'fecha_vencimiento': hoy + timedelta(days=290),
                'cantidad_inicial': 100,
                'cantidad_actual': 60,
                'ubicacion': bodega,
                'proveedor': 'Laboratorio Sanderson',
            }
        )
        registrar_kardex_inicial(lote_amioda)
        lote_atrop, _ = Lote.objects.get_or_create(
            medicamento=med_atropina,
            numero_lote='ATR-2026-01',
            ubicacion=bodega,
            defaults={
                'numero_lote': 'ATR-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=90),
                'fecha_vencimiento': hoy + timedelta(days=310),
                'cantidad_inicial': 120,
                'cantidad_actual': 75,
                'ubicacion': bodega,
                'proveedor': 'Laboratorio Sanderson',
            }
        )
        registrar_kardex_inicial(lote_atrop)
        lote_salbu, _ = Lote.objects.get_or_create(
            medicamento=med_salbutamol,
            numero_lote='SAL-2026-01',
            ubicacion=vitrina,
            defaults={
                'numero_lote': 'SAL-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=45),
                'fecha_vencimiento': hoy + timedelta(days=360),
                'cantidad_inicial': 80,
                'cantidad_actual': 60,
                'ubicacion': vitrina,
                'proveedor': 'Laboratorio GSK / CENABAST',
            }
        )
        registrar_kardex_inicial(lote_salbu)

        # Lotes vigentes de Insumos Clínicos
        lote_suero_bod, _ = Lote.objects.get_or_create(
            medicamento=ins_suero,
            numero_lote='SUE-2026-01',
            ubicacion=bodega,
            defaults={
                'numero_lote': 'SUE-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=40),
                'fecha_vencimiento': hoy + timedelta(days=540),
                'cantidad_inicial': 160,
                'cantidad_actual': 160,
                'ubicacion': bodega,
                'proveedor': 'CENABAST / B. Braun',
            }
        )
        registrar_kardex_inicial(lote_suero_bod)
        lote_suero_vit, _ = Lote.objects.get_or_create(
            medicamento=ins_suero,
            numero_lote='SUE-2026-01',
            ubicacion=vitrina,
            defaults={
                'numero_lote': 'SUE-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=40),
                'fecha_vencimiento': hoy + timedelta(days=540),
                'cantidad_inicial': 40,
                'cantidad_actual': 40,
                'ubicacion': vitrina,
                'proveedor': 'CENABAST / B. Braun',
            }
        )
        registrar_kardex_inicial(lote_suero_vit)
        lote_jeringa_bod, _ = Lote.objects.get_or_create(
            medicamento=ins_jeringa,
            numero_lote='JER-2026-01',
            ubicacion=bodega,
            defaults={
                'numero_lote': 'JER-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=30),
                'fecha_vencimiento': hoy + timedelta(days=720),
                'cantidad_inicial': 300,
                'cantidad_actual': 300,
                'ubicacion': bodega,
                'proveedor': 'CENABAST / Terumo',
            }
        )
        registrar_kardex_inicial(lote_jeringa_bod)
        lote_jeringa_vit, _ = Lote.objects.get_or_create(
            medicamento=ins_jeringa,
            numero_lote='JER-2026-01',
            ubicacion=vitrina,
            defaults={
                'numero_lote': 'JER-2026-01',
                'fecha_fabricacion': hoy - timedelta(days=30),
                'fecha_vencimiento': hoy + timedelta(days=720),
                'cantidad_inicial': 100,
                'cantidad_actual': 100,
                'ubicacion': vitrina,
                'proveedor': 'CENABAST / Terumo',
            }
        )
        registrar_kardex_inicial(lote_jeringa_vit)

        # Lotes FEFO en Bodega Central y Vitrina para los 20 medicamentos ampliados del Arsenal APS
        for (cod, _, _, _, _, _, _, _, _, _, _, cant_bod, cant_vit, dias_bod, dias_vit) in arsenal_ampliado_spec:
            m_obj = meds_ampliados[cod]
            prefijo = cod.replace('MED-', '').replace('-', '')[:8]
            l_bod, _ = Lote.objects.get_or_create(
                medicamento=m_obj,
                numero_lote=f'{prefijo}-2026-B1',
                ubicacion=bodega,
                defaults={
                    'fecha_fabricacion': hoy - timedelta(days=45),
                    'fecha_vencimiento': hoy + timedelta(days=dias_bod),
                    'cantidad_inicial': cant_bod,
                    'cantidad_actual': cant_bod,
                    'proveedor': 'CENABAST — Remesa Oficial APS',
                },
            )
            registrar_kardex_inicial(l_bod)
            l_vit, _ = Lote.objects.get_or_create(
                medicamento=m_obj,
                numero_lote=f'{prefijo}-2026-V1',
                ubicacion=vitrina,
                defaults={
                    'fecha_fabricacion': hoy - timedelta(days=90),
                    'fecha_vencimiento': hoy + timedelta(days=dias_vit),
                    'cantidad_inicial': cant_vit,
                    'cantidad_actual': cant_vit,
                    'proveedor': 'CENABAST — Reposición Vitrina APS',
                },
            )
            registrar_kardex_inicial(l_vit)

        # ----------------------------------------------------
        # 7. PROGRAMAS GES / AUGE Y CONTROL DE CUOTAS
        # ----------------------------------------------------
        self.stdout.write("7. Creando programas de salud GES/AUGE y canastas...")
        ges_hta, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-01',
            defaults={
                'nombre': 'Hipertensión Arterial Primaria o Esencial en personas de 15 años y más',
                'descripcion': 'Garantía Explícita de Salud N° 21, tratamiento farmacológico continuo',
                'activa': True,
            }
        )
        ges_dm2, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-02',
            defaults={
                'nombre': 'Diabetes Mellitus Tipo 2',
                'descripcion': 'Garantía Explícita de Salud N° 2, hipoglucemiantes orales e insulinas',
                'activa': True,
            }
        )
        ges_epoc, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-38',
            defaults={
                'nombre': 'Enfermedad Pulmonar Obstructiva Crónica (EPOC)',
                'descripcion': 'Garantía Explícita de Salud N° 38, tratamiento inhalatorio ambulatorio APS',
                'activa': True,
            }
        )

        canasta_losartan, _ = CanastaGES.objects.get_or_create(
            patologia=ges_hta,
            medicamento=med_losartan,
            defaults={
                'cantidad_por_cuota': 60,   # 60 comprimidos (tratamiento de 30 días a 50mg c/12h)
                'cuotas_autorizadas': 12,   # 12 cuotas anuales
            }
        )
        canasta_metformina, _ = CanastaGES.objects.get_or_create(
            patologia=ges_dm2,
            medicamento=med_metformina,
            defaults={
                'cantidad_por_cuota': 60,
                'cuotas_autorizadas': 12,
            }
        )
        canasta_salbutamol, _ = CanastaGES.objects.get_or_create(
            patologia=ges_epoc,
            medicamento=med_salbutamol,
            defaults={
                'cantidad_por_cuota': 2,
                'cuotas_autorizadas': 12,
            }
        )

        # Inscripción del paciente Juan Pérez en GES Hipertensión
        paciente_juan = pacientes_creados[0]
        insc_juan_hta, _ = InscripcionGES.objects.get_or_create(
            paciente=paciente_juan,
            patologia=ges_hta,
            defaults={
                'fecha_inscripcion': hoy - timedelta(days=120),
                'fecha_inicio_periodo': hoy - timedelta(days=120),
                'fecha_fin_periodo': hoy + timedelta(days=245),
                'activa': True,
            }
        )
        # Cuotas previas de Juan Pérez (3 cuotas entregadas de 12)
        for i in range(1, 4):
            CuotaGES.objects.get_or_create(
                inscripcion=insc_juan_hta,
                canasta=canasta_losartan,
                numero_cuota=i,
                defaults={
                    'cantidad_entregada': 60,
                }
            )

        # Inscripción de María Morales en Diabetes Mellitus Tipo 2 (Con 12 cuotas entregadas -> AGOTADAS)
        paciente_maria = pacientes_creados[1]
        insc_maria_dm2, _ = InscripcionGES.objects.get_or_create(
            paciente=paciente_maria,
            patologia=ges_dm2,
            defaults={
                'fecha_inscripcion': hoy - timedelta(days=330),
                'fecha_inicio_periodo': hoy - timedelta(days=330),
                'fecha_fin_periodo': hoy + timedelta(days=35),
                'activa': True,
            }
        )
        if insc_maria_dm2.fecha_fin_periodo < hoy + timedelta(days=7):
            insc_maria_dm2.fecha_inicio_periodo = hoy - timedelta(days=330)
            insc_maria_dm2.fecha_fin_periodo = hoy + timedelta(days=35)
            insc_maria_dm2.activa = True
            insc_maria_dm2.save(update_fields=['fecha_inicio_periodo', 'fecha_fin_periodo', 'activa'])
        for i in range(1, 13):
            CuotaGES.objects.get_or_create(
                inscripcion=insc_maria_dm2,
                canasta=canasta_metformina,
                numero_cuota=i,
                defaults={
                    'cantidad_entregada': 60,
                }
            )

        # Inscripción de Pedro Alfonso Tapia Vega en GES EPOC (coherente con su receta de Salbutamol)
        paciente_pedro = pacientes_creados[4]
        InscripcionGES.objects.get_or_create(
            paciente=paciente_pedro,
            patologia=ges_epoc,
            defaults={
                'fecha_inscripcion': hoy - timedelta(days=90),
                'fecha_inicio_periodo': hoy - timedelta(days=90),
                'fecha_fin_periodo': hoy + timedelta(days=275),
                'activa': True,
            }
        )

        # 5 Patologías Crónicas GES oficiales adicionales (Decreto GES MINSAL APS -> 8 patologías totales)
        ges_depresion, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-34',
            defaults={
                'nombre': 'Depresión en personas de 15 años y más',
                'descripcion': 'Garantía Explícita de Salud N° 34, terapia farmacológica antidepresiva ambulatoria APS',
                'activa': True,
            }
        )
        ges_asma, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-61',
            defaults={
                'nombre': 'Asma Bronquial Moderada y Grave en personas de 15 años y más',
                'descripcion': 'Garantía Explícita de Salud N° 61, terapia inhalatoria de mantención y rescate en CESFAM',
                'activa': True,
            }
        )
        ges_hipotir, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-76',
            defaults={
                'nombre': 'Hipotiroidismo en personas de 15 años y más',
                'descripcion': 'Garantía Explícita de Salud N° 76, sustitución hormonal tiroidea continua en APS',
                'activa': True,
            }
        )
        ges_artrosis, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-41',
            defaults={
                'nombre': 'Artrosis de Cadera y/o Rodilla Leve o Moderada (55 años y más)',
                'descripcion': 'Garantía Explícita de Salud N° 41, manejo analgésico y antiinflamatorio ambulatorio',
                'activa': True,
            }
        )
        ges_paliativos, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-08',
            defaults={
                'nombre': 'Alivio del Dolor y Cuidados Paliativos por Cáncer Avanzado',
                'descripcion': 'Garantía Explícita de Salud N° 4, manejo escalonado del dolor oncológico y opioides',
                'activa': True,
            }
        )
        ges_iam, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-05',
            defaults={
                'nombre': 'Infarto Agudo del Miocardio (Prevención Secundaria APS)',
                'descripcion': 'Garantía Explícita de Salud N° 5, prevención secundaria cardiovascular ambulatoria en CESFAM',
                'activa': True,
            }
        )
        ges_neumonia, _ = PatologiaGES.objects.get_or_create(
            codigo='GES-20',
            defaults={
                'nombre': 'Neumonía Adquirida en la Comunidad de Manejo Ambulatorio (65 años y más)',
                'descripcion': 'Garantía Explícita de Salud N° 20, terapia antimicrobiana ambulatoria oportuna en adulto mayor',
                'activa': True,
            }
        )

        # Enriquecer canastas existentes y crear canastas para las 7 nuevas patologías GES (-> 10 patologías totales)
        CanastaGES.objects.get_or_create(patologia=ges_hta, medicamento=meds_ampliados['MED-CARD-002'], defaults={'cantidad_por_cuota': 60, 'cuotas_autorizadas': 12})
        CanastaGES.objects.get_or_create(patologia=ges_hta, medicamento=meds_ampliados['MED-CARD-003'], defaults={'cantidad_por_cuota': 30, 'cuotas_autorizadas': 12})
        CanastaGES.objects.get_or_create(patologia=ges_dm2, medicamento=meds_ampliados['MED-MET-002'], defaults={'cantidad_por_cuota': 30, 'cuotas_autorizadas': 12})
        CanastaGES.objects.get_or_create(patologia=ges_epoc, medicamento=meds_ampliados['MED-RESP-003'], defaults={'cantidad_por_cuota': 1, 'cuotas_autorizadas': 12})
        canasta_sertralina, _ = CanastaGES.objects.get_or_create(patologia=ges_depresion, medicamento=meds_ampliados['MED-SM-001'], defaults={'cantidad_por_cuota': 30, 'cuotas_autorizadas': 12})
        canasta_budesonida, _ = CanastaGES.objects.get_or_create(patologia=ges_asma, medicamento=meds_ampliados['MED-RESP-002'], defaults={'cantidad_por_cuota': 1, 'cuotas_autorizadas': 12})
        CanastaGES.objects.get_or_create(patologia=ges_asma, medicamento=med_salbutamol, defaults={'cantidad_por_cuota': 1, 'cuotas_autorizadas': 12})
        canasta_levotiroxina, _ = CanastaGES.objects.get_or_create(patologia=ges_hipotir, medicamento=meds_ampliados['MED-MET-003'], defaults={'cantidad_por_cuota': 30, 'cuotas_autorizadas': 12})
        CanastaGES.objects.get_or_create(patologia=ges_artrosis, medicamento=med_paracetamol, defaults={'cantidad_por_cuota': 60, 'cuotas_autorizadas': 12})
        canasta_ibuprofeno, _ = CanastaGES.objects.get_or_create(patologia=ges_artrosis, medicamento=meds_ampliados['MED-ANAL-002'], defaults={'cantidad_por_cuota': 30, 'cuotas_autorizadas': 12})
        canasta_tramadol, _ = CanastaGES.objects.get_or_create(patologia=ges_paliativos, medicamento=meds_ampliados['MED-ANAL-003'], defaults={'cantidad_por_cuota': 30, 'cuotas_autorizadas': 12})
        CanastaGES.objects.get_or_create(patologia=ges_paliativos, medicamento=med_morfina, defaults={'cantidad_por_cuota': 10, 'cuotas_autorizadas': 12})
        canasta_aas, _ = CanastaGES.objects.get_or_create(patologia=ges_iam, medicamento=meds_ampliados['MED-CARD-005'], defaults={'cantidad_por_cuota': 30, 'cuotas_autorizadas': 12})
        CanastaGES.objects.get_or_create(patologia=ges_iam, medicamento=meds_ampliados['MED-CARD-004'], defaults={'cantidad_por_cuota': 30, 'cuotas_autorizadas': 12})
        canasta_amox, _ = CanastaGES.objects.get_or_create(patologia=ges_neumonia, medicamento=meds_ampliados['MED-ATB-001'], defaults={'cantidad_por_cuota': 21, 'cuotas_autorizadas': 4})
        CanastaGES.objects.get_or_create(patologia=ges_neumonia, medicamento=meds_ampliados['MED-ATB-002'], defaults={'cantidad_por_cuota': 6, 'cuotas_autorizadas': 4})

        # Inscripciones GES de los 10 nuevos pacientes crónicos (pacientes_creados[5..14])
        pac_marcela = pacientes_creados[5]    # GES-76 Hipotiroidismo
        pac_roberto = pacientes_creados[6]    # GES-61 Asma Bronquial
        pac_camila = pacientes_creados[7]     # GES-34 Depresión
        pac_jorge = pacientes_creados[8]      # GES-41 Artrosis + GES-01 HTA
        pac_elena = pacientes_creados[9]      # GES-08 Cuidados Paliativos (PRAIS)
        pac_claudio = pacientes_creados[10]   # GES-02 Diabetes Tipo 2
        pac_manuel = pacientes_creados[11]    # GES-05 IAM Prevención Secundaria + GES-01 HTA
        pac_francisca = pacientes_creados[12] # GES-61 Asma + GES-76 Hipotiroidismo
        pac_teresa = pacientes_creados[13]    # GES-20 Neumonía >=65 + GES-41 Artrosis
        pac_andres = pacientes_creados[14]    # GES-05 IAM + GES-02 Diabetes Tipo 2

        for p_ges, pat_ges, can_ges, cuotas_previas in [
            (pac_marcela, ges_hipotir, canasta_levotiroxina, 2),
            (pac_roberto, ges_asma, canasta_budesonida, 3),
            (pac_camila, ges_depresion, canasta_sertralina, 2),
            (pac_jorge, ges_artrosis, canasta_ibuprofeno, 4),
            (pac_jorge, ges_hta, canasta_losartan, 4),
            (pac_elena, ges_paliativos, canasta_tramadol, 1),
            (pac_claudio, ges_dm2, canasta_metformina, 5),
            (pac_manuel, ges_iam, canasta_aas, 3),
            (pac_manuel, ges_hta, canasta_losartan, 3),
            (pac_francisca, ges_asma, canasta_budesonida, 2),
            (pac_francisca, ges_hipotir, canasta_levotiroxina, 2),
            (pac_teresa, ges_neumonia, canasta_amox, 1),
            (pac_teresa, ges_artrosis, canasta_ibuprofeno, 2),
            (pac_andres, ges_iam, canasta_aas, 4),
            (pac_andres, ges_dm2, canasta_metformina, 4),
        ]:
            insc_n, _ = InscripcionGES.objects.get_or_create(
                paciente=p_ges,
                patologia=pat_ges,
                defaults={
                    'fecha_inscripcion': hoy - timedelta(days=95),
                    'fecha_inicio_periodo': hoy - timedelta(days=95),
                    'fecha_fin_periodo': hoy + timedelta(days=270),
                    'activa': True,
                },
            )
            for num_c in range(1, cuotas_previas + 1):
                CuotaGES.objects.get_or_create(
                    inscripcion=insc_n,
                    canasta=can_ges,
                    numero_cuota=num_c,
                    defaults={'cantidad_entregada': can_ges.cantidad_por_cuota},
                )

        # ----------------------------------------------------
        # 8. CARRO DE PARO Y PLANTILLA CANÓNICA
        # ----------------------------------------------------
        self.stdout.write("8. Creando Carro de Paro de reanimación...")
        carro_paro, _ = CarroClinico.objects.get_or_create(
            nombre='Carro de Paro N° 1 - Reanimación Adulto',
            defaults={
                'tipo': CarroClinico.TipoCarro.PARO,
                'ubicacion_fisica': 'Box de Reanimación Cardiopulmonar (Urgencia APS)',
                'estado': CarroClinico.EstadoCarro.COMPLETO,
                'numero_precinto': 'PREC-2026-PARO-01',
                'fecha_ultimo_precinto': datetime.now(timezone.utc) - timedelta(days=3),
                'responsable_actual': usuarios_creados['enfermera_gonzalez'],
            }
        )

        item_adr, _ = PlantillaItemCarro.objects.get_or_create(
            carro=carro_paro,
            medicamento=med_adrenalina,
            defaults={
                'cantidad_requerida': 10,
                'cantidad_actual': 10,
                'ubicacion_en_carro': 'Cajón 1 - Medicamentos de Reanimación',
            }
        )
        item_ami, _ = PlantillaItemCarro.objects.get_or_create(
            carro=carro_paro,
            medicamento=med_amiodarona,
            defaults={
                'cantidad_requerida': 5,
                'cantidad_actual': 5,
                'ubicacion_en_carro': 'Cajón 1 - Antiarrítmicos',
            }
        )
        item_atr, _ = PlantillaItemCarro.objects.get_or_create(
            carro=carro_paro,
            medicamento=med_atropina,
            defaults={
                'cantidad_requerida': 10,
                'cantidad_actual': 10,
                'ubicacion_en_carro': 'Cajón 1 - Anticolinérgicos',
            }
        )
        # Auditoría clínica de Carro de Paro Adulto (Protocolo MINSAL/APS: 11 ítems en 3 cajones)
        for med_cp, cant_cp, ubic_cp in [
            (meds_ampliados['MED-URG-004'], 5, 'Cajón 1 - Antiarrítmicos (Lidocaína 2%)'),
            (meds_ampliados['MED-CARD-006'], 5, 'Cajón 1 - Diuréticos de Emergencia'),
            (meds_ampliados['MED-URG-005'], 5, 'Cajón 2 - Corticoides / Shock Anafiláctico'),
            (meds_ampliados['MED-URG-006'], 5, 'Cajón 2 - Antihistamínicos / Anafilaxia'),
            (meds_ampliados['MED-MET-004'], 5, 'Cajón 2 - Emergencias Metabólicas (Hipoglicemia)'),
            (meds_ampliados['MED-CTRL-003'], 5, 'Cajón 2 - Anticonvulsivantes (D.S. 405)'),
            (ins_suero, 4, 'Cajón 3 - Soluciones Parenterales'),
            (ins_jeringa, 10, 'Cajón 3 - Insumos de Acceso Venoso'),
        ]:
            PlantillaItemCarro.objects.get_or_create(
                carro=carro_paro,
                medicamento=med_cp,
                defaults={
                    'cantidad_requerida': cant_cp,
                    'cantidad_actual': cant_cp,
                    'ubicacion_en_carro': ubic_cp,
                },
            )

        # Consumo de prueba registrado por Personal Clínico -> Carro de Paro parte con faltante = 2
        if not ConsumoCarroClinico.objects.filter(carro=carro_paro).exists() and not ReposicionCarro.objects.filter(carro=carro_paro).exists():
            ConsumoCarroClinico.objects.create(
                carro=carro_paro,
                item=item_adr,
                cantidad_consumida=2,
                motivo='Atención urgencia Box Reanimación (shock anafiláctico)',
                paciente_atendido='Juan Carlos Pérez Soto (11.234.567-1)',
                personal_clinico=usuarios_creados['enfermera_gonzalez'],
            )
            item_adr.cantidad_actual = max(0, item_adr.cantidad_requerida - 2)
            item_adr.save(update_fields=['cantidad_actual'])
            carro_paro.estado = CarroClinico.EstadoCarro.INCOMPLETO
            carro_paro.save(update_fields=['estado'])

        # Carro de Unidosis de Sala con dotación base realista (4 ítems)
        carro_unidosis, _ = CarroClinico.objects.get_or_create(
            nombre='Carro de Tratamiento Unidosis - Box Procedimientos',
            defaults={
                'tipo': CarroClinico.TipoCarro.UNIDOSIS,
                'ubicacion_fisica': 'Sala de Curaciones y Tratamientos',
                'estado': CarroClinico.EstadoCarro.COMPLETO,
                'numero_precinto': 'PREC-2026-UNI-02',
                'fecha_ultimo_precinto': datetime.now(timezone.utc) - timedelta(days=1),
                'responsable_actual': usuarios_creados['enfermera_gonzalez'],
            }
        )
        PlantillaItemCarro.objects.get_or_create(
            carro=carro_unidosis,
            medicamento=med_paracetamol,
            defaults={
                'cantidad_requerida': 20,
                'cantidad_actual': 20,
                'ubicacion_en_carro': 'Cajón 1 - Analgesia y Antipiresis',
            }
        )
        PlantillaItemCarro.objects.get_or_create(
            carro=carro_unidosis,
            medicamento=med_salbutamol,
            defaults={
                'cantidad_requerida': 4,
                'cantidad_actual': 4,
                'ubicacion_en_carro': 'Bandeja Respiratoria - Broncodilatadores',
            }
        )
        PlantillaItemCarro.objects.get_or_create(
            carro=carro_unidosis,
            medicamento=med_losartan,
            defaults={
                'cantidad_requerida': 15,
                'cantidad_actual': 15,
                'ubicacion_en_carro': 'Bandeja 2 - Control Cardiovascular',
            }
        )
        PlantillaItemCarro.objects.get_or_create(
            carro=carro_unidosis,
            medicamento=med_atropina,
            defaults={
                'cantidad_requerida': 5,
                'cantidad_actual': 5,
                'ubicacion_en_carro': 'Cajón Procedimientos - Ampollas',
            }
        )
        PlantillaItemCarro.objects.get_or_create(
            carro=carro_unidosis,
            medicamento=meds_ampliados['MED-GAST-001'],
            defaults={
                'cantidad_requerida': 15,
                'cantidad_actual': 15,
                'ubicacion_en_carro': 'Cajón 1 - Protección Gástrica',
            }
        )
        PlantillaItemCarro.objects.get_or_create(
            carro=carro_unidosis,
            medicamento=meds_ampliados['MED-ANAL-002'],
            defaults={
                'cantidad_requerida': 15,
                'cantidad_actual': 15,
                'ubicacion_en_carro': 'Cajón 1 - Analgesia y Antiinflamatorios',
            }
        )
        carro_unidosis.estado = (
            CarroClinico.EstadoCarro.COMPLETO
            if carro_unidosis.esta_completo
            else CarroClinico.EstadoCarro.INCOMPLETO
        )
        carro_unidosis.save(update_fields=['estado'])

        # Carro 3: Carro de Paro N° 2 - Reanimación Pediátrica / IRA (7 ítems en 3 cajones)
        carro_paro_ped, _ = CarroClinico.objects.get_or_create(
            nombre='Carro de Paro N° 2 - Reanimación Pediátrica',
            defaults={
                'tipo': CarroClinico.TipoCarro.PARO,
                'ubicacion_fisica': 'Box Urgencia Pediátrica / Sala IRA',
                'estado': CarroClinico.EstadoCarro.COMPLETO,
                'numero_precinto': 'PREC-2026-PARO-02',
                'fecha_ultimo_precinto': datetime.now(timezone.utc) - timedelta(days=2),
                'responsable_actual': usuarios_creados['enfermera_gonzalez'],
            },
        )
        for med_pp, cant_pp, ubic_pp in [
            (med_adrenalina, 6, 'Cajón 1 - Reanimación Pediátrica'),
            (med_atropina, 6, 'Cajón 1 - Anticolinérgicos'),
            (meds_ampliados['MED-URG-005'], 4, 'Cajón 2 - Corticoides / Anafilaxia'),
            (meds_ampliados['MED-URG-006'], 4, 'Cajón 2 - Antihistamínicos'),
            (med_salbutamol, 3, 'Cajón 2 - Broncodilatadores Rescate IRA'),
            (ins_suero, 4, 'Cajón 3 - Soluciones Parenterales'),
            (ins_jeringa, 10, 'Cajón 3 - Jeringas e Insumos'),
        ]:
            PlantillaItemCarro.objects.get_or_create(
                carro=carro_paro_ped,
                medicamento=med_pp,
                defaults={
                    'cantidad_requerida': cant_pp,
                    'cantidad_actual': cant_pp,
                    'ubicacion_en_carro': ubic_pp,
                },
            )
        carro_paro_ped.estado = (
            CarroClinico.EstadoCarro.COMPLETO
            if carro_paro_ped.esta_completo
            else CarroClinico.EstadoCarro.INCOMPLETO
        )
        carro_paro_ped.save(update_fields=['estado'])

        # Carro 4: Carro Unidosis - Sala ERA / Respiratorio Adulto (5 ítems)
        carro_unidosis_era, _ = CarroClinico.objects.get_or_create(
            nombre='Carro Unidosis - Sala ERA / Respiratorio Adulto',
            defaults={
                'tipo': CarroClinico.TipoCarro.UNIDOSIS,
                'ubicacion_fisica': 'Sala ERA / Kinesiología Respiratoria APS',
                'estado': CarroClinico.EstadoCarro.COMPLETO,
                'numero_precinto': '',
                'responsable_actual': usuarios_creados['enfermera_gonzalez'],
            },
        )
        for med_era, cant_era, ubic_era in [
            (med_salbutamol, 4, 'Bandeja 1 - Broncodilatadores Rescate'),
            (meds_ampliados['MED-RESP-002'], 3, 'Bandeja 1 - Corticoides Inhalatorios (GES-61)'),
            (meds_ampliados['MED-RESP-003'], 3, 'Bandeja 1 - Anticolinérgicos EPOC (GES-38)'),
            (meds_ampliados['MED-URG-005'], 4, 'Bandeja 2 - Corticoide Sistémico Crisis'),
            (ins_suero, 6, 'Bandeja 3 - Suero Fisiológico Nebulización'),
        ]:
            PlantillaItemCarro.objects.get_or_create(
                carro=carro_unidosis_era,
                medicamento=med_era,
                defaults={
                    'cantidad_requerida': cant_era,
                    'cantidad_actual': cant_era,
                    'ubicacion_en_carro': ubic_era,
                },
            )
        carro_unidosis_era.estado = (
            CarroClinico.EstadoCarro.COMPLETO
            if carro_unidosis_era.esta_completo
            else CarroClinico.EstadoCarro.INCOMPLETO
        )
        carro_unidosis_era.save(update_fields=['estado'])

        # ----------------------------------------------------
        # 9. RECETAS MÉDICAS Y DISPENSACIÓN ASISTENCIAL GRATUITA
        # ----------------------------------------------------
        self.stdout.write("9. Creando recetas y dispensaciones con tercero autorizado ($0 copago)...")

        receta_juan, _ = Receta.objects.get_or_create(
            numero_receta='REC-2026-00101',
            defaults={
                'paciente': paciente_juan,
                'medico': medicos_creados[0],
                'tipo': Receta.TipoReceta.CRONICA,
                'estado': Receta.EstadoReceta.DISPENSADA_TOTAL,
                'diagnostico': 'Hipertensión Arterial Primaria I10 (GES 01)',
                'fecha_emision': hoy - timedelta(days=2),
                'fecha_vencimiento': hoy + timedelta(days=28),
                'observaciones': 'Tratamiento crónico mensual. Control en 6 meses.',
            }
        )
        det_receta_juan, _ = DetalleReceta.objects.get_or_create(
            receta=receta_juan,
            medicamento=med_losartan,
            defaults={
                'cantidad_prescrita': 60,
                'cantidad_dispensada': 60,
                'posologia': '1 comprimido cada 12 horas por vía oral',
                'dias_tratamiento': 30,
            }
        )

        # Tercero autorizado para Juan Pérez (su hija Carolina)
        tercero_carolina, _ = TerceroAutorizado.objects.get_or_create(
            rut='20.123.456-5',
            defaults={
                'nombres': 'Carolina Andrea',
                'apellido_paterno': 'Pérez',
                'apellido_materno': 'Soto',
                'parentesco': 'Hija / Cuidadora principal',
                'telefono': '+56988887777',
            }
        )

        dispensacion_juan = Dispensacion.objects.filter(receta=receta_juan).order_by('id').first()
        if dispensacion_juan is None:
            dispensacion_juan = Dispensacion.objects.create(
                receta=receta_juan,
                usuario_dispensador=usuarios_creados['tecnico_alvarez'],
                retiro_tercero=True,
                tercero_autorizado=tercero_carolina,
                copago=0,  # $0 Copago estricto
                observaciones='Retiro por hija con poder simple y cédula de identidad original.',
            )

        # Lote seleccionado por FEFO
        if not DetalleDispensacion.objects.filter(dispensacion=dispensacion_juan, detalle_receta=det_receta_juan).exists():
            lote_fefo_sugerido = med_losartan.lotes_fefo().first()
            if lote_fefo_sugerido:
                DetalleDispensacion.objects.create(
                    dispensacion=dispensacion_juan,
                    detalle_receta=det_receta_juan,
                    lote=lote_fefo_sugerido,
                    cantidad=60,
                    fefo_override=False,
                    justificacion_override='',
                )

        # Receta vencida de demostración (bloqueada en ventanilla)
        receta_vencida_demo, _ = Receta.objects.get_or_create(
            numero_receta='REC-2026-00102',
            defaults={
                'paciente': pacientes_creados[2], # Carlos Silva
                'medico': medicos_creados[1],     # Dra. Valenzuela
                'tipo': Receta.TipoReceta.SIMPLE,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Síndrome febril inespecífico / Cefalea tensional',
                'fecha_emision': hoy - timedelta(days=33),
                'fecha_vencimiento': hoy - timedelta(days=18),
                'observaciones': 'Reposo por 48 horas y analgesia SOS.',
            }
        )
        DetalleReceta.objects.get_or_create(
            receta=receta_vencida_demo,
            medicamento=med_paracetamol,
            defaults={
                'cantidad_prescrita': 20,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido cada 8 horas por 5 días en caso de dolor o fiebre',
                'dias_tratamiento': 5,
            }
        )

        # Receta simple vigente lista para atención directa en ventanilla
        receta_vigente_demo, _ = Receta.objects.get_or_create(
            numero_receta='REC-2026-00103',
            defaults={
                'paciente': pacientes_creados[2], # Carlos Silva
                'medico': medicos_creados[1],     # Dra. Valenzuela
                'tipo': Receta.TipoReceta.SIMPLE,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Control sintomático respiratorio y analgesia',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=15),
                'observaciones': 'Receta simple vigente para entrega inmediata en ventanilla.',
            }
        )
        DetalleReceta.objects.get_or_create(
            receta=receta_vigente_demo,
            medicamento=med_paracetamol,
            defaults={
                'cantidad_prescrita': 20,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido cada 8 horas si presenta dolor o fiebre',
                'dias_tratamiento': 7,
            }
        )

        # Receta Retenida / Controlada pendiente de autorización del Q.F.
        receta_ctrl_demo, _ = Receta.objects.get_or_create(
            numero_receta='REC-2026-00104',
            defaults={
                'paciente': pacientes_creados[3], # Ana Luisa Carrasco
                'medico': medicos_creados[0],     # Dr. Alarcón
                'tipo': Receta.TipoReceta.RETENIDA,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Trastorno de ansiedad generalizada en control APS',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=30),
                'autorizada_qf': False,
                'observaciones': 'Receta retenida de psicotrópico. Requiere visación del Químico Farmacéutico antes de entrega.',
            }
        )
        DetalleReceta.objects.get_or_create(
            receta=receta_ctrl_demo,
            medicamento=med_clonazepam,
            defaults={
                'cantidad_prescrita': 30,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido por la noche antes de dormir',
                'dias_tratamiento': 30,
            }
        )

        # Receta vigente de inhalador broncodilatador lista para entrega en ventanilla
        receta_salb_demo, _ = Receta.objects.get_or_create(
            numero_receta='REC-2026-00105',
            defaults={
                'paciente': pacientes_creados[4], # Pedro Alfonso Tapia Vega
                'medico': medicos_creados[2],     # Dr. Jorge Silva
                'tipo': Receta.TipoReceta.SIMPLE,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'EPOC estable en control ambulatorio APS',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=15),
                'observaciones': 'Usar 2 puff cada 8 horas en caso de disnea.',
            }
        )
        DetalleReceta.objects.get_or_create(
            receta=receta_salb_demo,
            medicamento=med_salbutamol,
            defaults={
                'cantidad_prescrita': 2,
                'cantidad_dispensada': 0,
                'posologia': '2 inhalaciones cada 8 horas',
                'dias_tratamiento': 30,
            }
        )

        # Asegurar que recetas de prueba con fármacos simples (ej. Paracetamol) no queden marcadas como retenidas/controladas
        for rec_simple_check in Receta.objects.filter(tipo__in=[Receta.TipoReceta.RETENIDA, Receta.TipoReceta.CHEQUE]):
            if rec_simple_check.detalles.exists() and not rec_simple_check.tiene_medicamento_controlado:
                rec_simple_check.tipo = Receta.TipoReceta.SIMPLE
                rec_simple_check.save(update_fields=['tipo'])

        # ----------------------------------------------------
        # 10. LIBRO OFICIAL DIGITAL DE MEDICAMENTOS CONTROLADOS
        # ----------------------------------------------------
        self.stdout.write("10. Creando asientos foliados en Libro Oficial de Controlados...")
        asientos_ctrl = [
            {
                'folio': 1,
                'medicamento': med_clonazepam,
                'lote': lote_clona,
                'tipo_movimiento': LibroControlados.TipoMovimiento.INGRESO,
                'cantidad': 200,
                'saldo_anterior': 0,
                'saldo_posterior': 200,
                'quimico_responsable': usuarios_creados['qf_suazo'],
                'verificacion_2fa': True,
                'observaciones': 'Ingreso remesa CENABAST Guía Despacho N° 98402',
            },
            {
                'folio': 2,
                'medicamento': med_clonazepam,
                'lote': lote_clona,
                'tipo_movimiento': LibroControlados.TipoMovimiento.EGRESO,
                'cantidad': 120,
                'saldo_anterior': 200,
                'saldo_posterior': 80,
                'paciente': pacientes_creados[3],
                'quimico_responsable': usuarios_creados['qf_suazo'],
                'verificacion_2fa': True,
                'observaciones': 'Dispensación bajo Receta Cheque Oficial N° 449210-B',
            },
            {
                'folio': 3,
                'medicamento': med_morfina,
                'lote': lote_morfina,
                'tipo_movimiento': LibroControlados.TipoMovimiento.INGRESO,
                'cantidad': 100,
                'saldo_anterior': 0,
                'saldo_posterior': 100,
                'quimico_responsable': usuarios_creados['qf_suazo'],
                'verificacion_2fa': True,
                'observaciones': 'Recepción anual estupefacientes Resolución Sanitaria Seremi N° 2026/410',
            },
        ]
        for a_data in asientos_ctrl:
            asiento_obj, _ = LibroControlados.objects.get_or_create(
                folio=a_data['folio'],
                defaults=a_data
            )
            if asiento_obj.folio == 3 and asiento_obj.quimico_responsable_id != usuarios_creados['qf_suazo'].pk:
                asiento_obj.quimico_responsable = usuarios_creados['qf_suazo']
                asiento_obj.save(update_fields=['quimico_responsable'])

        # ----------------------------------------------------
        # 11. AUDITORÍA INMUTABLE Y ALERTAS EN POSTGRESQL (JSONB)
        # ----------------------------------------------------
        self.stdout.write("11. Poblando tablas PostgreSQL de Auditoría Inmutable (JSONB) y Alertas...")
        if AuditoriaInmutable.objects.count() == 0:
            AuditoriaInmutable.objects.create(
                timestamp=datetime.now(timezone.utc) - timedelta(days=2),
                ip_origen='192.168.1.105',
                usuario=usuarios_creados['tecnico_alvarez'],
                usuario_username=usuarios_creados['tecnico_alvarez'].username,
                rol=usuarios_creados['tecnico_alvarez'].rol,
                accion='Dispensación asistencial gratuita ($0 Copago)',
                entidad_afectada='Dispensación #1 - Receta REC-2026-00101',
                valores_anteriores={'estado_receta': 'pendiente', 'copago': 0, 'stock_lote': 180},
                valores_nuevos={
                    'estado_receta': 'total',
                    'paciente': '11.234.567-1',
                    'tercero_rut': '20.123.456-5',
                    'lote_dispensado': 'LOS-2026-A1',
                    'cantidad': 60,
                    'stock_restante': 120,
                },
            )
            AuditoriaInmutable.objects.create(
                timestamp=datetime.now(timezone.utc) - timedelta(days=1),
                ip_origen='192.168.1.110',
                usuario=usuarios_creados['qf_suazo'],
                usuario_username=usuarios_creados['qf_suazo'].username,
                rol=usuarios_creados['qf_suazo'].rol,
                accion='Asiento en Libro Oficial Digital de Controlados (D.S. 404/405)',
                entidad_afectada='LibroControlados Folio #2',
                valores_anteriores={'saldo': 200},
                valores_nuevos={'saldo': 80, 'egreso': 120, '2fa_validado': True, 'receta_cheque': '449210-B'},
            )
            AuditoriaInmutable.objects.create(
                timestamp=datetime.now(timezone.utc) - timedelta(hours=5),
                ip_origen='192.168.1.115',
                usuario=usuarios_creados['qf_suazo'],
                usuario_username=usuarios_creados['qf_suazo'].username,
                rol=usuarios_creados['qf_suazo'].rol,
                accion='Advertencia de Override FEFO Autorizado',
                entidad_afectada='Lote LOS-2026-B2',
                valores_anteriores={'lote_fefo_sugerido': 'LOS-2026-A1'},
                valores_nuevos={
                    'lote_forzado': 'LOS-2026-B2',
                    'justificacion': 'Requerimiento de presentación en frasco sellado para paciente adulto mayor con movilidad reducida',
                },
            )
            AuditoriaInmutable.objects.create(
                timestamp=datetime.now(timezone.utc) - timedelta(hours=2),
                ip_origen='192.168.1.120',
                usuario=usuarios_creados['enfermera_gonzalez'],
                usuario_username=usuarios_creados['enfermera_gonzalez'].username,
                rol=usuarios_creados['enfermera_gonzalez'].rol,
                accion='Verificación y Precintado de Carro de Paro',
                entidad_afectada='Carro de Paro N° 1 - Reanimación Adulto',
                valores_anteriores={'estado': 'incompleto', 'precinto': 'PREC-2026-PARO-00'},
                valores_nuevos={'estado': 'completo', 'precinto': 'PREC-2026-PARO-01', 'dotacion': '100%'},
            )

        if AlertaSistema.objects.count() == 0:
            AlertaSistema.objects.create(
                tipo='vencimiento_critico',
                nivel='CRITICO',
                medicamento='Losartán Potásico 50 mg',
                lote='LOS-2026-A1',
                dias_restantes=20,
                ubicacion='Vitrina de Dispensación',
                mensaje='Vencimiento crítico en 20 días (<= 30 días). Prioridad FEFO inmediata.',
            )
            AlertaSistema.objects.create(
                tipo='vencimiento_medio',
                nivel='URGENTE',
                medicamento='Metformina Clorhidrato 850 mg',
                lote='MET-2026-01',
                dias_restantes=45,
                ubicacion='Vitrina de Dispensación',
                mensaje='Vencimiento próximo en 45 días (rango 31-60 días).',
            )
            AlertaSistema.objects.create(
                tipo='vencimiento_preventivo',
                nivel='PREVENTIVO',
                medicamento='Paracetamol 500 mg',
                lote='PAR-2026-01',
                dias_restantes=85,
                ubicacion='Vitrina de Dispensación',
                mensaje='Alerta preventiva de caducidad a 90 días.',
            )

        # Sincronización opcional secundaria si MongoDB está activo
        try:
            db = get_mongo_db()
            if db is not None:
                # a) Auditoría inmutable
                registros_auditoria = [
                    {
                        'timestamp': (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
                        'ip_origen': '192.168.1.105',
                        'usuario_id': usuarios_creados['tecnico_alvarez'].id,
                        'usuario_username': usuarios_creados['tecnico_alvarez'].username,
                        'rol': usuarios_creados['tecnico_alvarez'].rol,
                        'accion': 'Dispensación asistencial gratuita',
                        'entidad_afectada': 'Dispensación #1 - Receta REC-2026-00101',
                        'valores_anteriores': {'estado_receta': 'pendiente', 'copago': 0},
                        'valores_nuevos': {
                            'estado_receta': 'total',
                            'paciente': '11.234.567-1',
                            'tercero_rut': '20.123.456-5',
                            'lote_dispensado': 'LOS-2026-A1',
                            'cantidad': 60,
                        },
                    },
                    {
                        'timestamp': (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                        'ip_origen': '192.168.1.110',
                        'usuario_id': usuarios_creados['qf_suazo'].id,
                        'usuario_username': usuarios_creados['qf_suazo'].username,
                        'rol': usuarios_creados['qf_suazo'].rol,
                        'accion': 'Asiento en Libro Oficial Digital de Controlados',
                        'entidad_afectada': 'LibroControlados Folio #2',
                        'valores_anteriores': {'saldo': 200},
                        'valores_nuevos': {'saldo': 80, 'egreso': 120, '2fa_validado': True},
                    },
                    {
                        'timestamp': (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(),
                        'ip_origen': '192.168.1.115',
                        'usuario_id': usuarios_creados['qf_suazo'].id,
                        'usuario_username': usuarios_creados['qf_suazo'].username,
                        'rol': usuarios_creados['qf_suazo'].rol,
                        'accion': 'Advertencia de Override FEFO',
                        'entidad_afectada': 'Lote LOS-2026-B2',
                        'valores_anteriores': {'lote_fefo_sugerido': 'LOS-2026-A1'},
                        'valores_nuevos': {
                            'lote_forzado': 'LOS-2026-B2',
                            'justificacion': 'Requerimiento de presentación en frasco sellado para paciente con movilidad reducida',
                        },
                    },
                ]
                if not list(db.auditoria_inmutable.find({})):
                    db.auditoria_inmutable.insert_many(registros_auditoria)
                self.stdout.write("  - Colección 'auditoria_inmutable' poblada OK")

                # b) Recursos FHIR estandarizados (HL7 / FHIR R4)
                recursos_fhir = [
                    {
                        'resourceType': 'Patient',
                        'id': 'paciente-11234567-1',
                        'identifier': [
                            {
                                'use': 'official',
                                'system': 'urn:oid:2.16.152.1.2.1', # OID del Registro Civil Chile (RUN)
                                'value': '11.234.567-1'
                            }
                        ],
                        'name': [
                            {
                                'use': 'official',
                                'family': 'Pérez',
                                '_family': {'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/humanname-mothers-family', 'valueString': 'Soto'}]},
                                'given': ['Juan', 'Carlos']
                            }
                        ],
                        'gender': 'male',
                        'birthDate': '1958-04-15',
                        'telecom': [{'system': 'phone', 'value': '+56987654321', 'use': 'mobile'}],
                        'address': [{'use': 'home', 'line': ['Av. Los Aromos 1240'], 'city': 'La Florida', 'state': 'Metropolitana'}],
                    },
                    {
                        'resourceType': 'MedicationRequest',
                        'id': 'receta-2026-00101',
                        'status': 'completed',
                        'intent': 'order',
                        'subject': {'reference': 'Patient/paciente-11234567-1', 'display': 'Juan Carlos Pérez Soto'},
                        'medicationCodeableConcept': {
                            'coding': [
                                {
                                    'system': 'http://minsal.cl/farmaco/atc',
                                    'code': 'C09CA01',
                                    'display': 'Losartán Potásico 50 mg comprimido'
                                }
                            ]
                        },
                        'authoredOn': (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
                        'requester': {'display': 'Dr. Matías Alarcón Paredes (SIS: MED-48291)'},
                        'dispenseRequest': {
                            'validityPeriod': {
                                'start': (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
                                'end': (datetime.now(timezone.utc) + timedelta(days=28)).isoformat(),
                            },
                            'numberOfRepeatsAllowed': 1,
                            'quantity': {'value': 60, 'unit': 'comprimido'},
                        }
                    },
                    {
                        'resourceType': 'MedicationDispense',
                        'id': 'dispensacion-2026-00001',
                        'status': 'completed',
                        'medicationCodeableConcept': {
                            'coding': [{'system': 'http://minsal.cl/farmaco/atc', 'code': 'C09CA01', 'display': 'Losartán Potásico 50 mg'}]
                        },
                        'subject': {'reference': 'Patient/paciente-11234567-1'},
                        'authorizingPrescription': [{'reference': 'MedicationRequest/receta-2026-00101'}],
                        'performer': [{'actor': {'display': 'Rodrigo Álvarez Castro (Técnico en Farmacia)'}}],
                        'quantity': {'value': 60, 'unit': 'comprimido'},
                        'whenHandedOver': (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
                        'note': [{'text': 'Retirado por tercero autorizado: Carolina Pérez Soto (RUT: 20.123.456-5)'}]
                    }
                ]
                if not list(db.recursos_fhir.find({})):
                    db.recursos_fhir.insert_many(recursos_fhir)
                self.stdout.write("  - Colección 'recursos_fhir' poblada con esquemas HL7/FHIR OK")

                # c) Alertas del sistema (Vencimientos 30/60/90 días y quiebre de stock)
                alertas = [
                    {
                        'timestamp': datetime.now(timezone.utc).isoformat(),
                        'tipo': 'vencimiento_critico',
                        'plazo_dias': 30,
                        'medicamento': 'Losartán Potásico 50 mg',
                        'lote': 'LOS-2026-A1',
                        'dias_restantes': 20,
                        'fecha_vencimiento': (hoy + timedelta(days=20)).isoformat(),
                        'ubicacion': 'Vitrina de Dispensación',
                        'nivel': 'CRITICO',
                        'leido': False,
                    },
                    {
                        'timestamp': datetime.now(timezone.utc).isoformat(),
                        'tipo': 'vencimiento_medio',
                        'plazo_dias': 60,
                        'medicamento': 'Metformina Clorhidrato 850 mg',
                        'lote': 'MET-2026-01',
                        'dias_restantes': 45,
                        'fecha_vencimiento': (hoy + timedelta(days=45)).isoformat(),
                        'ubicacion': 'Vitrina de Dispensación',
                        'nivel': 'MEDIO',
                        'leido': False,
                    },
                    {
                        'timestamp': datetime.now(timezone.utc).isoformat(),
                        'tipo': 'vencimiento_preventivo',
                        'plazo_dias': 90,
                        'medicamento': 'Paracetamol 500 mg',
                        'lote': 'PAR-2026-01',
                        'dias_restantes': 85,
                        'fecha_vencimiento': (hoy + timedelta(days=85)).isoformat(),
                        'ubicacion': 'Vitrina de Dispensación',
                        'nivel': 'PREVENTIVO',
                        'leido': False,
                    },
                    {
                        'timestamp': datetime.now(timezone.utc).isoformat(),
                        'tipo': 'quiebre_stock',
                        'medicamento': 'Morfina Clorhidrato 10 mg/ml',
                        'stock_actual': 45,
                        'stock_minimo': 20,
                        'nivel': 'INFORMATIVO',
                        'mensaje': 'Stock cercano a umbral de reposición ministerial',
                        'leido': False,
                    }
                ]
                if not list(db.alertas_sistema.find({})):
                    db.alertas_sistema.insert_many(alertas)
                self.stdout.write("  - Colección 'alertas_sistema' poblada con notificaciones OK")

        except Exception as e:
            self.stdout.write(self.style.WARNING(f"Aviso MongoDB: {e}"))

        # 12. Escenarios de Simulación Docente (Evaluaciones / Talleres)
        self.stdout.write("12. Creando escenarios de simulación docente...")
        admin_seed = usuarios_creados.get('admin') or Usuario.objects.filter(rol=Usuario.Rol.ADMINISTRADOR).first()
        hay_activo = EscenarioSimulacion.objects.filter(activo=True).exists()

        # Pacientes y recetas exclusivas del escenario "Demo Integral — Evaluación Total CESFAM" (idempotente)
        demo_ruts = [
            '17.482.910-1',
            '6.482.915-7',
            '15.928.374-7',
            '9.234.817-2',
            '10.456.789-4',
            '7.321.654-0',
            '16.234.890-6',
            '12.845.612-0',
        ]
        demo_recetas_nums = [
            'REC-DEMO-001',
            'REC-DEMO-002',
            'REC-DEMO-003',
            'REC-DEMO-004',
            'REC-DEMO-005',
            'REC-DEMO-006',
            'REC-DEMO-007',
            'REC-DEMO-008',
        ]

        defensa_recetas_nums = [
            'REC-DEF-001',
            'REC-DEF-002',
            'REC-DEF-003',
            'REC-DEF-004',
            'REC-DEF-005',
            'REC-DEF-006',
            'REC-DEF-007',
            'REC-DEF-008',
        ]

        esc_base, _ = EscenarioSimulacion.objects.get_or_create(
            nombre='Escenario Base — Operación General CESFAM',
            defaults={
                'descripcion': 'Operación general completa del CESFAM con todo el padrón de pacientes y recetas disponibles.',
                'activo': not hay_activo,
                'creado_por': admin_seed,
            },
        )
        esc_base.pacientes.set(Paciente.objects.exclude(rut__in=demo_ruts))
        esc_base.recetas.set(Receta.objects.exclude(numero_receta__in=(demo_recetas_nums + defensa_recetas_nums)))

        esc_eval, _ = EscenarioSimulacion.objects.get_or_create(
            nombre='Evaluación 1 — Crónicos GES y Controlados ISP',
            defaults={
                'descripcion': 'Taller evaluado focalizado en 3 pacientes (crónicos GES + controlados ISP) y 2 recetas activas para evaluación práctica.',
                'activo': False,
                'creado_por': admin_seed,
            },
        )
        pacientes_eval = list(
            Paciente.objects.filter(rut__in=['8.765.432-K', '7.654.321-6', '9.876.543-3'])
        )
        if not pacientes_eval:
            pacientes_eval = list(Paciente.objects.filter(cronico=True).exclude(rut__in=demo_ruts).order_by('id')[:3])
        recetas_eval = list(
            Receta.objects.filter(numero_receta__in=['REC-2026-00104', 'REC-2026-00105'])
        )
        if not recetas_eval:
            recetas_eval = list(
                Receta.objects.filter(paciente_id__in=[p.id for p in pacientes_eval]).order_by('-id')[:2]
            )
        esc_eval.pacientes.set(pacientes_eval)
        esc_eval.recetas.set(recetas_eval)

        # ----------------------------------------------------
        # 12B. ESCENARIO COMPLETO: DEMO INTEGRAL — EVALUACIÓN TOTAL CESFAM
        # ----------------------------------------------------
        self.stdout.write("12B. Configurando escenario 'Demo Integral — Evaluación Total CESFAM'...")

        # 4 Pacientes propios de este escenario
        pac_demo_1, _ = Paciente.objects.get_or_create(
            rut='17.482.910-1',
            defaults={
                'nombres': 'Valentina Paz',
                'apellido_paterno': 'Muñoz',
                'apellido_materno': 'Contreras',
                'fecha_nacimiento': date(1991, 5, 18),
                'sexo': 'F',
                'direccion': 'Av. Vicuña Mackenna 4820, Macul',
                'telefono': '+56971234501',
                'email': 'valentina.munoz@correo.cl',
                'prevision': Paciente.Prevision.FONASA_B,
                'cronico': False,
            },
        )

        pac_demo_2, _ = Paciente.objects.get_or_create(
            rut='6.482.915-7',
            defaults={
                'nombres': 'Héctor Manuel',
                'apellido_paterno': 'Riquelme',
                'apellido_materno': 'Araya',
                'fecha_nacimiento': date(1951, 9, 12),
                'sexo': 'M',
                'direccion': 'Pasaje Las Magnolias 215, La Florida',
                'telefono': '+56971234502',
                'email': 'hector.riquelme@correo.cl',
                'prevision': Paciente.Prevision.FONASA_A,
                'cronico': True,
                'tercero_autorizado_nombre': 'Javiera Constanza Riquelme Morales',
                'tercero_autorizado_rut': '18.654.321-1',
                'tercero_autorizado_parentesco': 'Hija / Cuidadora autorizada',
            },
        )
        # Asegurar datos de tercero autorizado en re-ejecuciones idempotentes
        if not pac_demo_2.tercero_autorizado_rut:
            pac_demo_2.tercero_autorizado_nombre = 'Javiera Constanza Riquelme Morales'
            pac_demo_2.tercero_autorizado_rut = '18.654.321-1'
            pac_demo_2.tercero_autorizado_parentesco = 'Hija / Cuidadora autorizada'
            pac_demo_2.save(update_fields=[
                'tercero_autorizado_nombre',
                'tercero_autorizado_rut',
                'tercero_autorizado_parentesco',
            ])
        TerceroAutorizado.objects.get_or_create(
            rut='18.654.321-1',
            defaults={
                'nombres': 'Javiera Constanza',
                'apellido_paterno': 'Riquelme',
                'apellido_materno': 'Morales',
                'parentesco': 'Hija / Cuidadora autorizada',
                'telefono': '+56981112233',
            },
        )
        insc_demo_hta, _ = InscripcionGES.objects.get_or_create(
            paciente=pac_demo_2,
            patologia=ges_hta,
            defaults={
                'fecha_inscripcion': hoy - timedelta(days=60),
                'fecha_inicio_periodo': hoy - timedelta(days=60),
                'fecha_fin_periodo': hoy + timedelta(days=305),
                'activa': True,
            },
        )
        for cuota_n in range(1, 3):
            CuotaGES.objects.get_or_create(
                inscripcion=insc_demo_hta,
                canasta=canasta_losartan,
                numero_cuota=cuota_n,
                defaults={'cantidad_entregada': 30},
            )

        pac_demo_3, _ = Paciente.objects.get_or_create(
            rut='15.928.374-7',
            defaults={
                'nombres': 'Diego Ignacio',
                'apellido_paterno': 'Fuentes',
                'apellido_materno': 'Salgado',
                'fecha_nacimiento': date(1984, 3, 27),
                'sexo': 'M',
                'direccion': 'Av. Irarrázaval 3190, Ñuñoa',
                'telefono': '+56971234503',
                'email': 'diego.fuentes@correo.cl',
                'prevision': Paciente.Prevision.FONASA_D,
                'cronico': False,
            },
        )

        pac_demo_4, _ = Paciente.objects.get_or_create(
            rut='9.234.817-2',
            defaults={
                'nombres': 'Rosa Elena',
                'apellido_paterno': 'Contreras',
                'apellido_materno': 'Valdés',
                'fecha_nacimiento': date(1956, 11, 4),
                'sexo': 'F',
                'direccion': 'Calle Santa Rosa 5412, San Joaquín',
                'telefono': '+56971234504',
                'email': 'rosa.contreras@correo.cl',
                'prevision': Paciente.Prevision.PRAIS,
                'cronico': True,
            },
        )
        insc_demo_epoc, _ = InscripcionGES.objects.get_or_create(
            paciente=pac_demo_4,
            patologia=ges_epoc,
            defaults={
                'fecha_inscripcion': hoy - timedelta(days=90),
                'fecha_inicio_periodo': hoy - timedelta(days=90),
                'fecha_fin_periodo': hoy + timedelta(days=275),
                'activa': True,
            },
        )
        CuotaGES.objects.get_or_create(
            inscripcion=insc_demo_epoc,
            canasta=canasta_salbutamol,
            numero_cuota=1,
            defaults={'cantidad_entregada': 2},
        )

        # 4 Pacientes adicionales de Demo Integral (Multimedicamento GES-02, Cuota 12/12 agotada, Agudo + Tercero, Estupefaciente D.S. 404)
        pac_demo_5, _ = Paciente.objects.get_or_create(
            rut='10.456.789-4',
            defaults={
                'nombres': 'Carmen Gloria',
                'apellido_paterno': 'Sepúlveda',
                'apellido_materno': 'Lagos',
                'fecha_nacimiento': date(1966, 7, 22),
                'sexo': 'F',
                'direccion': 'Av. Alemania 1140, Temuco',
                'telefono': '+56971234505',
                'email': 'carmen.sepulveda@correo.cl',
                'prevision': Paciente.Prevision.FONASA_B,
                'cronico': True,
            },
        )
        insc_demo_dm2_carmen, _ = InscripcionGES.objects.get_or_create(
            paciente=pac_demo_5,
            patologia=ges_dm2,
            defaults={
                'fecha_inscripcion': hoy - timedelta(days=120),
                'fecha_inicio_periodo': hoy - timedelta(days=120),
                'fecha_fin_periodo': hoy + timedelta(days=245),
                'activa': True,
            },
        )
        for cuota_n in range(1, 5):
            CuotaGES.objects.get_or_create(
                inscripcion=insc_demo_dm2_carmen,
                canasta=canasta_metformina,
                numero_cuota=cuota_n,
                defaults={'cantidad_entregada': 60},
            )

        pac_demo_6, _ = Paciente.objects.get_or_create(
            rut='7.321.654-0',
            defaults={
                'nombres': 'Patricio Eduardo',
                'apellido_paterno': 'Navarro',
                'apellido_materno': 'Paredes',
                'fecha_nacimiento': date(1954, 1, 19),
                'sexo': 'M',
                'direccion': 'Calle Manuel Montt 670, Temuco',
                'telefono': '+56971234506',
                'email': 'patricio.navarro@correo.cl',
                'prevision': Paciente.Prevision.FONASA_A,
                'cronico': True,
            },
        )
        insc_demo_dm2_agotada, _ = InscripcionGES.objects.get_or_create(
            paciente=pac_demo_6,
            patologia=ges_dm2,
            defaults={
                'fecha_inscripcion': hoy - timedelta(days=330),
                'fecha_inicio_periodo': hoy - timedelta(days=330),
                'fecha_fin_periodo': hoy + timedelta(days=35),
                'activa': True,
            },
        )
        if insc_demo_dm2_agotada.fecha_fin_periodo < hoy + timedelta(days=7):
            insc_demo_dm2_agotada.fecha_inicio_periodo = hoy - timedelta(days=330)
            insc_demo_dm2_agotada.fecha_fin_periodo = hoy + timedelta(days=35)
            insc_demo_dm2_agotada.activa = True
            insc_demo_dm2_agotada.save(update_fields=['fecha_inicio_periodo', 'fecha_fin_periodo', 'activa'])
        for cuota_n in range(1, 13):
            CuotaGES.objects.get_or_create(
                inscripcion=insc_demo_dm2_agotada,
                canasta=canasta_metformina,
                numero_cuota=cuota_n,
                defaults={'cantidad_entregada': 60},
            )

        pac_demo_7, _ = Paciente.objects.get_or_create(
            rut='16.234.890-6',
            defaults={
                'nombres': 'Sofía Alejandra',
                'apellido_paterno': 'Herrera',
                'apellido_materno': 'Bustos',
                'fecha_nacimiento': date(1988, 10, 9),
                'sexo': 'F',
                'direccion': 'Av. Pablo Neruda 02180, Temuco',
                'telefono': '+56971234507',
                'email': 'sofia.herrera@correo.cl',
                'prevision': Paciente.Prevision.FONASA_C,
                'cronico': False,
                'tercero_autorizado_nombre': 'Mauricio Andrés Soto Riquelme',
                'tercero_autorizado_rut': '16.987.432-8',
                'tercero_autorizado_parentesco': 'Cónyuge autorizado',
            },
        )
        if not pac_demo_7.tercero_autorizado_rut:
            pac_demo_7.tercero_autorizado_nombre = 'Mauricio Andrés Soto Riquelme'
            pac_demo_7.tercero_autorizado_rut = '16.987.432-8'
            pac_demo_7.tercero_autorizado_parentesco = 'Cónyuge autorizado'
            pac_demo_7.save(update_fields=[
                'tercero_autorizado_nombre',
                'tercero_autorizado_rut',
                'tercero_autorizado_parentesco',
            ])
        TerceroAutorizado.objects.get_or_create(
            rut='16.987.432-8',
            defaults={
                'nombres': 'Mauricio Andrés',
                'apellido_paterno': 'Soto',
                'apellido_materno': 'Riquelme',
                'parentesco': 'Cónyuge autorizado',
                'telefono': '+56982223344',
            },
        )

        pac_demo_8, _ = Paciente.objects.get_or_create(
            rut='12.845.612-0',
            defaults={
                'nombres': 'Luis Fernando',
                'apellido_paterno': 'Cáceres',
                'apellido_materno': 'Bravo',
                'fecha_nacimiento': date(1960, 4, 2),
                'sexo': 'M',
                'direccion': 'Calle Caupolicán 1490, Temuco',
                'telefono': '+56971234508',
                'email': 'luis.caceres@correo.cl',
                'prevision': Paciente.Prevision.FONASA_D,
                'cronico': True,
            },
        )

        # 8 Recetas que cubren todos los casos (Simple, Crónica GES + Tercero, Multimedicamento GES, Cuota 12/12 agotada, Agudo multimedicamento, Psicotrópico D.S. 405, Estupefaciente D.S. 404 y Vencida -10d)
        rec_demo_a, _ = Receta.objects.get_or_create(
            numero_receta='REC-DEMO-001',
            defaults={
                'paciente': pac_demo_1,
                'medico': medicos_creados[1],
                'tipo': Receta.TipoReceta.SIMPLE,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Cefalea tensional y cuadro febril leve en atención APS',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=15),
                'observaciones': 'Receta simple vigente lista para dispensación FEFO e impresión de comprobante formal INACAP.',
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_a,
            medicamento=med_paracetamol,
            defaults={
                'cantidad_prescrita': 20,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido cada 8 horas por vía oral en caso de dolor o fiebre',
                'dias_tratamiento': 7,
            },
        )

        rec_demo_b, _ = Receta.objects.get_or_create(
            numero_receta='REC-DEMO-002',
            defaults={
                'paciente': pac_demo_2,
                'medico': medicos_creados[0],
                'tipo': Receta.TipoReceta.CRONICA,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Hipertensión Arterial Esencial I10 (GES-01) — Retiro por tercero autorizado',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=30),
                'observaciones': 'Paciente adulto mayor crónico GES-01. Retiro autorizado a hija Javiera Riquelme (RUT 18.654.321-1).',
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_b,
            medicamento=med_losartan,
            defaults={
                'cantidad_prescrita': 30,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido cada 24 horas por vía oral en la mañana',
                'dias_tratamiento': 30,
            },
        )

        rec_demo_c, _ = Receta.objects.get_or_create(
            numero_receta='REC-DEMO-003',
            defaults={
                'paciente': pac_demo_3,
                'medico': medicos_creados[0],
                'tipo': Receta.TipoReceta.RETENIDA,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Trastorno de ansiedad generalizada en control APS (Psicotrópico D.S. 405)',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=30),
                'autorizada_qf': False,
                'observaciones': 'Receta retenida sin visación previa del Q.F. Requiere autorización del Químico Farmacéutico y registro foliado ISP.',
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_c,
            medicamento=med_clonazepam,
            defaults={
                'cantidad_prescrita': 30,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido por la noche antes de dormir',
                'dias_tratamiento': 30,
            },
        )

        rec_demo_d, _ = Receta.objects.get_or_create(
            numero_receta='REC-DEMO-004',
            defaults={
                'paciente': pac_demo_4,
                'medico': medicos_creados[2],
                'tipo': Receta.TipoReceta.SIMPLE,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'EPOC estable en seguimiento ambulatorio (GES-38) — Receta fuera de vigencia',
                'fecha_emision': hoy - timedelta(days=40),
                'fecha_vencimiento': hoy - timedelta(days=10),
                'observaciones': 'Caso trampa: receta vencida hace 10 días para verificar bloqueo automático de vigencia.',
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_d,
            medicamento=med_salbutamol,
            defaults={
                'cantidad_prescrita': 2,
                'cantidad_dispensada': 0,
                'posologia': '2 inhalaciones cada 8 horas según necesidad respiratoria',
                'dias_tratamiento': 30,
            },
        )

        rec_demo_e, _ = Receta.objects.get_or_create(
            numero_receta='REC-DEMO-005',
            defaults={
                'paciente': pac_demo_5,
                'medico': medicos_creados[0],
                'tipo': Receta.TipoReceta.CRONICA,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Diabetes Mellitus Tipo 2 (GES-02) e Hipertensión Arterial en control crónico',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=30),
                'observaciones': 'Receta crónica multimedicamento (2 fármacos) lista para dispensar con descuento de cuota GES-02.',
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_e,
            medicamento=med_metformina,
            defaults={
                'cantidad_prescrita': 60,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido cada 12 horas con las comidas',
                'dias_tratamiento': 30,
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_e,
            medicamento=med_losartan,
            defaults={
                'cantidad_prescrita': 30,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido al día en la mañana',
                'dias_tratamiento': 30,
            },
        )

        rec_demo_f, _ = Receta.objects.get_or_create(
            numero_receta='REC-DEMO-006',
            defaults={
                'paciente': pac_demo_6,
                'medico': medicos_creados[2],
                'tipo': Receta.TipoReceta.CRONICA,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Diabetes Mellitus Tipo 2 (GES-02) — Control de cuota anual 12/12 agotada',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=30),
                'observaciones': 'Paciente con las 12/12 cuotas anuales de Metformina GES-02 completas; útil para demostrar control y renovación de periodo.',
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_f,
            medicamento=med_metformina,
            defaults={
                'cantidad_prescrita': 60,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido cada 12 horas con desayuno y cena',
                'dias_tratamiento': 30,
            },
        )

        rec_demo_g, _ = Receta.objects.get_or_create(
            numero_receta='REC-DEMO-007',
            defaults={
                'paciente': pac_demo_7,
                'medico': medicos_creados[1],
                'tipo': Receta.TipoReceta.SIMPLE,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Cuadro viral respiratorio alto y lavados nasales en atención APS',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=15),
                'observaciones': 'Receta simple de 2 ítems lista para entrega rápida en ventanilla (con tercero autorizado registrado).',
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_g,
            medicamento=med_paracetamol,
            defaults={
                'cantidad_prescrita': 16,
                'cantidad_dispensada': 0,
                'posologia': '1 comprimido cada 8 horas por 5 días en caso de fiebre o malestar',
                'dias_tratamiento': 5,
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_g,
            medicamento=ins_suero,
            defaults={
                'cantidad_prescrita': 2,
                'cantidad_dispensada': 0,
                'posologia': 'Uso tópico / lavados nasales según indicación clínica',
                'dias_tratamiento': 7,
            },
        )

        rec_demo_h, _ = Receta.objects.get_or_create(
            numero_receta='REC-DEMO-008',
            defaults={
                'paciente': pac_demo_8,
                'medico': medicos_creados[2],
                'tipo': Receta.TipoReceta.CHEQUE,
                'estado': Receta.EstadoReceta.PENDIENTE,
                'diagnostico': 'Dolor crónico oncológico en programa de cuidados paliativos APS (Estupefaciente D.S. 404)',
                'fecha_emision': hoy,
                'fecha_vencimiento': hoy + timedelta(days=30),
                'autorizada_qf': False,
                'observaciones': 'Receta Cheque de estupefaciente pendiente de autorización Q.F. (PIN + firma manuscrita y asiento foliado ISP).',
            },
        )
        DetalleReceta.objects.get_or_create(
            receta=rec_demo_h,
            medicamento=med_morfina,
            defaults={
                'cantidad_prescrita': 6,
                'cantidad_dispensada': 0,
                'posologia': '1 ampolla subcutánea según pauta de cuidados paliativos',
                'dias_tratamiento': 10,
            },
        )

        consigna_demo_integral = (
            "Evaluación Integral CESFAM — Complete las 5 tareas en orden:\n"
            "1. Dispensación estándar, multimedicamento y crónica GES: Entregue Paracetamol (Valentina Muñoz) o la receta multimedicamento de Carmen Sepúlveda (GES-02) bajo FEFO; dispense Losartán GES-01 (Héctor Riquelme) con Tercero Autorizado (Javiera Riquelme, 18.654.321-1) y revise el control de cuota 12/12 agotada de Patricio Navarro.\n"
            "2. Controlados ISP (D.S. 404 y 405): Verifique el bloqueo de Clonazepam (Diego Fuentes) y Morfina (Luis Cáceres) como Técnico; luego autorice y dispense como Químico Farmacéutico (PIN + firma) comprobando el asiento automático en el Libro Foliado.\n"
            "3. Control de vigencia (Caso Trampa): Verifique el rechazo automático de la receta vencida de Salbutamol (Rosa Contreras, PRAIS · GES-38).\n"
            "4. Abastecimiento CENABAST y FEFO/Cuarentena: Atienda el quiebre de stock de Salbutamol (Técnico propone → Q.F. aprueba → Técnico recepciona en Bodega) y ejecute la baja a cuarentena del lote vencido en Vitrina con Q.F.\n"
            "5. Carros Clínicos: Reponga por FEFO las 2 ampollas de Adrenalina consumidas en el Carro de Paro (Precinto Roto) y registre el nuevo número de precinto."
        )

        desc_demo_integral = (
            'Escenario integral punta a punta con 8 pacientes dedicados (Simple, Crónico GES-01 con Tercero, '
            'Multimedicamento GES-02, Cuota GES 12/12 agotada, Agudo multimedicamento, Psicotrópico D.S. 405, '
            'Estupefaciente D.S. 404 y PRAIS GES-38 con receta vencida), 8 recetas y 3 incidencias automáticas '
            '(quiebre Salbutamol, lote crítico FEFO + vencido en vitrina y consumo en Carro de Paro).'
        )

        esc_demo, creado_demo = EscenarioSimulacion.objects.get_or_create(
            nombre='Demo Integral — Evaluación Total CESFAM',
            defaults={
                'descripcion': desc_demo_integral,
                'modalidad': EscenarioSimulacion.Modalidad.INCIDENCIAS,
                'consignas_personalizadas': consigna_demo_integral,
                'mostrar_consigna_a_estudiantes': True,
                'simular_quiebre': True,
                'medicamento_quiebre': med_salbutamol,
                'simular_alerta_fefo': True,
                'simular_consumo_carro': True,
                'activo': False,
                'creado_por': admin_seed,
            },
        )
        if not creado_demo:
            esc_demo.descripcion = desc_demo_integral
            esc_demo.modalidad = EscenarioSimulacion.Modalidad.INCIDENCIAS
            esc_demo.consignas_personalizadas = consigna_demo_integral
            esc_demo.mostrar_consigna_a_estudiantes = True
            esc_demo.simular_quiebre = True
            esc_demo.medicamento_quiebre = med_salbutamol
            esc_demo.simular_alerta_fefo = True
            esc_demo.simular_consumo_carro = True
            esc_demo.save(update_fields=[
                'descripcion',
                'modalidad',
                'consignas_personalizadas',
                'mostrar_consigna_a_estudiantes',
                'simular_quiebre',
                'medicamento_quiebre',
                'simular_alerta_fefo',
                'simular_consumo_carro',
            ])
        esc_demo.pacientes.set([
            pac_demo_1, pac_demo_2, pac_demo_3, pac_demo_4,
            pac_demo_5, pac_demo_6, pac_demo_7, pac_demo_8,
        ])
        esc_demo.recetas.set([
            rec_demo_a, rec_demo_b, rec_demo_c, rec_demo_d,
            rec_demo_e, rec_demo_f, rec_demo_g, rec_demo_h,
        ])

        # ----------------------------------------------------
        # 12C. ESCENARIO DEDICADO PARA DEFENSA EN VIVO (GUION 8 MINUTOS 50/50)
        # ----------------------------------------------------
        self.stdout.write("12C. Configurando escenario 'Defensa Comisión — Guion 8 Minutos CESFAM'...")
        med_doc_0 = medicos_creados[0]
        med_doc_1 = medicos_creados[1] if len(medicos_creados) > 1 else med_doc_0
        med_doc_2 = medicos_creados[2] if len(medicos_creados) > 2 else med_doc_0

        def _upsert_receta_def(num, pac, medico, tipo, diag, items_spec):
            rec, creado_r = Receta.objects.get_or_create(
                numero_receta=num,
                defaults={
                    'paciente': pac,
                    'medico': medico,
                    'tipo': tipo,
                    'estado': Receta.EstadoReceta.PENDIENTE,
                    'diagnostico': diag,
                    'fecha_emision': hoy,
                    'fecha_vencimiento': hoy + timedelta(days=30),
                },
            )
            if not creado_r and limpiar_defensa:
                rec.estado = Receta.EstadoReceta.PENDIENTE
                rec.autorizada_qf = False
                rec.qf_autorizador = None
                rec.firma_qf = ''
                rec.fecha_emision = hoy
                rec.fecha_vencimiento = hoy + timedelta(days=30)
                rec.save(update_fields=['estado', 'autorizada_qf', 'qf_autorizador', 'firma_qf', 'fecha_emision', 'fecha_vencimiento'])
            for med_i, cant_i, pos_i, dias_i in items_spec:
                det, _ = DetalleReceta.objects.get_or_create(
                    receta=rec,
                    medicamento=med_i,
                    defaults={
                        'cantidad_prescrita': cant_i,
                        'cantidad_dispensada': 0,
                        'posologia': pos_i,
                        'dias_tratamiento': dias_i,
                    },
                )
                if limpiar_defensa and det.cantidad_dispensada != 0:
                    det.cantidad_dispensada = 0
                    det.save(update_fields=['cantidad_dispensada'])
            return rec

        rec_def_1 = _upsert_receta_def(
            'REC-DEF-001', pac_demo_2, med_doc_0, Receta.TipoReceta.CRONICA,
            'Hipertensión Arterial Primaria GES-01 (Retiro con Tercero Autorizado)',
            [(med_losartan, 30, '1 comprimido cada 24 horas en la mañana (30 días)', 30)],
        )
        rec_def_2 = _upsert_receta_def(
            'REC-DEF-002', pac_marcela, med_doc_1, Receta.TipoReceta.CRONICA,
            'Hipotiroidismo Primario GES-76 — Control semestral APS',
            [(meds_ampliados['MED-MET-003'], 30, '1 comprimido 50 mcg en ayunas 30 min antes del desayuno', 30)],
        )
        rec_def_3 = _upsert_receta_def(
            'REC-DEF-003', pac_roberto, med_doc_2, Receta.TipoReceta.CRONICA,
            'Asma Bronquial Moderada GES-61 — Terapia inhalatoria continua',
            [(meds_ampliados['MED-RESP-002'], 1, '2 inhalaciones cada 12 horas con aerocámara (30 días)', 30)],
        )
        rec_def_4 = _upsert_receta_def(
            'REC-DEF-004', pac_camila, med_doc_1, Receta.TipoReceta.CRONICA,
            'Episodio Depresivo Moderado GES-34 — Tratamiento ambulatorio APS',
            [(meds_ampliados['MED-SM-001'], 30, '1 comprimido 50 mg al día después del desayuno', 30)],
        )
        rec_def_5 = _upsert_receta_def(
            'REC-DEF-005', pac_jorge, med_doc_0, Receta.TipoReceta.RETENIDA,
            'Trastorno de Ansiedad y Dolor Artrosis GES-41 — Psicotrópico D.S. 405',
            [(med_clonazepam, 30, '1/2 comprimido en la noche según indicación médica', 30)],
        )
        rec_def_6 = _upsert_receta_def(
            'REC-DEF-006', pac_elena, med_doc_2, Receta.TipoReceta.CHEQUE,
            'Alivio del Dolor y Cuidados Paliativos GES-08 (PRAIS) — Estupefaciente D.S. 404',
            [(med_morfina, 5, '1 ampolla subcutánea SOS dolor severo bajo control paliativo', 15)],
        )
        rec_def_7 = _upsert_receta_def(
            'REC-DEF-007', pac_manuel, med_doc_0, Receta.TipoReceta.CRONICA,
            'Prevención Secundaria IAM GES-05 + HTA GES-01 — Polifarmacia CV',
            [
                (meds_ampliados['MED-CARD-005'], 30, '1 comprimido 100 mg al día después del almuerzo', 30),
                (meds_ampliados['MED-CARD-004'], 30, '1 comprimido 20 mg en la noche', 30),
            ],
        )
        rec_def_8 = _upsert_receta_def(
            'REC-DEF-008', pac_teresa, med_doc_1, Receta.TipoReceta.SIMPLE,
            'Neumonía Adquirida en la Comunidad GES-20 (Adulto Mayor ≥65 años)',
            [(meds_ampliados['MED-ATB-001'], 21, '1 cápsula 500 mg cada 8 horas por 7 días', 7)],
        )

        consigna_defensa = (
            "Guion Oficial Defensa 8 Minutos (50/50):\n"
            "• Egon (Admin + Técnico): Dashboard, Usuarios/Excel, Escenarios, 4 Reportes → Pacientes GES (16 crónicos / 10 patologías GES) y Dispensación estándar (REC-DEF-001 Héctor Riquelme o REC-DEF-002 Marcela Gutiérrez).\n"
            "• Renato (Bodega + Q.F. + Clínico + Admin): Arsenal (31 fármacos), Inventario FEFO + Traspaso Bodega→Vitrina, CENABAST 3 etapas (quiebre Salbutamol), Controlado ISP (REC-DEF-005 Clonazepam o REC-DEF-006 Morfina) + Libro Foliado, 4 Carros Clínicos (Carro de Paro 11 ítems sellado -> consumo -> reposición FEFO) y cierre en Auditoría Inmutable (Admin)."
        )
        desc_defensa = (
            'Escenario limpio y listo para la defensa en vivo (8 min): 16 pacientes crónicos GES cubriendo las 10 patologías '
            'MINSAL (HTA, DM2, EPOC, Asma, Hipotiroidismo, Depresión, Artrosis, Cuidados Paliativos, IAM y Neumonía ≥65), '
            '8 recetas frescas (estándar + D.S. 404/405), quiebre de Salbutamol, semáforo FEFO y 4 Carros Clínicos sellados.'
        )

        esc_defensa, creado_def = EscenarioSimulacion.objects.get_or_create(
            nombre='Defensa Comisión — Guion 8 Minutos CESFAM',
            defaults={
                'descripcion': desc_defensa,
                'modalidad': EscenarioSimulacion.Modalidad.INCIDENCIAS,
                'consignas_personalizadas': consigna_defensa,
                'mostrar_consigna_a_estudiantes': False,
                'simular_quiebre': True,
                'medicamento_quiebre': med_salbutamol,
                'simular_alerta_fefo': True,
                'simular_consumo_carro': False,
                'activo': False,
                'creado_por': admin_seed,
            },
        )
        if not creado_def:
            esc_defensa.descripcion = desc_defensa
            esc_defensa.modalidad = EscenarioSimulacion.Modalidad.INCIDENCIAS
            esc_defensa.consignas_personalizadas = consigna_defensa
            esc_defensa.mostrar_consigna_a_estudiantes = False
            esc_defensa.simular_quiebre = True
            esc_defensa.medicamento_quiebre = med_salbutamol
            esc_defensa.simular_alerta_fefo = True
            esc_defensa.simular_consumo_carro = False
            esc_defensa.save(update_fields=[
                'descripcion', 'modalidad', 'consignas_personalizadas', 'mostrar_consigna_a_estudiantes',
                'simular_quiebre', 'medicamento_quiebre', 'simular_alerta_fefo', 'simular_consumo_carro',
            ])
        esc_defensa.pacientes.set([
            pac_demo_2, pac_marcela, pac_roberto, pac_camila,
            pac_jorge, pac_elena, pac_claudio, pac_manuel,
            pac_francisca, pac_teresa, pac_andres, pac_demo_4,
            pacientes_creados[0], pacientes_creados[1], pacientes_creados[2], pacientes_creados[4],
        ])
        esc_defensa.recetas.set([
            rec_def_1, rec_def_2, rec_def_3, rec_def_4,
            rec_def_5, rec_def_6, rec_def_7, rec_def_8,
        ])

        if limpiar_defensa:
            self.stdout.write("12D. Ejecutando limpieza pre-defensa (--limpiar-defensa)...")
            # 1) Eliminar borradores/anuladas CENABAST sueltos de pruebas anteriores
            borradores_elim, _ = OrdenAbastecimiento.objects.filter(
                estado__in=[OrdenAbastecimiento.EstadoOrden.PENDIENTE, OrdenAbastecimiento.EstadoOrden.ANULADA]
            ).delete()
            # 2) Limpiar carros clínicos de prueba/duplicados fuera de los 4 canónicos y sellar los 4 canónicos al día
            nombres_carros_canonicos = [
                carro_paro.nombre,
                carro_paro_ped.nombre,
                carro_unidosis.nombre,
                carro_unidosis_era.nombre,
            ]
            carros_extra_qs = CarroClinico.objects.exclude(nombre__in=nombres_carros_canonicos)
            carros_extra_ids = list(carros_extra_qs.values_list('id', flat=True))
            carros_elim = 0
            if carros_extra_ids:
                ConsumoCarroClinico.objects.filter(carro_id__in=carros_extra_ids).delete()
                ReposicionCarro.objects.filter(carro_id__in=carros_extra_ids).delete()
                carros_elim, _ = carros_extra_qs.delete()
            for carro_can, prec_nuevo in [
                (carro_paro, 'PREC-2026-DEF-01'),
                (carro_paro_ped, 'PREC-2026-PARO-02'),
                (carro_unidosis, 'PREC-2026-UNI-02'),
                (carro_unidosis_era, ''),
            ]:
                for item_cp in carro_can.plantilla_items.all():
                    if item_cp.cantidad_actual != item_cp.cantidad_requerida:
                        item_cp.cantidad_actual = item_cp.cantidad_requerida
                        item_cp.save(update_fields=['cantidad_actual'])
                carro_can.estado = CarroClinico.EstadoCarro.COMPLETO
                carro_can.numero_precinto = prec_nuevo
                carro_can.fecha_ultimo_precinto = datetime.now(timezone.utc) if prec_nuevo else None
                carro_can.activo = True
                carro_can.save(update_fields=['estado', 'numero_precinto', 'fecha_ultimo_precinto', 'activo'])
            # 3) Refrescar fechas de vencimiento de lotes normales (evitando lotes expirados por pruebas viejas,
            #    preservando lotes trampa intencionales de FEFO: LOS-2026-A1, LOS-2026-B2, SIM-FEFO-* y SIM-VENC-*)
            lotes_trampa = {'LOS-2026-A1', 'LOS-2026-B2'}
            for lote_chk in Lote.objects.filter(activo=True, en_cuarentena=False):
                if lote_chk.numero_lote in lotes_trampa or lote_chk.numero_lote.startswith(('SIM-FEFO-', 'SIM-VENC-')):
                    continue
                if lote_chk.fecha_vencimiento <= hoy + timedelta(days=35):
                    lote_chk.fecha_vencimiento = hoy + timedelta(days=240)
                    lote_chk.save(update_fields=['fecha_vencimiento'])
            # 4) Revertir dispensaciones previas de las recetas REC-DEF-* si ya se ensayaron y renovar fechas a HOY
            def_ids = [r.pk for r in [rec_def_1, rec_def_2, rec_def_3, rec_def_4, rec_def_5, rec_def_6, rec_def_7, rec_def_8]]
            CuotaGES.objects.filter(dispensacion__receta_id__in=def_ids).delete()
            LibroControlados.objects.filter(receta_id__in=def_ids).delete()
            Dispensacion.objects.filter(receta_id__in=def_ids).delete()
            # 5) Activar escenario de Defensa y disparar sus incidencias limpias (quiebre Salbutamol + FEFO 12d/vencido)
            EscenarioSimulacion.objects.exclude(pk=esc_defensa.pk).update(activo=False)
            esc_defensa.activo = True
            esc_defensa.save(update_fields=['activo'])
            incidencias_def = esc_defensa.aplicar_incidencias(admin_seed)
            esc_defensa.marcar_actualizado()
            self.stdout.write(self.style.SUCCESS(
                f"  [DEFENSA OK] Escenario '{esc_defensa.nombre}' activo (16 pacientes GES / 8 recetas), "
                f"4 Carros sellados ({carros_elim} carro(s) extra eliminados), {borradores_elim} borrador(es) CENABAST limpiados, "
                f"incidencias: {incidencias_def}"
            ))

        self.stdout.write(self.style.SUCCESS("\n[EXITO] Base de datos relacional (PostgreSQL) y documental (MongoDB) pobladas correctamente."))
