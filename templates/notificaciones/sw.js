{% load static %}// Service worker de ZeraGest: recibe las notificaciones push y las muestra
// en la bandeja del sistema aunque la app esté cerrada. No guarda caché.

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (evento) => evento.waitUntil(self.clients.claim()));

// El sistema no deja elegir el tono, pero sí cómo vibra: así se distinguen en el
// celular con la app cerrada (los mismos grupos que el sonido de la campana).
const VIBRACION = {
  nuevo: [200, 100, 200, 100, 200],       // tres toques: entró un pedido
  estado: [150],                          // un toque: el pedido avanzó
  atencion: [500, 150, 500, 150, 500],    // tres largos: necesita a una persona
};

self.addEventListener("push", (evento) => {
  let datos = {};
  try {
    datos = evento.data ? evento.data.json() : {};
  } catch (_) {
    datos = { cuerpo: evento.data ? evento.data.text() : "" };
  }
  evento.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((ventanas) => {
      // Con ZeraGest abierto y a la vista, suena la campana de la página (un sonido
      // por tipo): el aviso del sistema va en silencio para no sumar el tono de siempre.
      const aLaVista = ventanas.some(
        (v) => v.url.startsWith(self.location.origin) && v.visibilityState === "visible"
      );
      const opciones = {
        body: datos.cuerpo || "",
        icon: "{% static 'img/iconos/icono-192.png' %}",
        badge: "{% static 'img/iconos/favicon-32.png' %}",
        tag: datos.tag,
        renotify: Boolean(datos.tag) && !aLaVista,
        silent: aLaVista,
        data: { url: datos.url || "/" },
      };
      // `silent` y `vibrate` juntos son un error del navegador: solo uno de los dos.
      if (!aLaVista) opciones.vibrate = VIBRACION[datos.sonido] || VIBRACION.atencion;
      return self.registration.showNotification(datos.titulo || "ZeraGest", opciones);
    })
  );
});

// Al tocar la notificación: si ZeraGest ya está abierta, la trae al frente y
// navega al destino; si no, la abre.
self.addEventListener("notificationclick", (evento) => {
  evento.notification.close();
  const url = new URL(evento.notification.data.url || "/", self.location.origin).href;
  evento.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((ventanas) => {
      for (const v of ventanas) {
        if (v.url.startsWith(self.location.origin) && "focus" in v) {
          return v.navigate(url).then((w) => (w || v).focus());
        }
      }
      return self.clients.openWindow(url);
    })
  );
});
