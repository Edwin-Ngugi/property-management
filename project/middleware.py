from django.conf import settings


class PortalCookieIsolationMiddleware:
    """
    Isolates CSRF and session cookies per portal by cookie name while keeping
    path='/' so shared routes (like /api/ or root auth routes) still work.
    """
    PORTAL_PREFIXES = (
        ("/portal_admin", "admin"),
        ("/tenant", "tenant"),
        ("/management", "management"),
        ("/manager", "manager"),
        ("/accountant", "accountant"),
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def _resolve_portal(self, path: str) -> str:
        for prefix, key in self.PORTAL_PREFIXES:
            if path.startswith(prefix):
                return key
        return "default"

    def _rekey_cookie(self, response, old_name: str, new_name: str):
        if old_name not in response.cookies:
            return
        morsel = response.cookies.pop(old_name)
        response.set_cookie(
            key=new_name,
            value=morsel.value,
            max_age=morsel["max-age"] or None,
            expires=morsel["expires"] or None,
            path="/",
            domain=morsel["domain"] or None,
            secure=bool(morsel["secure"]),
            httponly=bool(morsel["httponly"]),
            samesite=morsel["samesite"] or None,
        )

    def __call__(self, request):
        portal_key = self._resolve_portal(request.path)

        csrf_cookie_name = f"csrftoken_{portal_key}"
        session_cookie_name = f"sessionid_{portal_key}"

        request._portal_key = portal_key
        request._csrf_cookie_name = csrf_cookie_name
        request._session_cookie_name = session_cookie_name

        if csrf_cookie_name in request.COOKIES:
            request.COOKIES[settings.CSRF_COOKIE_NAME] = request.COOKIES[csrf_cookie_name]
        else:
            request.COOKIES.pop(settings.CSRF_COOKIE_NAME, None)

        if session_cookie_name in request.COOKIES:
            request.COOKIES[settings.SESSION_COOKIE_NAME] = request.COOKIES[session_cookie_name]
        else:
            request.COOKIES.pop(settings.SESSION_COOKIE_NAME, None)

        response = self.get_response(request)

        self._rekey_cookie(response, settings.CSRF_COOKIE_NAME, csrf_cookie_name)
        self._rekey_cookie(response, settings.SESSION_COOKIE_NAME, session_cookie_name)

        return response