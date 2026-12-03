// ZeraGest — JS de cliente. Progresivo: la app funciona sin este archivo.

const LS_SIDEBAR = "zg:sidebar-colapsado";

// ------------------------------------------------------------------ //
//  Drawer lateral (móvil) + colapsar (escritorio)
// ------------------------------------------------------------------ //
function initSidebar() {
  const app = document.querySelector(".app");
  if (!app) return;

  const boton = document.querySelector("[data-drawer-toggle]");
  const overlay = document.querySelector("[data-drawer-overlay]");
  const mqCajon = window.matchMedia("(max-width: 1024px)");

  // Estado recordado del modo colapsado (solo aplica en escritorio vía CSS)
  try {
    if (localStorage.getItem(LS_SIDEBAR) === "1") app.classList.add("sidebar-colapsado");
  } catch (_) {}
  if (!mqCajon.matches && app.classList.contains("sidebar-colapsado")) {
    boton?.setAttribute("aria-expanded", "false");
  } else if (!mqCajon.matches) {
    boton?.setAttribute("aria-expanded", "true");
  }

  const cerrarCajon = () => {
    if (!app.classList.contains("drawer-abierto")) return;
    app.classList.remove("drawer-abierto");
    boton?.setAttribute("aria-expanded", "false");
  };

  boton?.addEventListener("click", () => {
    if (mqCajon.matches) {
      // Tablet / móvil: abre o cierra el cajón
      const abierto = app.classList.toggle("drawer-abierto");
      boton.setAttribute("aria-expanded", String(abierto));
      if (abierto) app.querySelector(".sidebar a, .sidebar button")?.focus();
    } else {
      // Escritorio: contrae o expande el menú (se recuerda)
      const colapsado = app.classList.toggle("sidebar-colapsado");
      boton.setAttribute("aria-expanded", String(!colapsado));
      try { localStorage.setItem(LS_SIDEBAR, colapsado ? "1" : "0"); } catch (_) {}
    }
  });

  overlay?.addEventListener("click", () => { cerrarCajon(); boton?.focus(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && app.classList.contains("drawer-abierto")) {
      cerrarCajon();
      boton?.focus();
    }
  });

  // Al pasar de cajón a escritorio (o al revés), cierra el cajón abierto
  mqCajon.addEventListener("change", cerrarCajon);
}

// ------------------------------------------------------------------ //
//  Toasts (mensajes de Django)
// ------------------------------------------------------------------ //
function initToasts() {
  document.querySelectorAll(".toast").forEach((toast) => {
    const cerrar = () => {
      toast.classList.add("saliendo");
      toast.addEventListener("transitionend", (e) => {
        if (e.target === toast) toast.remove();
      });
    };
    toast.querySelector("[data-toast-cerrar]")?.addEventListener("click", cerrar);
    if (!toast.classList.contains("toast--error")) setTimeout(cerrar, 5000);
  });
}

// ------------------------------------------------------------------ //
//  Confirmaciones con <dialog>
//  Disparador con [data-confirmar="#idDialogo"]; opcionalmente
//  [data-form-action] y [data-nombre] rellenan el diálogo compartido.
// ------------------------------------------------------------------ //
function initConfirmaciones() {
  document.querySelectorAll("[data-confirmar]").forEach((disparador) => {
    const dialogo = document.querySelector(disparador.dataset.confirmar);
    if (!dialogo) return;
    disparador.addEventListener("click", (e) => {
      e.preventDefault();
      const form = dialogo.querySelector("[data-confirm-form]");
      if (form && disparador.dataset.formAction) form.setAttribute("action", disparador.dataset.formAction);
      const hueco = dialogo.querySelector("[data-confirm-nombre]");
      if (hueco && disparador.dataset.nombre) hueco.textContent = disparador.dataset.nombre;
      dialogo.showModal();
    });
  });
  document.querySelectorAll("dialog.modal [data-cancelar]").forEach((btn) => {
    btn.addEventListener("click", () => btn.closest("dialog").close());
  });
}

// ------------------------------------------------------------------ //
//  Envío automático (interruptores de disponibilidad, etc.)
// ------------------------------------------------------------------ //
function initAutosubmit() {
  document.querySelectorAll("[data-autosubmit]").forEach((el) => {
    el.addEventListener("change", () => {
      const form = el.closest("form");
      if (!form) return;
      // Enviar primero: un control deshabilitado no viaja en el formulario,
      // así que si lo bloqueáramos antes se perdería su valor (el filtro).
      if (typeof form.requestSubmit === "function") {
        form.requestSubmit();
      } else {
        form.submit();
      }
      // Ya con el envío en marcha, bloquear para evitar un segundo cambio
      // mientras carga la página.
      el.disabled = true;
    });
  });
}

// ------------------------------------------------------------------ //
//  Horas opcionales: el campo nativo es difícil de vaciar, sobre todo en
//  el celular. «Quitar» lo borra y desmarca los días que dependen de él.
// ------------------------------------------------------------------ //
function initQuitarHora() {
  document.querySelectorAll("[data-quitar-hora]").forEach((boton) => {
    const campo = document.querySelector(boton.dataset.quitarHora);
    if (!campo) return;
    const casillas = boton.dataset.quitarCasillas
      ? document.querySelectorAll(boton.dataset.quitarCasillas)
      : [];
    const actualizar = () => { boton.hidden = !campo.value; };
    campo.addEventListener("input", actualizar);
    boton.addEventListener("click", () => {
      campo.value = "";
      casillas.forEach((c) => { c.checked = false; });
      actualizar();
      campo.focus();
    });
    actualizar();
  });
}

// ------------------------------------------------------------------ //
//  Formularios: evita doble envío y muestra estado de carga
// ------------------------------------------------------------------ //
function initFormularios() {
  document.querySelectorAll("form[data-una-vez]").forEach((form) => {
    form.addEventListener("submit", (e) => {
      const btn = e.submitter || form.querySelector('button[type="submit"], button:not([type])');
      if (!btn) return;
      // Un botón deshabilitado no se envía: si lleva name/value (ej. «accion»),
      // se copia a un campo oculto para que el servidor sepa qué se pidió.
      if (btn.name) {
        const oculto = document.createElement("input");
        oculto.type = "hidden";
        oculto.name = btn.name;
        oculto.value = btn.value;
        form.appendChild(oculto);
      }
      btn.classList.add("is-cargando");
      btn.disabled = true;
    });
  });
}

// ------------------------------------------------------------------ //
//  Campana de notificaciones — panel desplegable
//  Sin JS la campana es un enlace a /notificaciones/.
// ------------------------------------------------------------------ //
function initNotificaciones() {
  const disparador = document.querySelector("[data-campana]");
  const panel = document.querySelector("[data-campana-panel]");
  if (!disparador || !panel) return;

  // Sin JS: el atributo hidden mantiene el panel oculto y la campana es un
  // enlace a /notificaciones/. Con JS: la visibilidad —y su animación de
  // entrada/salida— las controla la clase .is-abierto (ver components.css).
  panel.hidden = false;

  const estaAbierto = () => panel.classList.contains("is-abierto");
  const cerrar = () => {
    panel.classList.remove("is-abierto");
    disparador.setAttribute("aria-expanded", "false");
  };
  const abrir = () => {
    panel.classList.add("is-abierto");
    disparador.setAttribute("aria-expanded", "true");
  };

  disparador.addEventListener("click", (e) => {
    e.preventDefault();
    estaAbierto() ? cerrar() : abrir();
  });
  document.addEventListener("click", (e) => {
    if (estaAbierto() && !panel.contains(e.target) && !disparador.contains(e.target)) cerrar();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && estaAbierto()) { cerrar(); disparador.focus(); }
  });
}

// ------------------------------------------------------------------ //
//  Notificaciones en vivo — sin recargar la página
//  Cada 10 s pregunta al servidor si hay notificaciones nuevas (id mayor
//  que la última conocida). Si llegan: sube el contador de la campana, las
//  agrega al panel, muestra un aviso y suena según el tipo (Web Audio, sin
//  archivo). Con la pestaña en segundo plano, también una notificación del
//  sistema si se dio permiso. El sonido se activa/silencia por equipo.
// ------------------------------------------------------------------ //
const LS_SONIDO = "zg:notif-sonido";
const INTERVALO_NOTIF = 10000;
const MAX_EN_PANEL = 8;
const SILENCIO_COCINA_MS = 20000;

// ---- Tres sonidos, para saber de oído qué llegó ----------------------
// Cada nota: [frecuencia Hz, inicio s, duración s, forma de onda, volumen].
// El grupo lo manda el servidor (`sonido_de` en apps/notificaciones/services.py).
const SONIDOS = {
  // Pedido nuevo: tres notas que suben (ta-da), alegre y fácil de reconocer.
  nuevo: [[523, 0, 0.22, "triangle", 0.4], [659, 0.15, 0.22, "triangle", 0.4], [784, 0.3, 0.5, "triangle", 0.45]],
  // El pedido avanzó o cambió: un solo «tic» suave.
  estado: [[988, 0, 0.18, "sine", 0.3]],
  // Necesita a una persona (pagos, asesor, comprobantes): doble pitido, dos veces.
  atencion: [
    [1319, 0, 0.11, "square", 0.12], [1319, 0.16, 0.11, "square", 0.12],
    [1319, 0.48, 0.11, "square", 0.12], [1319, 0.64, 0.11, "square", 0.12],
  ],
};
// Si llegan varias a la vez suena solo la más importante.
const PRIORIDAD_SONIDO = ["atencion", "nuevo", "estado"];
let audioZg = null;

// Los navegadores solo dejan sonar audio después de un gesto de la persona:
// el contexto se crea/reanuda en el primer clic o tecla.
function desbloquearAudio() {
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx) return null;
  audioZg = audioZg || new Ctx();
  if (audioZg.state === "suspended") audioZg.resume().catch(() => {});
  return audioZg;
}

function programarSonido(tipo) {
  const notas = SONIDOS[tipo] || SONIDOS.atencion;
  const t = audioZg.currentTime;
  notas.forEach(([frecuencia, inicio, duracion, onda, volumen]) => {
    const osc = audioZg.createOscillator();
    const vol = audioZg.createGain();
    osc.type = onda;
    osc.frequency.value = frecuencia;
    vol.gain.setValueAtTime(0.0001, t + inicio);
    vol.gain.exponentialRampToValueAtTime(volumen, t + inicio + 0.02);
    vol.gain.exponentialRampToValueAtTime(0.0001, t + inicio + duracion);
    osc.connect(vol).connect(audioZg.destination);
    osc.start(t + inicio);
    osc.stop(t + inicio + duracion + 0.05);
  });
}

// Suena solo si el audio ya está desbloqueado (avisos que llegan solos).
function sonarSiSePuede(tipo) {
  if (audioZg && audioZg.state === "running") programarSonido(tipo);
}

// Suena tras un clic (botones de prueba): reanuda el audio si hace falta.
function sonarAhora(tipo) {
  const ctx = desbloquearAudio();
  if (!ctx) return;
  if (ctx.state === "running") programarSonido(tipo);
  else ctx.resume().then(() => programarSonido(tipo)).catch(() => {});
}

function sonidoPrioritario(notificaciones) {
  const grupos = notificaciones.map((n) => n.sonido);
  return PRIORIDAD_SONIDO.find((g) => grupos.includes(g)) || "atencion";
}

// Notificaciones → «Sonidos»: escuchar cada uno para aprender a diferenciarlos.
function initProbarSonidos() {
  document.querySelectorAll("[data-probar-sonido]").forEach((boton) => {
    boton.addEventListener("click", () => sonarAhora(boton.dataset.probarSonido));
  });
}

function initNotificacionesEnVivo() {
  const raiz = document.querySelector("[data-notif-vivo]");
  if (!raiz || !window.fetch) return;
  const url = raiz.dataset.notifUrl;
  let ultimo = parseInt(raiz.dataset.notifUltimo, 10) || 0;
  const campana = raiz.querySelector("[data-campana]");
  const lista = raiz.querySelector(".campana-panel__lista");
  const botonSonido = raiz.querySelector("[data-notif-sonido]");
  const tituloBase = document.title;

  // ---- Sonido -------------------------------------------------------
  const leerSonido = () => { try { return localStorage.getItem(LS_SONIDO) !== "0"; } catch { return true; } };
  let sonidoActivo = leerSonido();

  ["pointerdown", "keydown"].forEach((ev) =>
    document.addEventListener(ev, desbloquearAudio, { once: true, capture: true })
  );

  const sonar = (tipo) => { if (sonidoActivo) sonarSiSePuede(tipo); };

  // Al recargar, el navegador no deja sonar nada hasta que alguien toque la
  // pantalla: sin este aviso solo se oía el tono del sistema (el de siempre).
  const avisoActivar = () => {
    const ctx = desbloquearAudio();
    if (!sonidoActivo || !ctx || ctx.state === "running") return;
    const aviso = document.createElement("button");
    aviso.type = "button";
    aviso.className = "aviso-sonido";
    aviso.textContent = "🔔 Toca la pantalla para activar los sonidos";
    document.body.appendChild(aviso);
    const quitar = () => aviso.remove();
    ctx.addEventListener("statechange", () => { if (ctx.state === "running") quitar(); });
    aviso.addEventListener("click", () => { sonarAhora("estado"); quitar(); });
  };
  avisoActivar();

  const pintarBotonSonido = () => {
    if (!botonSonido) return;
    botonSonido.setAttribute("aria-pressed", String(sonidoActivo));
    botonSonido.classList.toggle("is-silenciado", !sonidoActivo);
  };
  if (botonSonido) {
    botonSonido.hidden = false;
    pintarBotonSonido();
    botonSonido.addEventListener("click", (e) => {
      e.stopPropagation(); // no cerrar el panel
      sonidoActivo = !sonidoActivo;
      try { localStorage.setItem(LS_SONIDO, sonidoActivo ? "1" : "0"); } catch { /* sin almacenamiento */ }
      pintarBotonSonido();
      desbloquearAudio();
      if (sonidoActivo) {
        sonarAhora("nuevo"); // prueba: así la persona sabe que quedó con sonido
        if ("Notification" in window && Notification.permission === "default") {
          Notification.requestPermission().catch(() => {});
        }
      }
    });
  }

  // ---- Pintar en la página -----------------------------------------
  const actualizarConteo = (n) => {
    if (campana) {
      let punto = campana.querySelector(".campana__punto");
      if (n > 0) {
        if (!punto) {
          punto = document.createElement("span");
          punto.className = "campana__punto";
          campana.appendChild(punto);
        }
        punto.textContent = n;
      } else {
        punto?.remove();
      }
      campana.setAttribute("aria-label", n > 0 ? `Notificaciones (${n} sin leer)` : "Notificaciones");
    }
    document.title = n > 0 ? `(${n}) ${tituloBase}` : tituloBase;
  };

  const agregarAlPanel = (notif) => {
    if (!lista) return;
    lista.querySelector(".campana-panel__vacio")?.remove();
    const li = document.createElement("li");
    li.className = "notif notif--no-leida notif--nueva";
    const a = document.createElement("a");
    a.href = notif.url;
    const msg = document.createElement("span");
    msg.className = "notif__msg";
    msg.textContent = notif.mensaje;
    const meta = document.createElement("span");
    meta.className = "notif__meta";
    meta.textContent = notif.meta;
    a.append(msg, meta);
    li.appendChild(a);
    lista.prepend(li);
    while (lista.children.length > MAX_EN_PANEL) lista.lastElementChild.remove();
  };

  const mostrarAviso = (notif) => {
    let caja = document.querySelector(".toasts");
    if (!caja) {
      caja = document.createElement("div");
      caja.className = "toasts";
      caja.setAttribute("aria-live", "polite");
      document.body.appendChild(caja);
    }
    const toast = document.createElement("div");
    toast.className = "toast toast--notif";
    toast.setAttribute("role", "status");
    const texto = document.createElement("a");
    texto.className = "toast__texto";
    texto.href = notif.url;
    texto.textContent = notif.mensaje;
    const cerrarBtn = document.createElement("button");
    cerrarBtn.type = "button";
    cerrarBtn.className = "toast__cerrar";
    cerrarBtn.setAttribute("aria-label", "Cerrar aviso");
    cerrarBtn.innerHTML = "&times;";
    toast.append(texto, cerrarBtn);
    caja.appendChild(toast);

    const cerrar = () => {
      toast.classList.add("saliendo");
      toast.addEventListener("transitionend", (e) => { if (e.target === toast) toast.remove(); });
    };
    cerrarBtn.addEventListener("click", cerrar);
    setTimeout(cerrar, 8000);
  };

  const avisoDelSistema = (notif) => {
    if (!document.hidden || !("Notification" in window) || Notification.permission !== "granted") return;
    try {
      // Misma etiqueta que el push: si también llega, se ve uno solo. Si la página
      // ya sonó con su tono, el del sistema va en silencio.
      const conTono = sonidoActivo && audioZg && audioZg.state === "running";
      const n = new Notification("ZeraGest", {
        body: notif.mensaje, tag: `notificacion-${notif.id}`, silent: Boolean(conTono),
      });
      n.onclick = () => { window.focus(); window.location = notif.url; };
    } catch { /* algunos navegadores móviles no permiten el constructor */ }
  };

  // ---- Consulta periódica -------------------------------------------
  const enCocina = !!document.querySelector("[data-cocina]");
  let ultimoSonido = 0;

  const pedir = () =>
    fetch(`${url}?desde=${ultimo}`, { headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
      .then((r) => {
        const json = r.ok && (r.headers.get("content-type") || "").includes("application/json");
        if (!json) throw new Error("sin sesión o error " + r.status);
        return r.json();
      })
      .then((datos) => {
        actualizarConteo(datos.no_leidas);
        const nuevas = datos.nuevas.filter((notif) => notif.id > ultimo);
        if (!nuevas.length) return;
        nuevas.forEach((notif) => {
          ultimo = Math.max(ultimo, notif.id);
          agregarAlPanel(notif);
        });
        // En la pantalla de cocina los pedidos ya se ven en el tablero: sin
        // avisos emergentes (taparían las comandas) y como máximo un «ding»
        // cada 20 s, para que la hora pico no sea un timbre continuo.
        if (enCocina) {
          if (Date.now() - ultimoSonido >= SILENCIO_COCINA_MS) { sonar(sonidoPrioritario(nuevas)); ultimoSonido = Date.now(); }
          return;
        }
        // Varios a la vez: un solo sonido, y avisos solo de los 3 más nuevos.
        nuevas.slice(-3).forEach((notif) => { mostrarAviso(notif); avisoDelSistema(notif); });
        sonar(sonidoPrioritario(nuevas));
      });

  let fallos = 0;
  const ciclo = () => {
    pedir()
      .then(() => { fallos = 0; })
      .catch(() => { fallos += 1; })
      .finally(() => {
        // Si falla seguido (sesión cerrada, servidor caído), pregunta más despacio.
        if (fallos < 30) setTimeout(ciclo, INTERVALO_NOTIF * Math.min(fallos + 1, 6));
      });
  };
  setTimeout(ciclo, INTERVALO_NOTIF);

  // Al volver a la pestaña, pregunta de inmediato (el navegador frena los
  // temporizadores de las pestañas ocultas).
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) pedir().catch(() => {});
  });
}

// ------------------------------------------------------------------ //
//  Pedidos — lista maestro-detalle
//  Al pulsar una fila (o el ojo) se carga el panel del pedido por fetch.
//  En escritorio es un panel lateral fijo; en tablet/móvil, una hoja
//  emergente. Sin JS, el ojo es un enlace a la página completa.
// ------------------------------------------------------------------ //
function initPanelPedidos() {
  const maestro = document.querySelector(".pedidos-maestro");
  if (!maestro) return;
  const host = maestro.querySelector("[data-panel-host]");
  if (!host) return;

  const placeholderVacio = host.innerHTML;
  const mqMovil = window.matchMedia("(max-width: 1399px)");
  let filaActiva = null;

  const limpiarActiva = () => {
    if (filaActiva) filaActiva.classList.remove("is-activa");
    filaActiva = null;
  };

  const cerrar = () => {
    host.classList.remove("is-abierto");
    limpiarActiva();
    host.innerHTML = mqMovil.matches ? "" : placeholderVacio;
  };

  const enlazarPanel = () => {
    host.querySelector("[data-panel-cerrar]")?.addEventListener("click", (e) => {
      e.preventDefault();
      cerrar();
    });
    initFormularios(); // re-vincula data-una-vez en el formulario inyectado
    host.querySelector(".panel-ped")?.focus?.();
  };

  const abrir = (fila) => {
    const url = fila.dataset.pedidoUrl;
    const plano = url.replace(/[?&]panel=1/, "");
    host.setAttribute("aria-busy", "true");
    host.classList.add("is-abierto");
    fetch(url, { headers: { "X-Requested-With": "fetch" } })
      .then((r) => {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.text();
      })
      .then((html) => {
        host.innerHTML = html;
        host.removeAttribute("aria-busy");
        limpiarActiva();
        filaActiva = fila;
        fila.classList.add("is-activa");
        enlazarPanel();
      })
      .catch(() => {
        window.location = plano; // sin red: cae a la página completa
      });
  };

  maestro.querySelectorAll("[data-pedido-fila]").forEach((fila) => {
    fila.addEventListener("click", (e) => {
      if (e.target.closest("[data-pedido-accion]")) return; // «A cuenta» se envía sin abrir el panel
      const enlace = e.target.closest("a");
      if (enlace && !enlace.hasAttribute("data-pedido-abrir")) return; // enlace normal (cliente)
      e.preventDefault();
      abrir(fila);
    });
  });

  host.addEventListener("click", (e) => {
    if (e.target === host && mqMovil.matches) cerrar();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && host.classList.contains("is-abierto")) cerrar();
  });
  mqMovil.addEventListener("change", () => {
    if (!host.classList.contains("is-abierto")) host.innerHTML = placeholderVacio;
  });

  // ?sel=<id> → abre ese pedido al cargar (p. ej. tras avanzar el estado)
  const sel = document.querySelector("[data-abrir-sel]")?.dataset.abrirSel;
  if (sel) {
    const fila = maestro.querySelector('[data-pedido-fila][data-pedido-id="' + sel + '"]');
    if (fila) {
      abrir(fila);
      fila.scrollIntoView({ block: "nearest" });
    }
  }
}

// ------------------------------------------------------------------ //
//  WhatsApp — panel estilo WhatsApp Web
//  En escritorio, al pulsar una conversación se carga el hilo por fetch
//  (sin recargar). En móvil son enlaces normales (una columna a la vez) y el
//  hilo se abre a pantalla completa, como la app de WhatsApp.
//  Un refresco suave cada 15 s trae los mensajes nuevos del hilo abierto;
//  solo baja al final si ya estabas abajo (no te saca de lo que lees).
//  Sin JS: todo funciona con navegación de páginas.
// ------------------------------------------------------------------ //
function initPanelWhatsapp() {
  const wa = document.querySelector("[data-wa-panel]");
  if (!wa) return;
  const host = wa.querySelector("[data-wa-host]");
  if (!host) return;

  const mqMovil = window.matchMedia("(max-width: 860px)");
  let filaActiva = wa.querySelector(".wa__conv.is-activa");
  let urlActiva = null;

  const alFondo = () => {
    const sc = host.querySelector("[data-wa-scroll]");
    if (sc) sc.scrollTop = sc.scrollHeight;
  };

  // La caja de escribir crece con el texto (hasta el máximo del CSS)
  const autoAltura = () => {
    const ta = host.querySelector(".wa-conv__redactar textarea");
    if (!ta) return;
    const ajustar = () => { ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px"; };
    ta.addEventListener("input", ajustar);
  };

  const pintar = (html, esRefresco) => {
    const sc = host.querySelector("[data-wa-scroll]");
    const estabaAbajo = !sc || sc.scrollHeight - sc.scrollTop - sc.clientHeight < 80;
    const posicion = sc ? sc.scrollTop : 0;
    host.innerHTML = html;
    host.removeAttribute("aria-busy");
    initFormularios();
    autoAltura();
    if (!esRefresco || estabaAbajo) {
      alFondo();
    } else {
      const nuevo = host.querySelector("[data-wa-scroll]");
      if (nuevo) nuevo.scrollTop = posicion;
    }
  };

  const cargar = (url, fila) => {
    urlActiva = url;
    host.setAttribute("aria-busy", "true");
    fetch(url, { headers: { "X-Requested-With": "fetch" } })
      .then((r) => { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
      .then((html) => {
        pintar(html);
        wa.classList.add("wa--con-seleccion");
        if (filaActiva) filaActiva.classList.remove("is-activa");
        if (fila) { fila.classList.add("is-activa"); filaActiva = fila; }
      })
      .catch(() => { window.location = url.replace(/[?&]panel=1/, ""); });
  };

  wa.querySelectorAll("[data-wa-conv]").forEach((a) => {
    a.addEventListener("click", (e) => {
      if (mqMovil.matches) return; // móvil: navegación normal a la página del hilo
      e.preventDefault();
      cargar(a.dataset.waUrl, a);
    });
  });

  // Conversación ya abierta en la carga inicial: engancha el refresco
  if (filaActiva) urlActiva = filaActiva.dataset.waUrl;
  if (host.querySelector("[data-wa-thread]")) {
    alFondo();
    autoAltura();
  }

  setInterval(() => {
    if (!urlActiva || document.hidden) return;
    // No refresques mientras la persona está escribiendo la respuesta
    if (document.activeElement && document.activeElement.closest(".wa-conv__redactar")) return;
    // …ni si dejó un borrador sin enviar (se perdería al repintar)
    if (host.querySelector(".wa-conv__redactar textarea")?.value.trim()) return;
    fetch(urlActiva, { headers: { "X-Requested-With": "fetch" } })
      .then((r) => (r.ok ? r.text() : null))
      .then((html) => { if (html) pintar(html, true); })
      .catch(() => {});
  }, 15000);
}

// ------------------------------------------------------------------ //
//  WhatsApp — pantalla "Menú de hoy": filas de especiales + copiar
//  Sin JS: las filas que vienen del servidor funcionan igual; el botón
//  Copiar cae a seleccionar el texto.
// ------------------------------------------------------------------ //
function initMenuDia() {
  const form = document.querySelector("[data-menu-dia]");
  const cont = form && form.querySelector("[data-especiales]");
  if (cont) {
    form.querySelector("[data-especial-agregar]")?.addEventListener("click", () => {
      const fila = cont.querySelector(".especial-fila");
      if (!fila) return;
      const nueva = fila.cloneNode(true);
      nueva.querySelectorAll("input").forEach((i) => (i.value = ""));
      cont.appendChild(nueva);
      nueva.querySelector("input")?.focus();
    });
    cont.addEventListener("click", (e) => {
      const quitar = e.target.closest("[data-especial-quitar]");
      if (!quitar) return;
      const filas = cont.querySelectorAll(".especial-fila");
      const fila = quitar.closest(".especial-fila");
      if (filas.length > 1) fila.remove();
      else fila.querySelectorAll("input").forEach((i) => (i.value = ""));
    });
  }

  const btn = document.querySelector("[data-copiar-menu]");
  const pre = document.querySelector("[data-menu-texto]");
  if (btn && pre) {
    btn.addEventListener("click", async () => {
      const texto = pre.textContent;
      try {
        await navigator.clipboard.writeText(texto);
        const antes = btn.textContent;
        btn.textContent = "¡Copiado!";
        setTimeout(() => { btn.textContent = antes; }, 1500);
      } catch (_) {
        const rango = document.createRange();
        rango.selectNodeContents(pre);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(rango);
      }
    });
  }
}

// ------------------------------------------------------------------ //
//  WhatsApp — productos de una franja: resaltar filas cambiadas, contar
//  y avisar antes de salir sin guardar; buscar y contar al añadir varios.
//  Sin JS todo se guarda igual.
// ------------------------------------------------------------------ //
function initItemsFranja() {
  let pendientes = false;
  document.querySelectorAll("[data-items-tabla]").forEach((form) => {
    const aviso = form.querySelector("[data-items-cambios]");
    const valor = (c) => (c.type === "checkbox" ? String(c.checked) : c.value);
    const original = new Map();
    form.querySelectorAll("input:not([type=hidden]), select").forEach((c) => original.set(c, valor(c)));
    form.addEventListener("input", () => {
      let n = 0;
      form.querySelectorAll("tbody tr").forEach((fila) => {
        const cambiada = [...fila.querySelectorAll("input:not([type=hidden]), select")]
          .some((c) => valor(c) !== original.get(c));
        fila.classList.toggle("fila--cambiada", cambiada);
        if (cambiada) n += 1;
      });
      form.dataset.pendiente = n ? "1" : "";
      pendientes = !!document.querySelector("[data-items-tabla][data-pendiente='1']");
      if (aviso) aviso.textContent = n ? `${n} fila(s) con cambios sin guardar` : "Sin cambios";
    });
    form.addEventListener("click", (e) => {
      const quitar = e.target.closest("[data-quitar]");
      if (quitar && !window.confirm(quitar.dataset.quitar)) e.preventDefault();
    });
    form.addEventListener("submit", () => { pendientes = false; });
  });
  window.addEventListener("beforeunload", (e) => {
    if (pendientes) e.preventDefault();
  });

  document.querySelectorAll("[data-agregar-productos]").forEach((form) => {
    const buscar = form.querySelector("[data-agregar-buscar]");
    const cuenta = form.querySelector("[data-agregar-cuenta]");
    buscar?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") e.preventDefault(); // Enter busca, no envía el formulario
    });
    buscar?.addEventListener("input", () => {
      const q = buscar.value.trim().toLowerCase();
      form.querySelectorAll(".agregar-productos__grupo").forEach((g) => {
        let visibles = 0;
        g.querySelectorAll("[data-nombre]").forEach((chip) => {
          const ok = !q || chip.dataset.nombre.includes(q);
          chip.hidden = !ok;
          if (ok) visibles += 1;
        });
        g.hidden = visibles === 0;
        if (q && visibles) g.open = true;
      });
    });
    form.addEventListener("change", () => {
      const n = form.querySelectorAll("input[name=productos]:checked").length;
      if (cuenta) cuenta.textContent = n ? `${n} marcado(s)` : "Marca los que quieras añadir.";
    });
  });
}

// ------------------------------------------------------------------ //
//  Saldos desde Excel: total de los clientes marcados, al instante.
// ------------------------------------------------------------------ //
function initSumaMarcados() {
  document.querySelectorAll("[data-suma-marcados]").forEach((form) => {
    const total = form.querySelector("[data-suma-total]");
    const cuantos = form.querySelector("[data-suma-n]");
    const pesos = new Intl.NumberFormat("es-CO", { style: "currency", currency: "COP", maximumFractionDigits: 0 });
    form.addEventListener("change", () => {
      const marcados = [...form.querySelectorAll("input[data-saldo]:checked")];
      const suma = marcados.reduce((s, c) => s + Number(c.dataset.saldo || 0), 0);
      if (total) total.textContent = pesos.format(suma);
      if (cuantos) cuantos.textContent = marcados.length;
    });
  });
}

// ------------------------------------------------------------------ //
//  Preferencias — vista previa del tema al instante
//  Sin JS, el tema se aplica al guardar el formulario (recarga).
// ------------------------------------------------------------------ //
function initPreferencias() {
  const form = document.querySelector("[data-pref-form]");
  if (!form) return;

  const temaOriginal = document.documentElement.dataset.tema;

  form.querySelectorAll("[data-tema-opcion]").forEach((opcion) => {
    const radio = opcion.querySelector('input[type="radio"]');
    radio?.addEventListener("change", () => {
      document.documentElement.dataset.tema = opcion.dataset.temaOpcion;
      form.querySelectorAll("[data-tema-opcion]").forEach((o) =>
        o.classList.toggle("pref-tema--activo", o === opcion)
      );
    });
  });

  // Si abandona la página sin guardar, se restablece el tema real al volver.
  window.addEventListener("pagehide", () => {
    document.documentElement.dataset.tema = temaOriginal;
  });
}

// ------------------------------------------------------------------ //
//  Checklist en vivo de requisitos de contraseña
//  Marca cada requisito (largo, no solo números, coinciden) al escribir,
//  sin esperar a enviar el formulario. Ver partials/_password_checklist.html.
// ------------------------------------------------------------------ //
function initPasswordChecklists() {
  document.querySelectorAll("[data-password-checklist]").forEach((lista) => {
    const uno = document.getElementById(lista.dataset.objUno);
    const dos = lista.dataset.objDos ? document.getElementById(lista.dataset.objDos) : null;
    const minimo = parseInt(lista.dataset.min, 10) || 8;
    if (!uno) return;

    const marcar = (regla, ok, error) => {
      const li = lista.querySelector('[data-regla="' + regla + '"]');
      if (!li) return;
      li.classList.toggle("es-ok", !!ok);
      li.classList.toggle("es-error", !!error);
    };

    const evaluar = () => {
      const v1 = uno.value;
      marcar("longitud", v1.length >= minimo);
      marcar("numerica", v1.length > 0 && !/^\d+$/.test(v1));
      if (dos) {
        const v2 = dos.value;
        const coincide = v2.length > 0 && v1 === v2;
        marcar("coincide", coincide, v2.length > 0 && !coincide);
      }
    };

    uno.addEventListener("input", evaluar);
    dos?.addEventListener("input", evaluar);
    evaluar();
  });
}

// ------------------------------------------------------------------ //
//  Pantalla de cocina — se actualiza sola
//  Cada 15 s pide el tablero (?parcial=1). Solo lo repinta si cambió su
//  `data-firma` (pedidos, estados o minutos), para no parpadear ni robar el
//  toque a quien está por presionar un botón. Las comandas que no estaban
//  antes entran resaltadas. «Pantalla completa» oculta el resto de la app y
//  pide que la pantalla no se apague (Wake Lock) mientras se usa.
// ------------------------------------------------------------------ //
const INTERVALO_COCINA = 15000;
// Tras un toque en la cocina se espera esto antes de repintar el tablero.
const PAUSA_TRAS_TOQUE_MS = 3000;
// Por debajo de este ancho (tablet y celular) la cocina pasa a modo paginado.
const MQ_COCINA_PAGINADA = "(max-width: 1199px)";
// Alto mínimo de una comanda: cabecera + cliente + 1-2 productos + botón
// (si trae más, se recorta y aparece «Ver pedido completo»).
const ALTO_MIN_COMANDA = 200;
// Ancho mínimo de una comanda; debe coincidir con minmax(250px, 1fr) del CSS.
const ANCHO_MIN_COMANDA = 250;
const SS_COCINA_TAB = "zg:cocina-tab";

// Modo paginado (tablet/celular), como los KDS de Toast o StoreHub: un estado
// a la vez (pestañas) y una cuadrícula que llena el alto de la pantalla,
// repartida en páginas que se pasan con ‹ › o deslizando el dedo. Así no hay
// scroll. Si un pedido no cabe en su tarjeta, «Ver pedido completo» lo abre
// en un diálogo con su botón de avanzar.
function crearPaginadoCocina(raiz, host) {
  const mq = window.matchMedia(MQ_COCINA_PAGINADA);
  const pager = raiz.querySelector("[data-cocina-pager]");
  const pagTexto = raiz.querySelector("[data-cocina-pag-texto]");
  const [btnAnt, btnSig] = pager ? pager.querySelectorAll("[data-cocina-pag]") : [];
  const dialogo = raiz.querySelector("[data-cocina-detalle]");
  const dialogoCuerpo = raiz.querySelector("[data-cocina-detalle-cuerpo]");
  let tab = null;
  try { tab = sessionStorage.getItem(SS_COCINA_TAB); } catch { /* sin almacenamiento */ }
  let pagina = 0;
  let paginas = 1;

  const tablero = () => host.querySelector("[data-cocina-tablero]");
  const lista = () => host.querySelector(`[data-cocina-col="${tab}"] [data-cocina-lista]`);
  const cuenta = (boton) => parseInt(boton.querySelector(".cocina-tab__n")?.textContent, 10) || 0;

  const elegirTab = (estado, { reiniciarPagina = true } = {}) => {
    const t = tablero();
    if (!t) return;
    const tabs = [...t.querySelectorAll("[data-cocina-tab]")];
    if (!tabs.length) return;
    if (!tabs.some((b) => b.dataset.cocinaTab === estado)) {
      estado = (tabs.find((b) => cuenta(b) > 0) || tabs[0]).dataset.cocinaTab;
    }
    if (estado !== tab) {
      tab = estado;
      try { sessionStorage.setItem(SS_COCINA_TAB, tab); } catch { /* sin almacenamiento */ }
      if (reiniciarPagina) pagina = 0;
    }
    tabs.forEach((b) => {
      const sel = b.dataset.cocinaTab === tab;
      b.setAttribute("aria-selected", String(sel));
      b.tabIndex = sel ? 0 : -1;
      b.classList.toggle("tiene-pedidos", cuenta(b) > 0);
      if (sel) b.classList.remove("is-nueva");
    });
    t.querySelectorAll("[data-cocina-col]").forEach((s) => s.classList.toggle("is-activa", s.dataset.cocinaCol === tab));
  };

  const paginar = () => {
    const l = lista();
    if (!l) return;
    const comandas = [...l.querySelectorAll(".comanda")];
    // Alto disponible: desde donde empieza la lista hasta el fondo de la
    // ventana, dejando lugar al paginador.
    // Lo que va debajo de la lista: paginador + separación + relleno inferior
    // de la página (cambia según el ancho; por eso se mide).
    // En pantalla completa el relleno de abajo es el de la propia cocina.
    const contenedor = document.fullscreenElement === raiz ? raiz : raiz.closest(".main");
    const reservaPager = (pager ? 48 : 0)
      + (parseFloat(getComputedStyle(raiz).rowGap) || 0)
      + (contenedor ? parseFloat(getComputedStyle(contenedor).paddingBottom) || 0 : 0)
      + 8;
    const disponible = Math.max(ALTO_MIN_COMANDA, window.innerHeight - l.getBoundingClientRect().top - reservaPager);
    const estilo = getComputedStyle(l);
    const gap = parseFloat(estilo.rowGap) || 0;
    // Columnas según el ancho, con la misma regla del CSS (minmax(250px, 1fr)).
    // No se lee grid-template-columns: en modo flujo la lista no es grid y el
    // navegador devuelve el valor escrito («repeat(auto-fill, …)»), no el real.
    const gapCol = parseFloat(estilo.columnGap) || gap;
    const columnas = Math.max(1, Math.floor((l.clientWidth + gapCol) / (ANCHO_MIN_COMANDA + gapCol)));
    l.style.height = `${disponible}px`;
    // Una sola columna (celular): cada comanda con su alto natural y en cada
    // página entran las que quepan. Varias columnas (tablet): cuadrícula de
    // alto fijo, más fácil de recorrer con la vista.
    const enFlujo = columnas === 1;
    l.classList.toggle("is-flujo", enFlujo);
    let grupos;
    if (enFlujo) {
      l.style.removeProperty("--cocina-filas");
      comandas.forEach((c) => { c.hidden = false; });
      grupos = [];
      let actual = [];
      let usado = 0;
      comandas.forEach((c, i) => {
        const alto = Math.min(c.offsetHeight, disponible);
        if (actual.length && usado + gap + alto > disponible) {
          grupos.push(actual);
          actual = [];
          usado = 0;
        }
        usado += (actual.length ? gap : 0) + alto;
        actual.push(i);
      });
      if (actual.length) grupos.push(actual);
    } else {
      const filas = Math.max(1, Math.floor((disponible + gap) / (ALTO_MIN_COMANDA + gap)));
      l.style.setProperty("--cocina-filas", filas);
      const porPagina = filas * columnas;
      grupos = [];
      for (let i = 0; i < comandas.length; i += porPagina) {
        grupos.push(comandas.slice(i, i + porPagina).map((_, j) => i + j));
      }
    }
    paginas = Math.max(1, grupos.length);
    pagina = Math.min(pagina, paginas - 1);
    const visibles = new Set(grupos[pagina] || []);
    comandas.forEach((c, i) => { c.hidden = !visibles.has(i); });
    if (pager) {
      pager.hidden = paginas <= 1;
      pagTexto.textContent = `${pagina + 1} / ${paginas}`;
      btnAnt.disabled = pagina === 0;
      btnSig.disabled = pagina >= paginas - 1;
    }
    // Las que no caben en su tarjeta muestran «Ver pedido completo».
    comandas.forEach((c) => {
      const cuerpo = c.querySelector("[data-comanda-cuerpo]");
      c.classList.toggle("is-recortada", !c.hidden && !!cuerpo && cuerpo.scrollHeight > cuerpo.clientHeight + 2);
    });
  };

  const limpiar = () => {
    host.querySelectorAll(".comanda[hidden]").forEach((c) => { c.hidden = false; });
    host.querySelectorAll("[data-cocina-lista]").forEach((l) => { l.style.height = ""; });
    host.querySelectorAll(".comanda.is-recortada").forEach((c) => c.classList.remove("is-recortada"));
    if (pager) pager.hidden = true;
  };

  const aplicar = () => {
    const activo = mq.matches;
    raiz.classList.toggle("cocina--paginada", activo);
    if (!activo) { limpiar(); return; }
    elegirTab(tab, { reiniciarPagina: false });
    paginar();
  };

  const irA = (delta) => {
    const destino = Math.min(Math.max(pagina + delta, 0), paginas - 1);
    if (destino === pagina) return;
    pagina = destino;
    paginar();
  };

  // Si llega un pedido a una pestaña que no se está viendo, esa pestaña parpadea.
  const marcarNuevas = (ids) => {
    if (!mq.matches) return;
    ids.forEach((id) => {
      const col = host.querySelector(`[data-pedido-id="${id}"]`)?.closest("[data-cocina-col]");
      if (col && col.dataset.cocinaCol !== tab) {
        host.querySelector(`[data-cocina-tab="${col.dataset.cocinaCol}"]`)?.classList.add("is-nueva");
      }
    });
  };

  // Eventos delegados: el tablero se reemplaza en cada actualización.
  host.addEventListener("click", (e) => {
    const boton = e.target.closest("[data-cocina-tab]");
    if (boton) { elegirTab(boton.dataset.cocinaTab); paginar(); return; }
    const verTodo = e.target.closest("[data-comanda-ver-todo]");
    if (verTodo && dialogo && dialogo.showModal) {
      const copia = verTodo.closest(".comanda").cloneNode(true);
      copia.hidden = false;
      copia.classList.remove("is-recortada", "comanda--nueva");
      dialogoCuerpo.replaceChildren(copia);
      initFormularios();
      dialogo.showModal();
    }
  });
  host.addEventListener("keydown", (e) => {
    const boton = e.target.closest("[data-cocina-tab]");
    if (!boton || !["ArrowLeft", "ArrowRight"].includes(e.key)) return;
    const tabs = [...host.querySelectorAll("[data-cocina-tab]")];
    const i = tabs.indexOf(boton) + (e.key === "ArrowRight" ? 1 : -1);
    const siguiente = tabs[(i + tabs.length) % tabs.length];
    elegirTab(siguiente.dataset.cocinaTab);
    paginar();
    siguiente.focus();
  });
  let toqueX = null;
  let toqueY = null;
  host.addEventListener("touchstart", (e) => {
    if (!mq.matches || !e.target.closest("[data-cocina-lista]")) return;
    toqueX = e.touches[0].clientX;
    toqueY = e.touches[0].clientY;
  }, { passive: true });
  host.addEventListener("touchend", (e) => {
    if (toqueX === null) return;
    const dx = e.changedTouches[0].clientX - toqueX;
    const dy = e.changedTouches[0].clientY - toqueY;
    toqueX = null;
    if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.5) irA(dx < 0 ? 1 : -1);
  }, { passive: true });
  btnAnt?.addEventListener("click", () => irA(-1));
  btnSig?.addEventListener("click", () => irA(1));
  dialogo?.querySelector("[data-cocina-detalle-cerrar]")?.addEventListener("click", () => dialogo.close());

  let pendiente = false;
  const reaplicar = () => {
    if (pendiente) return;
    pendiente = true;
    requestAnimationFrame(() => { pendiente = false; aplicar(); });
  };
  window.addEventListener("resize", reaplicar);
  mq.addEventListener?.("change", reaplicar);

  return { aplicar: reaplicar, marcarNuevas };
}

function initCocina() {
  const raiz = document.querySelector("[data-cocina]");
  if (!raiz || !window.fetch) return;
  const host = raiz.querySelector("[data-cocina-host]");
  const estado = raiz.querySelector("[data-cocina-estado]");
  const entregados = raiz.querySelector("[data-cocina-entregados]");
  const url = raiz.dataset.cocinaUrl;
  const textoVivo = estado ? estado.textContent : "";
  const paginado = crearPaginadoCocina(raiz, host);
  paginado.aplicar();
  window.addEventListener("load", paginado.aplicar); // con las fuentes ya cargadas

  const tablero = () => host.querySelector("[data-cocina-tablero]");
  const ids = () => new Set([...host.querySelectorAll("[data-pedido-id]")].map((el) => el.dataset.pedidoId));

  const marcarConexion = (ok) => {
    if (!estado) return;
    estado.classList.toggle("is-sin-conexion", !ok);
    estado.textContent = ok ? textoVivo : estado.dataset.textoSinConexion;
  };

  // Hora pico: si alguien acaba de tocar la pantalla (o tiene una comanda
  // abierta en grande), se espera para repintar; así las comandas no se
  // corren justo cuando el dedo va a un botón.
  let ultimoToque = 0;
  let reintento = null;
  raiz.addEventListener("pointerdown", () => { ultimoToque = Date.now(); }, { capture: true });
  const ocupado = () =>
    Date.now() - ultimoToque < PAUSA_TRAS_TOQUE_MS || !!raiz.querySelector("[data-cocina-detalle][open]");

  const refrescar = async () => {
    if (document.hidden) return;
    if (ocupado()) {
      if (!reintento) reintento = setTimeout(() => { reintento = null; refrescar(); }, PAUSA_TRAS_TOQUE_MS);
      return;
    }
    try {
      // Se manda la firma del tablero actual: si nada cambió, el servidor
      // responde 204 sin contenido y no se descarga el tablero otra vez.
      const firma = encodeURIComponent(tablero()?.dataset.firma || "");
      const r = await fetch(`${url}&firma=${firma}`, { headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" });
      // Sesión vencida (redirige al login) o error: no tocar lo que se ve.
      if (!r.ok || r.redirected) { marcarConexion(false); return; }
      if (r.status === 204) { marcarConexion(true); return; }
      const html = await r.text();
      marcarConexion(true);
      const tmp = document.createElement("div");
      tmp.innerHTML = html;
      const nuevo = tmp.querySelector("[data-cocina-tablero]");
      if (!nuevo) return;
      if (entregados) entregados.textContent = nuevo.dataset.entregados;
      if (tablero() && nuevo.dataset.firma === tablero().dataset.firma) return;
      if (ocupado()) { refrescar(); return; } // tocaron mientras llegaba la respuesta
      const antes = ids();
      host.replaceChildren(nuevo);
      const nuevas = [];
      nuevo.querySelectorAll("[data-pedido-id]").forEach((el) => {
        if (!antes.has(el.dataset.pedidoId)) {
          el.classList.add("comanda--nueva");
          nuevas.push(el.dataset.pedidoId);
        }
      });
      initFormularios(); // re-vincula data-una-vez en los botones nuevos
      paginado.aplicar();
      paginado.marcarNuevas(nuevas);
    } catch {
      marcarConexion(false);
    }
  };
  setInterval(refrescar, INTERVALO_COCINA);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refrescar(); });

  // ---- Pantalla completa + pantalla siempre encendida --------------------
  const boton = raiz.querySelector("[data-cocina-pantalla]");
  const textoBoton = raiz.querySelector("[data-cocina-pantalla-texto]");
  if (!boton || !raiz.requestFullscreen) return;
  boton.hidden = false;
  let candado = null;
  const textoEntrar = textoBoton ? textoBoton.textContent : "";
  boton.setAttribute("aria-label", textoEntrar);
  boton.addEventListener("click", () => {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else raiz.requestFullscreen().catch(() => {});
  });
  document.addEventListener("fullscreenchange", async () => {
    const dentro = document.fullscreenElement === raiz;
    if (textoBoton) textoBoton.textContent = dentro ? boton.dataset.textoSalir : textoEntrar;
    boton.setAttribute("aria-label", dentro ? boton.dataset.textoSalir : textoEntrar);
    paginado.aplicar(); // con más alto caben más comandas por página
    try {
      if (dentro && "wakeLock" in navigator) candado = await navigator.wakeLock.request("screen");
      else if (candado) { await candado.release(); candado = null; }
    } catch { /* el navegador no lo permite: no pasa nada */ }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  initSidebar();
  initToasts();
  initConfirmaciones();
  initAutosubmit();
  initQuitarHora();
  initFormularios();
  initNotificaciones();
  initNotificacionesEnVivo();
  initProbarSonidos();
  initPanelPedidos();
  initCocina();
  initPanelWhatsapp();
  initMenuDia();
  initItemsFranja();
  initSumaMarcados();
  initPreferencias();
  initPasswordChecklists();
});
