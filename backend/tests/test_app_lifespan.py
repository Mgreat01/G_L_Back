import unittest
from unittest.mock import patch

from app.main import app, engine, lifespan


class AppLifespanTests(unittest.IsolatedAsyncioTestCase):
    async def test_database_setup_runs_during_lifespan(self):
        calls = []

        async def run_sync(function, *args, **kwargs):
            calls.append((function, args, kwargs))

        with patch("app.main.run_in_threadpool", side_effect=run_sync):
            self.assertEqual(calls, [])
            async with lifespan(app):
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0].__name__, "create_all")
                self.assertEqual(calls[0][2], {"bind": engine})
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][0].__name__, "dispose")


if __name__ == "__main__":
    unittest.main()
