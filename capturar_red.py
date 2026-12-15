"""Captura el tráfico XHR/fetch de Tu Portal mientras se hace una búsqueda de turnos.

Sirve para descubrir qué endpoints usa el portal (y así consultarlos directo, sin
clickear días). NO modifica nada: abre Chrome (CDP), busca, clickea un día y cambia de
mes mientras graba las peticiones de red.

Uso:
    python capturar_red.py
    python capturar_red.py --mes Febrero --anio 2027
    python capturar_red.py --session traumato --cdp-port 9223

Genera `network-capture.json`. Los valores sensibles se enmascaran (tokens, cookies,
emails, números largos), pero REVISÁ el archivo antes de compartirlo: las respuestas
pueden incluir datos personales (nombre, afiliado, etc.).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import threading
import time
from datetime import datetime

import websockets.sync.client as ws_sync

import app_controller as ac

MAX_BODY = 1500
SENSIBLES = ("authorization", "cookie", "token", "auth", "session", "csrf", "xsrf", "api-key", "apikey", "secret")

_RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_RE_JWT = re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{4,}")
_RE_NUM_LARGO = re.compile(r"\d{7,}")
_RE_TOKEN = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")


def enmascarar(texto: str | None) -> str | None:
    """Oculta emails, JWT, números largos (DNI/afiliado) y tokens largos."""
    if texto is None:
        return None
    t = _RE_JWT.sub("<jwt>", texto)
    t = _RE_EMAIL.sub("<email>", t)
    t = _RE_NUM_LARGO.sub("<num>", t)
    t = _RE_TOKEN.sub("<token>", t)
    return t


def enmascarar_headers(headers: dict | None) -> dict:
    out = {}
    for k, v in (headers or {}).items():
        if any(s in k.lower() for s in SENSIBLES):
            esquema = str(v).split(" ")[0] if " " in str(v) else ""
            out[k] = f"{esquema} <redactado>".strip()
        else:
            out[k] = enmascarar(str(v))
    return out


class Capturador:
    """Escucha eventos Network de un target CDP en un hilo y guarda XHR/Fetch."""

    def __init__(self, ws_url: str, estado: dict):
        self.ws_url = ws_url
        self.estado = estado          # {"fase": "..."}
        self.reqs: dict[str, dict] = {}
        self.orden: list[str] = []
        self._pend_body: dict[int, str] = {}
        self._next_id = 100
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(timeout=5)

    def stop(self) -> None:
        time.sleep(1.0)  # dejar llegar los últimos eventos / cuerpos
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        with ws_sync.connect(self.ws_url, max_size=None) as conn:
            conn.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
            self._ready.set()
            while not self._stop.is_set():
                try:
                    raw = conn.recv(timeout=0.3)
                except TimeoutError:
                    continue
                except Exception:
                    break
                try:
                    self._on_msg(conn, json.loads(raw))
                except Exception:
                    pass

    def _on_msg(self, conn, msg: dict) -> None:
        if "id" in msg and msg["id"] in self._pend_body:
            rid = self._pend_body.pop(msg["id"])
            res = msg.get("result") or {}
            body = res.get("body")
            if body is not None and res.get("base64Encoded"):
                body = "<binario>"
            self.reqs[rid]["resp_body"] = body
            return
        m, p = msg.get("method"), msg.get("params", {})
        if m == "Network.requestWillBeSent":
            if p.get("type") not in ("XHR", "Fetch"):
                return
            r = p["request"]
            rid = p["requestId"]
            self.reqs[rid] = {
                "fase": self.estado["fase"],
                "metodo": r.get("method"),
                "url": r.get("url"),
                "tipo": p.get("type"),
                "req_headers": r.get("headers", {}),
                "post_data": r.get("postData"),
            }
            self.orden.append(rid)
        elif m == "Network.responseReceived":
            rid = p.get("requestId")
            if rid in self.reqs:
                resp = p["response"]
                self.reqs[rid]["status"] = resp.get("status")
                self.reqs[rid]["mime"] = resp.get("mimeType")
        elif m == "Network.loadingFinished":
            rid = p.get("requestId")
            if rid in self.reqs:
                self._next_id += 1
                self._pend_body[self._next_id] = rid
                conn.send(json.dumps({"id": self._next_id, "method": "Network.getResponseBody",
                                      "params": {"requestId": rid}}))

    def resumen(self) -> list[dict]:
        out = []
        for rid in self.orden:
            r = self.reqs[rid]
            body = r.get("resp_body")
            fecha_param, claves_post = None, None
            if r.get("post_data"):
                try:
                    pd = json.loads(r["post_data"])
                    if isinstance(pd, dict):
                        claves_post = sorted(pd.keys())
                        f = pd.get("fecha")
                        # una fecha no es dato personal: se muestra tal cual (solo caracteres de fecha)
                        if isinstance(f, (str, int)) and re.fullmatch(r"[\d/\-A-Za-z:. T+Z]{1,40}", str(f)):
                            fecha_param = f
                except Exception:
                    pass
            resp_items, agendas = None, None
            if isinstance(body, str):
                try:
                    arr = json.loads(body)
                    if isinstance(arr, list):
                        resp_items = len(arr)
                        cuenta: dict[str, int] = {}
                        for it in arr:
                            if isinstance(it, dict) and it.get("agendaNombre"):
                                cuenta[it["agendaNombre"]] = cuenta.get(it["agendaNombre"], 0) + 1
                        agendas = dict(sorted(cuenta.items(), key=lambda kv: -kv[1])[:15]) or None
                except Exception:
                    pass
            out.append({
                "fase": r["fase"],
                "metodo": r["metodo"],
                "url": enmascarar(r["url"]),
                "tipo": r["tipo"],
                "status": r.get("status"),
                "mime": r.get("mime"),
                "req_headers": enmascarar_headers(r["req_headers"]),
                "post_data": enmascarar((r.get("post_data") or "")[:MAX_BODY]) if r.get("post_data") else None,
                "claves_post": claves_post,
                "fecha_param": fecha_param,
                "resp_items": resp_items,
                "resp_agendas": agendas,
                "resp_len": len(body) if isinstance(body, str) else None,
                "resp_body": enmascarar(body[:MAX_BODY]) if isinstance(body, str) else None,
            })
        return out


def _mes_siguiente() -> tuple[str, int]:
    hoy = datetime.now()
    m, y = hoy.month + 1, hoy.year
    if m > 12:
        m, y = 1, y + 1
    return ac.MESES_INV[m], y


async def main() -> None:
    mes_def, anio_def = _mes_siguiente()
    ap = argparse.ArgumentParser(description="Captura el tráfico de red de Tu Portal (solo lectura)")
    ap.add_argument("--especialidad", default="TRAUMATOLOGIA TOBILLO/PIE")
    ap.add_argument("--profesional", default="EQUIPO DE TRAUMATOLOGIA DR ROFRANO")
    ap.add_argument("--mes", default=mes_def, help="Mes al que navegar para capturar el cambio de mes")
    ap.add_argument("--anio", type=int, default=anio_def)
    ap.add_argument("--session", default=None)
    ap.add_argument("--cdp-port", type=int, default=None)
    ap.add_argument("--cdp-profile", default=None)
    ap.add_argument("--salida", default="network-capture.json")
    args = ap.parse_args()

    ac.configure_cdp(port=args.cdp_port, profile=args.cdp_profile, session_id=args.session)

    ws_url = await ac.ensure_session()
    if not ws_url:
        raise SystemExit("No se pudo establecer sesión CDP")

    estado = {"fase": "inicio"}
    cap = Capturador(ws_url, estado)
    cap.start()

    estado["fase"] = "1-busqueda (recarga + formulario + Buscar)"
    res, ws_url = await ac._reiniciar_y_buscar(ws_url, args.especialidad, args.profesional)
    print("búsqueda:", res)

    estado["fase"] = "2-lista-dias"
    dias = await ac._obtener_dias_disponibles(ws_url)
    print("días clickeables:", sorted(dias))

    if dias:
        estado["fase"] = f"3-click-dia-{sorted(dias)[0]}"
        h = await ac._extraer_horarios_dia(ws_url, sorted(dias)[0])
        print(f"horarios del día {sorted(dias)[0]}:", len(h))

    estado["fase"] = f"4-cambio-de-mes-{args.mes}-{args.anio}"
    print("navegación:", await ac._navegar_a_mes(ws_url, args.mes, args.anio))
    dias2 = await ac._obtener_dias_disponibles(ws_url)
    print("días clickeables del mes:", sorted(dias2))
    if dias2:
        estado["fase"] = f"5-click-dia-{sorted(dias2)[0]}-de-{args.mes}"
        await ac._extraer_horarios_dia(ws_url, sorted(dias2)[0])

    cap.stop()
    datos = cap.resumen()
    with open(args.salida, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=2)

    print(f"\n{len(datos)} peticiones XHR/fetch guardadas en {args.salida}\n")
    for d in datos:
        extra = ""
        if d.get("fecha_param") is not None:
            extra += f"  fecha={d['fecha_param']!r}"
        if d.get("resp_items") is not None:
            extra += f"  items={d['resp_items']}"
        print(f"[{d['fase']}] {d['metodo']} {d['status']} {d['url'][:110]}{extra}")
    print("\nRevisá el archivo (datos personales) antes de compartirlo.")


if __name__ == "__main__":
    asyncio.run(main())
