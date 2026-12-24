import asyncio
import unittest
from .remote import protect

class AuthTests(unittest.TestCase):
    def test_short_token(self):
        with self.assertRaises(RuntimeError):
            protect(None, "short")

    def test_requests(self):
        token = "x" * 43
        async def run(headers):
            messages = []
            async def send(message):
                messages.append(message)
            async def receive():
                return {"type":"http.request","body":b""}
            async def downstream(scope, receive, send):
                await send({"type":"http.response.start","status":200,"headers":[]})
            await protect(downstream, token)({"type":"http","headers":headers}, receive, send)
            return messages[0]["status"]
        for headers, status in [
            ([],401),
            ([(b"authorization",b"Bearer wrong")],401),
            ([(b"authorization",("Bearer "+token).encode())],200),
            ([(b"authorization",("Bearer "+token).encode())]*2,401),
        ]:
            self.assertEqual(asyncio.run(run(headers)),status)
