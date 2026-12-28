# SPDX-License-Identifier: AGPL-3.0-or-later
"""The front door: every request comes in here, with TDBM's own HTTPS or from Caddy.

Gunicorn's threads are few and wait on slow clients, so a handful of connections that send a request
very slowly can tie the app up (Caddy passes a request on before its body has arrived). This small
asyncio server takes the connections instead (thousands cost little), and passes a request on to the
app only once it has arrived:

  * TLS 1.2+ (plain HTTP on 127.0.0.1 from Caddy), HTTP/1.1, one request per connection
  * the request line and headers must arrive within HEAD_TIMEOUT seconds (16 KB at most, 64 KB from Caddy)
  * a body of up to PUBLIC_BODY bytes is read in full (within BODY_TIMEOUT) before the app sees it;
    a larger one is taken only from someone who is signed in (the app is asked first). Up to
    BUFFER_BODY bytes it is read in full too; a bigger one (an admin's upload) is passed on as it
    comes, and dropped if it stalls IDLE_TIMEOUT
  * at most MAX_CONNECTIONS connections, MAX_PER_CLIENT from one address (IPv6: one /64)
  * requests that could be read two ways (two lengths, folded headers) are refused, and so are bodies
    from a browser that don't say their length
  * own HTTPS: the sign-in, proxy and forwarding headers a client sends are removed, and the app gets
    the real client address. From Caddy they are passed on: Caddy has removed the
    browser's own, and the app checks Caddy's secret
  * the app may take up to an hour to answer (a big cleanup), as long as the browser waits
"""
import asyncio
import os
import re
import ssl

from .auth import client_key

HEAD_TIMEOUT = 15
BODY_TIMEOUT = 30
IDLE_TIMEOUT = 120
ANSWER_TIMEOUT = 3600
MAX_HEAD = 16 * 1024
MAX_HEAD_CADDY = 64 * 1024
PUBLIC_BODY = 64 * 1024      # what the app takes from someone not signed in
BUFFER_BODY = 1024 * 1024
MAX_CONNECTIONS = 4000
MAX_PER_CLIENT = 64
MAX_PER_CLIENT_CADDY = 256    # more: with another proxy in front of Caddy, everyone has the same address

_DROP = {'connection', 'keep-alive', 'proxy-connection', 'te', 'trailer', 'upgrade', 'expect',
         'x-forwarded-for', 'x-forwarded-proto', 'x-forwarded-host', 'x-forwarded-port', 'x-real-ip',
         'forwarded', 'x-tdbm-proxy-key'}
_HOP = {'connection', 'keep-alive', 'proxy-connection', 'te', 'trailer', 'upgrade', 'expect'}
_TOKEN = re.compile(rb'^[!#$%&\'*+\-.^_`|~0-9A-Za-z]+$')
_REQLINE = re.compile(rb'^([A-Z]{3,10}) (\S{1,8000}) HTTP/1\.[01]$')


def _reply(code, text):
    body = text.encode()
    return (b'HTTP/1.1 %d %s\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: %d\r\n'
            b'Connection: close\r\n\r\n' % (code, {400: b'Bad Request', 408: b'Request Timeout', 401: b'Unauthorized',
                                                    411: b'Length Required', 503: b'Service Unavailable'}[code],
                                            len(body))) + body


class FrontDoor:
    def __init__(self, backend_socket, caddy=False):
        self.backend = backend_socket
        self.caddy = caddy           # requests come from Caddy, which sets the sign-in and address headers
        self.total = 0
        self.per = {}

    async def handle(self, reader, writer):
        peer = writer.get_extra_info('peername') or ('?', 0)
        addr = peer[0]
        key = None if self.caddy else client_key(addr)      # from Caddy: counted once the headers are here
        if self.total >= MAX_CONNECTIONS or not self._enter(key):
            await self._close(writer, _reply(503, 'Too many connections. Try again shortly.'))
            return
        self.total += 1
        held = [key]
        try:
            await self._serve(reader, writer, addr, held)
        except Exception:
            pass
        finally:
            self.total -= 1
            for k in held:
                self._leave(k)
            try:
                writer.close()
            except Exception:
                pass

    def _enter(self, key):
        """Counts one more connection of this client; False when it has too many."""
        if key is None:
            return True
        if self.per.get(key, 0) >= (MAX_PER_CLIENT_CADDY if self.caddy else MAX_PER_CLIENT):
            return False
        self.per[key] = self.per.get(key, 0) + 1
        return True

    def _leave(self, key):
        if key is not None:
            self.per[key] -= 1
            if not self.per[key]:
                del self.per[key]

    async def _close(self, writer, data):
        try:
            writer.write(data)
            await asyncio.wait_for(writer.drain(), 5)
        except Exception:
            pass
        try:
            writer.close()
        except Exception:
            pass

    async def _serve(self, reader, writer, addr, held):
        try:
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), HEAD_TIMEOUT)
        except asyncio.TimeoutError:
            return await self._close(writer, _reply(408, 'The request took too long to arrive.'))
        except (asyncio.LimitOverrunError, asyncio.IncompleteReadError, ConnectionError):
            return await self._close(writer, _reply(400, 'Bad request.'))
        lines = head[:-4].split(b'\r\n')
        m = _REQLINE.match(lines[0])
        if not m:
            return await self._close(writer, _reply(400, 'Bad request.'))
        headers, length, host, who, client = [], None, b'', [], ''
        expect = chunked = False
        for ln in lines[1:]:
            if not ln or ln[:1] in (b' ', b'\t') or b':' not in ln:
                return await self._close(writer, _reply(400, 'Bad request.'))
            name, _, value = ln.partition(b':')
            if not _TOKEN.match(name) or any(c < 0x20 and c != 0x09 for c in value) or 0x7f in value:
                return await self._close(writer, _reply(400, 'Bad request.'))
            lname, value = name.lower().decode(), value.strip()
            if lname == 'content-length':
                if length is not None or not value.isdigit():
                    return await self._close(writer, _reply(400, 'Bad request.'))
                length = int(value)
            elif lname == 'transfer-encoding':
                if not self.caddy or value.lower() != b'chunked' or chunked:
                    return await self._close(writer, _reply(411, 'The request has to say how long it is.'))
                chunked = True
                continue
            elif lname == 'expect':
                expect = value.lower() == b'100-continue'
            elif lname == 'host':
                host = value
            elif lname == 'x-forwarded-for':
                client = value.decode('latin-1').rsplit(',', 1)[-1].strip()
            if lname in _HOP or not self.caddy and (lname in _DROP or lname.startswith('x-authentik-')):
                continue
            if lname in ('cookie', 'x-authentik-username', 'x-tdbm-proxy-key'):
                who.append(name + b': ' + value)
            headers.append(name + b': ' + value)
        if self.caddy and client:
            key = client_key(client)
            if not self._enter(key):
                return await self._close(writer, _reply(503, 'Too many connections. Try again shortly.'))
            held.append(key)
        if chunked and length is not None:
            return await self._close(writer, _reply(400, 'Bad request.'))
        large = (length or 0) > BUFFER_BODY
        if (length or 0) > PUBLIC_BODY and not await self._signed_in(who):
            return await self._close(writer, _reply(401, 'Sign in first.'))
        if expect:
            writer.write(b'HTTP/1.1 100 Continue\r\n\r\n')
        body = b''
        if chunked or length is not None and not large:
            try:
                body = await asyncio.wait_for(self._chunks(reader) if chunked else reader.readexactly(length), BODY_TIMEOUT)
            except asyncio.TimeoutError:
                return await self._close(writer, _reply(408, 'The request took too long to arrive.'))
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                return
            except ValueError:
                return await self._close(writer, _reply(411, 'The request has to say how long it is.'))
            if chunked:
                headers.append(b'Content-Length: %d' % len(body))
        headers.append(b'Connection: close')
        if not self.caddy:
            headers += [b'X-Forwarded-For: ' + addr.encode(), b'X-Forwarded-Proto: https']
            if host:
                headers.append(b'X-Forwarded-Host: ' + host)
        try:
            br, bw = await asyncio.wait_for(asyncio.open_unix_connection(self.backend), 10)
        except Exception:
            return await self._close(writer, _reply(503, 'TDBM is starting or busy. Try again shortly.'))
        try:
            bw.write(lines[0] + b'\r\n' + b'\r\n'.join(headers) + b'\r\n\r\n' + body)
            await bw.drain()
            up = None
            if large:
                up = asyncio.ensure_future(self._upload(reader, bw, length))
            await self._pipe(br, writer, None, ANSWER_TIMEOUT)
            if up:
                up.cancel()
        finally:
            try:
                bw.close()
            except Exception:
                pass

    @staticmethod
    async def _chunks(reader):
        """A short body Caddy passes on in chunks (a browser that didn't give its length): PUBLIC_BODY at most."""
        body = b''
        while True:
            line = (await reader.readuntil(b'\r\n'))[:-2].split(b';')[0].strip()
            if not re.fullmatch(rb'[0-9A-Fa-f]{1,8}', line):
                raise ValueError(line)
            n = int(line, 16)
            if len(body) + n > PUBLIC_BODY:
                raise ValueError(n)
            if not n:
                while await reader.readuntil(b'\r\n') != b'\r\n':     # trailers: not used
                    pass
                return body
            body += await reader.readexactly(n)
            if await reader.readexactly(2) != b'\r\n':
                raise ValueError(n)

    async def _signed_in(self, who):
        """Whether the app knows whoever sent these headers (the session cookie, or Caddy's sign-in headers)."""
        if not who:
            return False
        bw = None
        try:
            br, bw = await asyncio.wait_for(asyncio.open_unix_connection(self.backend), 10)
            bw.write(b'GET /api/settings HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n' + b'\r\n'.join(who)
                     + b'\r\n\r\n')
            return b' 200 ' in await asyncio.wait_for(br.readline(), 30)
        except Exception:
            return False
        finally:
            if bw:
                bw.close()

    async def _upload(self, reader, bw, length):
        """Passes a large body on. When it ends early or stalls, the app's connection is closed, so the app doesn't
        wait for the rest."""
        try:
            if await self._pipe(reader, bw, length):
                bw.transport.abort()
        except Exception:
            bw.transport.abort()

    @staticmethod
    async def _pipe(src, dst, limit, silence=IDLE_TIMEOUT):
        """Copies src to dst until it ends (or `limit` bytes), giving up after `silence` seconds without any.
        Returns how much of `limit` never came."""
        left = limit
        while left is None or left > 0:
            data = await asyncio.wait_for(src.read(65536 if left is None else min(65536, left)), silence)
            if not data:
                break
            dst.write(data)
            await asyncio.wait_for(dst.drain(), IDLE_TIMEOUT)
            if left is not None:
                left -= len(data)
        return left


async def serve(host, port, backend_socket, certfile=None, keyfile=None):
    """With a certificate: own HTTPS. Without: plain HTTP for Caddy."""
    ctx = None
    if certfile:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile, keyfile)
        ctx.set_alpn_protocols(['http/1.1'])
    door = FrontDoor(backend_socket, caddy=not ctx)
    server = await asyncio.start_server(door.handle, host, port, ssl=ctx, ssl_handshake_timeout=10 if ctx else None,
                                        limit=MAX_HEAD if ctx else MAX_HEAD_CADDY, backlog=1024)
    async with server:
        await server.serve_forever()


def run(bind, backend_socket, tls=True):
    host, _, port = bind.rpartition(':')
    cert = (os.environ.get('TDBM_TLS_CERT', '/tls/cert.pem'), os.environ.get('TDBM_TLS_KEY', '/tls/key.pem')) if tls else ()
    asyncio.run(serve(host or '0.0.0.0', int(port), backend_socket, *cert))
