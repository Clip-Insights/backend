"""Static files as production serves them: `DEBUG` off, through the ASGI handler."""
import re
import tempfile

from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

CSS_LINK = re.compile(r'href="(/static/admin/css/base[^"]*\.css)"')


class ProductionStaticFilesTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        static_root = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(override_settings(
            DEBUG=False, STATIC_ROOT=static_root, WHITENOISE_AUTOREFRESH=False,
        ))
        call_command("collectstatic", interactive=False, verbosity=0)

    async def _get(self, path):
        response = await self.async_client.get(path)
        return response, response.getvalue()

    async def test_admin_page_links_css_that_is_served_and_cached_forever(self):
        page, html = await self._get("/admin/login/")
        self.assertEqual(page.status_code, 200)
        link = CSS_LINK.search(html.decode())
        self.assertIsNotNone(link, "The admin login page links no base stylesheet")

        css, body = await self._get(link[1])

        self.assertEqual(css.status_code, 200)
        self.assertEqual(css["Content-Type"], 'text/css; charset="utf-8"')
        self.assertIn(b"--primary", body)
        self.assertNotEqual(link[1], "/static/admin/css/base.css")
        self.assertIn("immutable", css["Cache-Control"])

    async def test_file_name_without_a_hash_is_cached_only_briefly(self):
        css, _body = await self._get("/static/admin/css/base.css")

        self.assertEqual(css.status_code, 200)
        self.assertEqual(css["Cache-Control"], "max-age=60, public")

    async def test_missing_static_file_is_404(self):
        response, _body = await self._get("/static/admin/css/absent.css")

        self.assertEqual(response.status_code, 404)
