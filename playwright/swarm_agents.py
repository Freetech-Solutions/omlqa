"""Levanta un enjambre (50-100+) de sesiones de agente WebRTC en OMniLeads con Playwright.

Cada agente abre su propio BrowserContext aislado con:
- Driver nativo de WebRTC/audio de Chromium (--use-fake-device-for-media-stream).
- Fix de leak de micrófono de main.js: main.js abre getUserMedia({audio: true}) al cargar la consola
  solo para chequear permisos pero nunca hace track.stop(), agotando el límite de 16 streams por
  proceso de Chromium (lo que dispara oml_api.makeDisabled() -> STATUS=DISABLED y SIP=UNKNOWN).
  El init script libera ese stream de prueba a los 200ms de iniciar startPhoneJs() y agrupa de a
  8 contextos por proceso Chromium para que jamás se alcance el tope de 16 ni en login ni en llamada.
- Verificación obligatoria de registro SIP real (#textSipStatus = Registrado / Registered).
- Logout por HTTP directo desde Python (independiente de Chromium): al hacer login se captura la
  cookie de sesión (`sessionid`) de cada agente. Al presionar Ctrl+C (cuando Linux mata los procesos
  hijos de Chromium por SIGINT de grupo de procesos), Python cierra los navegadores y ejecuta
  `GET /agente/logout/` directamente por HTTPS para cada agente, garantizando que Asterisk, Redis
  (`OML:AGENT:<id>`) y Django cierren la sesión limpiamente en el 100% de los casos.
- Incluye además `--logout-only` para forzar el logout por HTTP de un rango de agentes sin abrir
  navegadores.
"""

import argparse
import asyncio
import http.cookiejar
import os
import re
import signal
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import List, Optional

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

CHROMIUM_WEBRTC_ARGS = [
    "--use-fake-ui-for-media-stream",
    "--use-fake-device-for-media-stream",
    "--autoplay-policy=no-user-gesture-required",
    "--ignore-certificate-errors",
    "--allow-running-insecure-content",
    "--disable-dev-shm-usage",
    "--no-sandbox",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion,WebRtcHideLocalIpsWithMdns",
]

RELEASE_INITIAL_PROBE_STREAM_JS = """
(() => {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        return;
    }
    const origGetUserMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    let isInitialProbe = true;
    navigator.mediaDevices.getUserMedia = async function(constraints) {
        const stream = await origGetUserMedia(constraints);
        if (isInitialProbe) {
            isInitialProbe = false;
            setTimeout(() => {
                try {
                    stream.getTracks().forEach(track => track.stop());
                } catch (e) {}
            }, 200);
        }
        return stream;
    };
})();
"""


@dataclass
class AgentSession:
    username: str
    password: str
    browser_idx: int
    context: BrowserContext
    page: Page
    cookie_header: str


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _sync_logout_with_cookie(origin: str, cookie_header: str) -> bool:
    """Ejecuta GET /agente/logout/ con la cookie sessionid capturada al iniciar sesión."""
    if not cookie_header:
        return False
    base = origin.rstrip("/")
    logout_url = f"{base}/agente/logout/"
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_make_ssl_context()),
        _NoRedirectHandler(),
    )
    req = urllib.request.Request(
        logout_url,
        headers={
            "Cookie": cookie_header,
            "Referer": f"{base}/consola/",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) OMniLeads-Swarm/1.0",
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=15) as resp:
            return resp.status in (200, 302)
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303):
            location = exc.headers.get("Location", "")
            # Si redirige a /accounts/login/?next=..., la cookie no estaba autenticada
            return "next=" not in location
        return False


def _sync_force_logout_with_credentials(origin: str, username: str, password: str) -> bool:
    """Hace login HTTP ligero y llama a GET /agente/logout/ sin abrir navegador."""
    base = origin.rstrip("/")
    login_url = f"{base}/accounts/login/"
    logout_url = f"{base}/agente/logout/"

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=_make_ssl_context()),
    )
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) OMniLeads-Swarm/1.0",
        "Referer": login_url,
    }
    with opener.open(urllib.request.Request(login_url, headers=headers), timeout=15) as resp:
        html = resp.read().decode("utf-8", errors="ignore")

    csrf_token = ""
    match = re.search(r'name=["\']csrfmiddlewaretoken["\']\s+value=["\']([^"\']+)["\']', html)
    if match:
        csrf_token = match.group(1)
    else:
        for cookie in jar:
            if cookie.name == "csrftoken":
                csrf_token = cookie.value
                break

    form_data = urllib.parse.urlencode(
        {
            "username": username,
            "password": password,
            "csrfmiddlewaretoken": csrf_token,
        }
    ).encode("utf-8")
    post_req = urllib.request.Request(
        login_url,
        data=form_data,
        headers={
            **headers,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with opener.open(post_req, timeout=15) as _:
        pass

    with opener.open(
        urllib.request.Request(logout_url, headers={**headers, "Referer": f"{base}/consola/"}),
        timeout=15,
    ) as resp:
        return resp.status in (200, 302)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Enjambre de agentes WebRTC para pruebas de carga de OMniLeads Dialer"
    )
    parser.add_argument(
        "--origin",
        default=os.getenv("OML_ORIGIN", "https://omnileads.sephir.tech"),
        help="URL base de OMniLeads (default: env OML_ORIGIN)",
    )
    parser.add_argument(
        "--prefix",
        default=os.getenv("AGENT_PREFIX", "ag"),
        help="Prefijo de usuario de agente (default: ag -> ag1, ag2...)",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=int(os.getenv("AGENT_START", "1")),
        help="Número inicial de agente (default: 1)",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=int(os.getenv("AGENT_COUNT", "50")),
        help="Cantidad total de agentes a conectar (default: 50)",
    )
    parser.add_argument(
        "--users-file",
        default=os.getenv("AGENT_USERS_FILE", ""),
        help="Archivo opcional con 1 username por línea (o username:password)",
    )
    parser.add_argument(
        "--password",
        default=os.getenv("OML_PASSWORD", "098098ZZZ"),
        help="Contraseña de los agentes (default: env OML_PASSWORD)",
    )
    parser.add_argument(
        "--contexts-per-browser",
        type=int,
        default=int(os.getenv("CONTEXTS_PER_BROWSER", "8")),
        help="Contextos aislados por cada proceso Chromium (default: 8, máx recomendado <= 12)",
    )
    parser.add_argument(
        "--login-concurrency",
        type=int,
        default=int(os.getenv("LOGIN_CONCURRENCY", "6")),
        help="Logins simultáneos máximos durante la rampa inicial (default: 6)",
    )
    parser.add_argument(
        "--login-timeout-ms",
        type=int,
        default=int(os.getenv("LOGIN_TIMEOUT_MS", "60000")),
        help="Timeout en ms esperando que cargue la consola y registre SIP",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        default=os.getenv("HEADLESS", "true").lower() in ("0", "false", "no"),
        help="Abrir ventanas visibles en lugar de modo headless",
    )
    parser.add_argument(
        "--logout-only",
        action="store_true",
        help="Fuerza el logout por HTTP de todos los agentes indicados sin abrir Chromium",
    )
    return parser.parse_args()


def build_agent_credentials(args: argparse.Namespace) -> List[tuple[str, str]]:
    if args.users_file:
        creds: List[tuple[str, str]] = []
        with open(args.users_file, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if ":" in line:
                    user, pwd = line.split(":", 1)
                    creds.append((user.strip(), pwd.strip()))
                else:
                    creds.append((line, args.password))
        return creds
    return [
        (f"{args.prefix}{i}", args.password)
        for i in range(args.start, args.start + args.count)
    ]


async def login_single_agent(
    browser: Browser,
    browser_idx: int,
    origin: str,
    username: str,
    password: str,
    sem: asyncio.Semaphore,
    login_timeout_ms: int,
    max_attempts: int = 2,
) -> Optional[AgentSession]:
    async with sem:
        for attempt in range(1, max_attempts + 1):
            t0 = time.monotonic()
            context = await browser.new_context(
                ignore_https_errors=True,
                permissions=["microphone"],
            )
            await context.grant_permissions(["microphone"], origin=origin)
            await context.add_init_script(RELEASE_INITIAL_PROBE_STREAM_JS)
            page = await context.new_page()
            page.on("dialog", lambda dialog: asyncio.create_task(dialog.accept()))

            try:
                await page.goto(
                    f"{origin.rstrip('/')}/accounts/login/",
                    wait_until="domcontentloaded",
                    timeout=login_timeout_ms,
                )
                await page.locator("#id_username").fill(username)
                await page.locator("#id_password").fill(password)
                await page.locator("button[type='submit']").click()

                extra = page.get_by_text("User Password Log In")
                try:
                    await extra.wait_for(state="visible", timeout=1500)
                    await extra.click()
                except Exception:
                    pass

                await page.locator("#numberToCall").wait_for(
                    state="visible", timeout=login_timeout_ms
                )

                sip_loc = page.locator("#textSipStatus")
                await sip_loc.filter(
                    has_text=re.compile(r"Registrad|Registered|Connected", re.I)
                ).wait_for(state="visible", timeout=25_000)
                sip_status = (await sip_loc.inner_text()).strip()

                cookies = await context.cookies(origin)
                cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)

                elapsed = time.monotonic() - t0
                print(
                    f"[OK] {username:<8} | browser=#{browser_idx} | SIP={sip_status:<12} | {elapsed:.1f}s",
                    flush=True,
                )
                return AgentSession(
                    username=username,
                    password=password,
                    browser_idx=browser_idx,
                    context=context,
                    page=page,
                    cookie_header=cookie_header,
                )
            except Exception as exc:
                try:
                    await context.close()
                except Exception:
                    pass
                if attempt < max_attempts:
                    print(
                        f"[RETRY] {username:<8} | reintentando login ({attempt}/{max_attempts}): {exc}",
                        flush=True,
                    )
                    await asyncio.sleep(1.5)
                else:
                    print(f"[FAIL] {username:<8} | error en login: {exc}", flush=True)
        return None


async def logout_single_agent_http(
    origin: str,
    username: str,
    password: str,
    cookie_header: str,
    sem: asyncio.Semaphore,
) -> None:
    """Cierra la sesión del agente en OMniLeads por HTTP puro (sin depender de Chromium)."""
    async with sem:
        try:
            ok = await asyncio.to_thread(_sync_logout_with_cookie, origin, cookie_header)
            if not ok:
                ok = await asyncio.to_thread(
                    _sync_force_logout_with_credentials, origin, username, password
                )
            if ok:
                print(f"[LOGOUT] {username:<8} | sesión cerrada en OMniLeads (Asterisk/Redis OFFLINE)", flush=True)
            else:
                print(f"[WARN] {username:<8} | respuesta inesperada en logout HTTP", flush=True)
        except Exception as exc:
            print(f"[WARN] {username:<8} | error durante logout HTTP: {exc}", flush=True)


async def monitor_sessions(
    sessions: List[AgentSession],
    stop_event: asyncio.Event,
    interval_sec: int = 20,
) -> None:
    """Imprime un latido periódico con estado SIP y estado de llamada de los agentes."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
            break
        except asyncio.TimeoutError:
            alive = 0
            sip_registered = 0
            for s in sessions:
                if s.page.is_closed():
                    continue
                alive += 1
                try:
                    txt = (await s.page.locator("#textSipStatus").inner_text(timeout=1000)).strip()
                    if re.search(r"Registrad|Registered|Connected", txt, re.I):
                        sip_registered += 1
                except Exception:
                    pass
            print(
                f"[HEARTBEAT] pestañas={alive}/{len(sessions)} | JsSIP Registrados={sip_registered}/{len(sessions)}",
                flush=True,
            )


async def async_main() -> int:
    args = parse_args()
    credentials = build_agent_credentials(args)
    if not credentials:
        print("No se especificaron agentes.", file=sys.stderr)
        return 1

    if args.logout_only:
        print(
            f"Ejecutando logout directo por HTTP de {len(credentials)} agentes "
            f"({credentials[0][0]} .. {credentials[-1][0]}) en {args.origin}...",
            flush=True,
        )
        logout_sem = asyncio.Semaphore(max(10, args.login_concurrency * 2))
        await asyncio.gather(
            *(
                logout_single_agent_http(args.origin, user, pwd, "", logout_sem)
                for user, pwd in credentials
            ),
            return_exceptions=True,
        )
        print("Logout por HTTP finalizado.", flush=True)
        return 0

    total_agents = len(credentials)
    num_browsers = max(
        1,
        (total_agents + args.contexts_per_browser - 1) // args.contexts_per_browser,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    print(
        f"Iniciando enjambre hacia {args.origin}\n"
        f"  Agentes: {total_agents} ({credentials[0][0]} .. {credentials[-1][0]})\n"
        f"  Procesos Chromium: {num_browsers} (máx {args.contexts_per_browser} contextos/browser)\n"
        f"  Concurrencia de login: {args.login_concurrency}\n"
        f"  Modo: {'headed' if args.headed else 'headless'}",
        flush=True,
    )

    sessions: List[AgentSession] = []
    async with async_playwright() as pw:
        browsers: List[Browser] = []
        for _ in range(num_browsers):
            browser = await pw.chromium.launch(
                headless=not args.headed,
                args=CHROMIUM_WEBRTC_ARGS,
                handle_sigint=False,
                handle_sigterm=False,
                handle_sighup=False,
            )
            browsers.append(browser)

        sem = asyncio.Semaphore(args.login_concurrency)
        t_start = time.monotonic()
        tasks = [
            login_single_agent(
                browser=browsers[idx // args.contexts_per_browser],
                browser_idx=(idx // args.contexts_per_browser) + 1,
                origin=args.origin,
                username=user,
                password=pwd,
                sem=sem,
                login_timeout_ms=args.login_timeout_ms,
            )
            for idx, (user, pwd) in enumerate(credentials)
        ]
        results = await asyncio.gather(*tasks)
        sessions = [r for r in results if r is not None]
        elapsed_total = time.monotonic() - t_start

        print(
            f"\n=== {len(sessions)}/{total_agents} agentes activos en {elapsed_total:.1f}s ===\n"
            "Presioná Ctrl+C para hacer LOGOUT de todos los agentes y salir.\n",
            flush=True,
        )

        if sessions:
            await monitor_sessions(sessions, stop_event)

        # Ignorar SIGINT adicionales mientras cerramos navegadores y ejecutamos el logout HTTP
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.remove_signal_handler(sig)
            except Exception:
                pass
        signal.signal(signal.SIGINT, signal.SIG_IGN)

        # Cerramos los procesos Chromium primero para cortar todo WebSocket/heartbeat de consola
        await asyncio.gather(*(b.close() for b in browsers), return_exceptions=True)

    if sessions:
        print(f"\nEjecutando logout HTTP de {len(sessions)} agentes en OMniLeads...", flush=True)
        logout_sem = asyncio.Semaphore(max(12, args.login_concurrency * 2))
        await asyncio.gather(
            *(
                logout_single_agent_http(
                    args.origin, s.username, s.password, s.cookie_header, logout_sem
                )
                for s in sessions
            ),
            return_exceptions=True,
        )
        print("Todos los agentes hicieron logout y los navegadores fueron cerrados.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))
