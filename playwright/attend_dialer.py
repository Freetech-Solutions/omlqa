"""Abre Chromium, inicia sesión en OMniLeads y deja la consola abierta.

El permiso de micrófono se concede antes de cargar la consola, porque el
agente llama a getUserMedia al arrancar el webphone.
"""
import os

from playwright.sync_api import sync_playwright

APP_ORIGIN = os.getenv("OML_ORIGIN", "https://omnileads.sephir.tech")
USERNAME = os.getenv("OML_USERNAME", "ag1")
PASSWORD = os.getenv("OML_PASSWORD", "098098ZZZ")


def main() -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=False,
            handle_sigint=False,
            handle_sigterm=False,
            handle_sighup=False,
            args=[
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                "--autoplay-policy=no-user-gesture-required",
            ],
        )
        context = browser.new_context(ignore_https_errors=True)
        context.grant_permissions(["microphone"], origin=APP_ORIGIN)
        page = context.new_page()
        page.on("dialog", lambda dialog: dialog.accept())

        page.goto(f"{APP_ORIGIN}/accounts/login/")
        page.locator("#id_username").fill(USERNAME)
        page.locator("#id_password").fill(PASSWORD)
        page.locator("button[type='submit']").click()

        # Algunas instalaciones muestran un paso extra de método de login.
        extra = page.get_by_text("User Password Log In")
        try:
            extra.wait_for(state="visible", timeout=1500)
            extra.click()
        except Exception:
            pass

        page.locator("#numberToCall").wait_for(state="visible", timeout=60_000)
        print("Sesión abierta. Cerrá el navegador o presioná Ctrl+C para hacer logout y salir.")
        try:
            page.wait_for_event("close", timeout=0)
        except KeyboardInterrupt:
            print("\nHaciendo logout del agente...")
            try:
                if not page.is_closed():
                    dropdown = page.locator("#dropdownUser")
                    if dropdown.count() > 0 and dropdown.is_visible():
                        dropdown.click(timeout=2000)
                    logout_btn = page.locator(
                        "#logout, a[href*='/agente/logout/'], a[href*='/accounts/logout/']"
                    ).first
                    if logout_btn.count() > 0:
                        logout_btn.click(force=True, timeout=3000)
                        page.wait_for_load_state("domcontentloaded", timeout=10_000)
                    else:
                        page.goto(f"{APP_ORIGIN.rstrip('/')}/agente/logout/", timeout=10_000)
                    page.wait_for_timeout(300)
                    print(f"[LOGOUT] {USERNAME} desconectado.")
            except Exception as e:
                print(f"[WARN] No se pudo completar logout de {USERNAME}: {e}")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
