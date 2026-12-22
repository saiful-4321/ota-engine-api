"""The API docs pages are never served by a live server, whatever its environment is called."""

import unittest

from app.main import docs_pages

ALL_OFF = {"docs_url": None, "redoc_url": None, "openapi_url": None}


class DocsPagesTest(unittest.TestCase):
    def test_our_own_machines_show_the_docs(self):
        for env in ("LOCAL", "dev", "UAT"):
            self.assertEqual({}, docs_pages(env), env)

    def test_staging_moves_them(self):
        self.assertEqual("/swg-docs", docs_pages("Stg")["docs_url"])

    def test_live_shows_none_however_it_is_written(self):
        for env in ("PROD", "Prod", " prod ", "production", "LIVE", "", None):
            self.assertEqual(ALL_OFF, docs_pages(env), env)


if __name__ == "__main__":
    unittest.main()
