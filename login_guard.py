"""Classify Maximo access failures and coordinate background retries."""
from dataclasses import dataclass
from functools import wraps
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit


class MaximoConnectionError(RuntimeError):
    category = "acceso"


class MaximoAccessBlockedError(MaximoConnectionError):
    category = "bloqueo de acceso"


class MaximoCredentialsError(MaximoConnectionError):
    category = "credenciales"


class MaximoNetworkError(MaximoConnectionError):
    category = "conexión de red"


class MaximoServiceError(MaximoConnectionError):
    category = "servicio no disponible"


class MaximoLoginError(MaximoConnectionError):
    category = "causa sin determinar"


class MaximoConnectionPaused(RuntimeError):
    """The operation was deferred without contacting Maximo."""


def check_login_access(driver):
    url = driver.current_url
    title = driver.title
    host = urlsplit(url).hostname if isinstance(url, str) else None
    title = title.strip().casefold() if isinstance(title, str) else ""
    if (host and (host == "validate.perfdrive.com" or host.endswith(".validate.perfdrive.com"))
            or title in {"radware error page", "radware block page"}):
        raise MaximoAccessBlockedError(
            "Radware bloqueó el acceso a Maximo. Comprueba el acceso desde Edge o avisa a soporte."
        )
    if title in {"502 bad gateway", "503 service unavailable", "504 gateway timeout",
                 "500 internal server error", "service unavailable"}:
        raise MaximoServiceError("Maximo o su pasarela devolvieron un error de servicio.")


def guarded_login_condition(condition):
    def checked(driver):
        check_login_access(driver)
        return condition(driver)
    return checked


def network_error(error):
    # Chromium reports remote navigation errors explicitly. A bare timeout,
    # or refusal on localhost from a dead WebDriver, does not identify a network outage.
    message = str(getattr(error, "msg", "") or "")
    codes = ("ERR_NAME_NOT_RESOLVED", "ERR_INTERNET_DISCONNECTED", "ERR_NETWORK_CHANGED",
             "ERR_CONNECTION_TIMED_OUT", "ERR_PROXY_CONNECTION_FAILED", "ERR_ADDRESS_UNREACHABLE",
             "ERR_CONNECTION_RESET", "ERR_CONNECTION_REFUSED")
    if any("net::" + code in message for code in codes):
        return MaximoNetworkError("Edge no pudo conectar con Maximo. Comprueba la red o la VPN.")
    return None


@dataclass(frozen=True)
class ConnectionPause:
    reason: str
    category: str
    retry_at: float | None

    def retry_due(self):
        return self.retry_at is not None and monotonic() >= self.retry_at


class ConnectionHealth:
    def __init__(self):
        self._lock = Lock()
        self._pause = None
        self._failures = 0

    def snapshot(self):
        with self._lock:
            return self._pause

    def failed(self, error):
        with self._lock:
            self._failures += 1
            hold = isinstance(error, (MaximoCredentialsError, MaximoAccessBlockedError))
            delay = min(60 * 2 ** min(self._failures - 1, 4), 900)
            self._pause = ConnectionPause(str(error), error.category,
                                          None if hold else monotonic() + delay)

    def resumed(self):
        with self._lock:
            self._pause = None
            self._failures = 0


connection_health = ConnectionHealth()


def monitor_read(*, probe=False):
    """Run inside the scheduler so a queued read rechecks the pause before starting."""
    def decorate(function):
        @wraps(function)
        def run(*args, **kwargs):
            pause = connection_health.snapshot()
            if pause and not (probe and pause.retry_due()):
                raise MaximoConnectionPaused(pause.reason)
            try:
                result = function(*args, **kwargs)
            except MaximoConnectionError as error:
                connection_health.failed(error)
                raise
            except Exception as error:
                failure = network_error(error)
                if failure is None:
                    raise
                connection_health.failed(failure)
                raise failure from error
            if probe:
                connection_health.resumed()
            return result
        return run
    return decorate
