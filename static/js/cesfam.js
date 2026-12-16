/**
 * CESFAM Farmacia - JavaScript principal
 * Sistema de Gestión y Simulación Asistencial
 * Incluye: Validación RUT (Módulo 11), utilidades de formulario
 */

'use strict';

// ============================================================
// VALIDACIÓN DE RUT CHILENO (Módulo 11) - Client-side
// ============================================================

/**
 * Limpia un RUT eliminando puntos, guiones y espacios.
 * @param {string} rut - RUT a limpiar
 * @returns {string} RUT limpio en mayúsculas
 */
function limpiarRut(rut) {
    return rut.replace(/[.\-\s]/g, '').toUpperCase();
}

/**
 * Calcula el dígito verificador de un RUT chileno usando el Módulo 11.
 * @param {string} cuerpo - Cuerpo numérico del RUT (sin DV)
 * @returns {string} Dígito verificador calculado ('0'-'9' o 'K')
 */
function calcularDigitoVerificador(cuerpo) {
    let suma = 0;
    let multiplicador = 2;
    for (let i = cuerpo.length - 1; i >= 0; i--) {
        suma += parseInt(cuerpo[i]) * multiplicador;
        multiplicador = multiplicador < 7 ? multiplicador + 1 : 2;
    }
    const resto = 11 - (suma % 11);
    if (resto === 11) return '0';
    if (resto === 10) return 'K';
    return String(resto);
}

/**
 * Valida un RUT chileno completo (con dígito verificador).
 * @param {string} rut - RUT a validar (acepta formatos variados)
 * @returns {boolean} true si el RUT es válido
 */
function validarRut(rut) {
    if (!rut) return false;
    const rutLimpio = limpiarRut(rut);
    if (rutLimpio.length < 8) return false;
    
    const cuerpo = rutLimpio.slice(0, -1);
    const dvIngresado = rutLimpio.slice(-1);
    
    if (!/^\d+$/.test(cuerpo)) return false;
    if (cuerpo.length < 7 || cuerpo.length > 8) return false;
    
    const dvCalculado = calcularDigitoVerificador(cuerpo);
    return dvIngresado === dvCalculado;
}

/**
 * Formatea un RUT al formato XX.XXX.XXX-X.
 * @param {string} rut - RUT a formatear
 * @returns {string} RUT formateado
 */
function formatearRut(rut) {
    const rutLimpio = limpiarRut(rut);
    if (rutLimpio.length < 2) return rut;
    
    const cuerpo = rutLimpio.slice(0, -1);
    const dv = rutLimpio.slice(-1);
    
    let formateado = '';
    for (let i = cuerpo.length - 1, j = 0; i >= 0; i--, j++) {
        if (j > 0 && j % 3 === 0) formateado = '.' + formateado;
        formateado = cuerpo[i] + formateado;
    }
    return formateado + '-' + dv;
}

// ============================================================
// VALIDACIÓN DE FORMULARIOS EN TIEMPO REAL
// ============================================================

document.addEventListener('DOMContentLoaded', function() {
    // Auto-validar todos los campos de RUT
    document.querySelectorAll('input[data-validate-rut]').forEach(function(input) {
        input.addEventListener('blur', function() {
            const valor = this.value.trim();
            if (valor) {
                if (validarRut(valor)) {
                    this.classList.remove('is-invalid');
                    this.classList.add('is-valid');
                    this.value = formatearRut(valor);
                    // Limpiar mensaje de error
                    const feedback = this.nextElementSibling;
                    if (feedback && feedback.classList.contains('invalid-feedback')) {
                        feedback.textContent = '';
                    }
                } else {
                    this.classList.remove('is-valid');
                    this.classList.add('is-invalid');
                    let feedback = this.nextElementSibling;
                    if (!feedback || !feedback.classList.contains('invalid-feedback')) {
                        feedback = document.createElement('div');
                        feedback.classList.add('invalid-feedback');
                        this.parentNode.insertBefore(feedback, this.nextSibling);
                    }
                    feedback.textContent = 'El RUT ingresado no es válido. Verifique los dígitos y el guion.';
                }
            }
        });
    });

    // Toggle tercero autorizado
    const checkTercero = document.getElementById('id_retiro_tercero');
    const divTercero = document.getElementById('div-tercero-autorizado');
    if (checkTercero && divTercero) {
        checkTercero.addEventListener('change', function() {
            divTercero.style.display = this.checked ? 'block' : 'none';
            // Hacer campos requeridos
            divTercero.querySelectorAll('input[data-required-if-tercero]').forEach(function(inp) {
                inp.required = checkTercero.checked;
            });
        });
        // Estado inicial
        divTercero.style.display = checkTercero.checked ? 'block' : 'none';
    }

    // Auto-dismiss de alertas después de 5 segundos
    document.querySelectorAll('.alert-dismissible').forEach(function(alert) {
        setTimeout(function() {
            const bsAlert = bootstrap.Alert.getOrCreateInstance(alert);
            bsAlert.close();
        }, 5000);
    });

    // Nota: las confirmaciones [data-confirm] se manejan globalmente mediante el modal #modalConfirmacionGlobal en base.html.

    // Inicializar tooltips de Bootstrap
    const tooltipTriggerList = document.querySelectorAll('[data-bs-toggle="tooltip"]');
    tooltipTriggerList.forEach(function(el) {
        new bootstrap.Tooltip(el);
    });

    // Inicializar paneles de firma manuscrita (HTML5 Canvas: mouse + táctil)
    inicializarPanelesFirma();

    // Garantizar step="1" y comportamiento consistente en todos los inputs numéricos
    function normalizarInputNumerico(inp) {
        if (!inp || inp.type !== 'number') return;
        if (!inp.hasAttribute('step')) inp.setAttribute('step', '1');
        if (!inp.hasAttribute('inputmode')) inp.setAttribute('inputmode', 'numeric');
    }
    document.querySelectorAll('input[type="number"]').forEach(normalizarInputNumerico);
    document.addEventListener('focusin', function(ev) {
        if (ev.target && ev.target.tagName === 'INPUT' && ev.target.type === 'number') {
            normalizarInputNumerico(ev.target);
        }
    });
    document.addEventListener('mousedown', function(ev) {
        if (ev.target && ev.target.tagName === 'INPUT' && ev.target.type === 'number') {
            normalizarInputNumerico(ev.target);
        }
    });
});

// ============================================================
// PANEL DE FIRMA MANUSCRITA (HTML5 CANVAS - MOUSE / TÁCTIL)
// ============================================================
function inicializarPanelesFirma() {
    document.querySelectorAll('[data-firma-pad]').forEach(function(widget) {
        if (widget.dataset.firmaInit === '1') return;
        widget.dataset.firmaInit = '1';

        const canvas = widget.querySelector('[data-firma-pad] .firma-pad-canvas') || widget.querySelector('canvas');
        const hiddenInput = widget.querySelector('[data-firma-input]');
        const clearBtn = widget.querySelector('[data-firma-clear]');
        const placeholder = widget.querySelector('.firma-pad-placeholder');
        const errorEl = widget.querySelector('[data-firma-error]');
        if (!canvas || !hiddenInput) return;

        const ctx = canvas.getContext('2d');
        const targetHeight = parseInt(canvas.getAttribute('height') || '130', 10);
        let dibujando = false;
        let tieneTrazo = false;
        let ultimoPunto = null;

        function configurarTrazo() {
            ctx.strokeStyle = '#1e3a8a';
            ctx.lineWidth = 3.2;
            ctx.lineCap = 'round';
            ctx.lineJoin = 'round';
        }

        function ajustarTamanoCanvas(preservar) {
            const wrap = canvas.parentElement;
            if (!wrap) return;
            const cssWidth = Math.floor(wrap.clientWidth);
            if (cssWidth <= 0) return;

            const prevData = (preservar && tieneTrazo) ? canvas.toDataURL('image/png') : null;
            const dpr = Math.min(window.devicePixelRatio || 1, 2);

            canvas.width = Math.floor(cssWidth * dpr);
            canvas.height = Math.floor(targetHeight * dpr);
            canvas.style.width = cssWidth + 'px';
            canvas.style.height = targetHeight + 'px';

            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            configurarTrazo();

            if (prevData) {
                const img = new Image();
                img.onload = function() {
                    ctx.drawImage(img, 0, 0, cssWidth, targetHeight);
                };
                img.src = prevData;
            }
        }

        function obtenerPosicion(ev) {
            const rect = canvas.getBoundingClientRect();
            return {
                x: ev.clientX - rect.left,
                y: ev.clientY - rect.top
            };
        }

        function exportarFirmaRecortada() {
            const w = canvas.width;
            const h = canvas.height;
            if (!w || !h) return canvas.toDataURL('image/png');
            try {
                const imgData = ctx.getImageData(0, 0, w, h).data;
                let minX = w, minY = h, maxX = -1, maxY = -1;
                for (let y = 0; y < h; y++) {
                    const rowOffset = y * w * 4;
                    for (let x = 0; x < w; x++) {
                        if (imgData[rowOffset + x * 4 + 3] > 10) {
                            if (x < minX) minX = x;
                            if (x > maxX) maxX = x;
                            if (y < minY) minY = y;
                            if (y > maxY) maxY = y;
                        }
                    }
                }
                if (maxX < minX || maxY < minY) {
                    return canvas.toDataURL('image/png');
                }
                const dpr = Math.min(window.devicePixelRatio || 1, 2);
                const pad = Math.round(10 * dpr);
                const sx = Math.max(0, minX - pad);
                const sy = Math.max(0, minY - pad);
                const sw = Math.min(w - sx, (maxX - minX + 1) + pad * 2);
                const sh = Math.min(h - sy, (maxY - minY + 1) + pad * 2);
                const out = document.createElement('canvas');
                out.width = sw;
                out.height = sh;
                const outCtx = out.getContext('2d');
                outCtx.drawImage(canvas, sx, sy, sw, sh, 0, 0, sw, sh);
                return out.toDataURL('image/png');
            } catch (e) {
                return canvas.toDataURL('image/png');
            }
        }

        function guardarFirma() {
            if (!tieneTrazo) {
                hiddenInput.value = '';
                return;
            }
            hiddenInput.value = exportarFirmaRecortada();
        }

        function limpiarFirma() {
            const rect = canvas.getBoundingClientRect();
            ctx.clearRect(0, 0, rect.width || canvas.width, rect.height || canvas.height);
            tieneTrazo = false;
            hiddenInput.value = '';
            if (placeholder) placeholder.classList.remove('d-none');
            if (errorEl) errorEl.classList.add('d-none');
            widget.classList.remove('firma-invalida');
        }

        canvas.addEventListener('pointerdown', function(ev) {
            if (ev.button !== undefined && ev.button !== 0 && ev.pointerType === 'mouse') return;
            ev.preventDefault();
            if (canvas.width === 0 || canvas.clientWidth === 0) ajustarTamanoCanvas(false);
            if (canvas.setPointerCapture) {
                try { canvas.setPointerCapture(ev.pointerId); } catch (e) {}
            }
            dibujando = true;
            ultimoPunto = obtenerPosicion(ev);
            ctx.beginPath();
            ctx.moveTo(ultimoPunto.x, ultimoPunto.y);
            ctx.lineTo(ultimoPunto.x + 0.1, ultimoPunto.y + 0.1);
            ctx.stroke();

            tieneTrazo = true;
            if (placeholder) placeholder.classList.add('d-none');
            if (errorEl) errorEl.classList.add('d-none');
            widget.classList.remove('firma-invalida');
        });

        canvas.addEventListener('pointermove', function(ev) {
            if (!dibujando) return;
            ev.preventDefault();
            const pt = obtenerPosicion(ev);
            if (ultimoPunto) {
                ctx.beginPath();
                ctx.moveTo(ultimoPunto.x, ultimoPunto.y);
                ctx.lineTo(pt.x, pt.y);
                ctx.stroke();
            }
            ultimoPunto = pt;
        });

        function terminarTrazo(ev) {
            if (!dibujando) return;
            dibujando = false;
            ultimoPunto = null;
            guardarFirma();
        }

        canvas.addEventListener('pointerup', terminarTrazo);
        canvas.addEventListener('pointercancel', terminarTrazo);
        canvas.addEventListener('pointerleave', function(ev) {
            if (dibujando && ev.pointerType === 'mouse') terminarTrazo(ev);
        });

        if (clearBtn) {
            clearBtn.addEventListener('click', limpiarFirma);
        }

        const form = widget.closest('form');
        if (form) {
            form.addEventListener('submit', function(ev) {
                guardarFirma();
                if (widget.dataset.firmaRequired === '1' && !tieneTrazo) {
                    ev.preventDefault();
                    if (errorEl) errorEl.classList.remove('d-none');
                    widget.classList.add('firma-invalida');
                    widget.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }
            });
        }

        const modal = widget.closest('.modal');
        if (modal) {
            modal.addEventListener('shown.bs.modal', function() {
                ajustarTamanoCanvas(true);
            });
        }

        window.addEventListener('resize', function() {
            ajustarTamanoCanvas(true);
        });

        ajustarTamanoCanvas(false);
    });
}
document.addEventListener('cesfam:live-filter-updated', inicializarPanelesFirma);

// ============================================================
// FEFO - Helpers para selección de lotes
// ============================================================

/**
 * Resalta visualmente el lote sugerido por FEFO en una tabla.
 * @param {string} tableId - ID de la tabla de lotes
 */
function resaltarLoteFEFO(tableId) {
    const table = document.getElementById(tableId);
    if (!table) return;
    
    const rows = table.querySelectorAll('tbody tr');
    rows.forEach(function(row, index) {
        row.classList.remove('table-success', 'table-danger');
        const vencido = row.dataset.vencido === 'true';
        if (vencido) {
            row.classList.add('table-danger');
        } else if (index === 0) {
            row.classList.add('table-success');
            const badge = row.querySelector('.fefo-badge');
            if (badge) badge.textContent = '✓ FEFO Sugerido';
        }
    });
}

// ============================================================
// DASHBOARD - Inicialización de gráficos Chart.js
// ============================================================

/**
 * Crea un gráfico de dispensaciones por día.
 * @param {string} canvasId - ID del elemento canvas
 * @param {Object} data - Datos del gráfico {labels: [], values: []}
 */
function crearGraficoDispensaciones(canvasId, data) {
    const ctx = document.getElementById(canvasId);
    if (!ctx) return;
    
    new Chart(ctx, {
        type: 'line',
        data: {
            labels: data.labels,
            datasets: [{
                label: 'Recetas Dispensadas',
                data: data.values,
                borderColor: '#005A8D',
                backgroundColor: 'rgba(0, 90, 141, 0.12)',
                fill: true,
                tension: 0.4,
                pointRadius: 4,
                pointBackgroundColor: '#005A8D',
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: {
                legend: { display: false },
            },
            scales: {
                y: { beginAtZero: true, ticks: { stepSize: 1 } }
            }
        }
    });
}

/**
 * Crea un gráfico de stock por categoría.
 * @param {string} canvasId - ID del canvas
 * @param {Object} data - Datos del gráfico
 */
function crearGraficoStock(canvasId, data) {
    const ctx = document.getElementById(canvasId);
    if (!ctx) return;
    
    new Chart(ctx, {
        type: 'doughnut',
        data: {
            labels: data.labels,
            datasets: [{
                data: data.values,
                backgroundColor: [
                    '#005A8D', '#10B981', '#D97706', '#DC2626',
                    '#7C3AED', '#0284C7', '#EA580C', '#0D9488'
                ],
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: {
                legend: {
                    position: 'bottom',
                    labels: {
                        boxWidth: 12,
                        padding: 8,
                        font: { size: 11 }
                    }
                }
            }
        }
    });
}

/**
 * Protección global contra doble envío (doble clic) en formularios POST.
 * Respeta validaciones previas (e.defaultPrevented), confirmaciones globales
 * y paneles de firma manuscrita antes de deshabilitar el botón de envío.
 */
(function inicializarProteccionDobleEnvio() {
    document.addEventListener('submit', function(ev) {
        const form = ev.target;
        if (!form || form.tagName !== 'FORM') return;
        const method = (form.getAttribute('method') || 'get').toLowerCase();
        if (method !== 'post') return;
        if (form.dataset.noDoubleSubmitGuard === '1') return;

        // Si ya está enviándose un POST real, bloquear segundo envío
        if (form.dataset.submitting === '1') {
            ev.preventDefault();
            return;
        }

        // Esperar al microtask posterior para respetar ev.preventDefault() de otros listeners (confirm/firma/AJAX)
        const submitter = ev.submitter || form.querySelector('button[type="submit"], input[type="submit"]');
        queueMicrotask(function() {
            if (ev.defaultPrevented) return;
            form.dataset.submitting = '1';
            if (submitter && !submitter.disabled) {
                submitter.dataset.prevDisabled = '0';
                submitter.disabled = true;
                submitter.setAttribute('aria-busy', 'true');
            }
            // Respaldo de seguridad (ej. descargas o respuesta lenta): liberar tras 8s
            setTimeout(function() {
                delete form.dataset.submitting;
                if (submitter && submitter.dataset.prevDisabled === '0') {
                    submitter.disabled = false;
                    submitter.removeAttribute('aria-busy');
                    delete submitter.dataset.prevDisabled;
                }
            }, 8000);
        });
    });

    // Restaurar botones al volver con el botón Atrás (bfcache)
    window.addEventListener('pageshow', function() {
        document.querySelectorAll('form[data-submitting="1"]').forEach(function(form) {
            delete form.dataset.submitting;
            form.querySelectorAll('[data-prev-disabled="0"]').forEach(function(btn) {
                btn.disabled = false;
                btn.removeAttribute('aria-busy');
                delete btn.dataset.prevDisabled;
            });
        });
    });
})();
