"""Keep the admin panel login separate from the ERP login."""
from django.conf import settings

ADMIN_COOKIE = "admin_sessionid"


class SeparateAdminSessionMiddleware:
    """Under /admin/ use its own session cookie. Must be placed above SessionMiddleware."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith("/admin/"):
            return self.get_response(request)

        name = settings.SESSION_COOKIE_NAME
        admin_key = request.COOKIES.pop(ADMIN_COOKIE, None)
        request.COOKIES.pop(name, None)
        if admin_key:
            request.COOKIES[name] = admin_key

        response = self.get_response(request)

        if name in response.cookies:
            morsel = response.cookies.pop(name)
            response.cookies[ADMIN_COOKIE] = morsel.value
            response.cookies[ADMIN_COOKIE].update(morsel)
        return response