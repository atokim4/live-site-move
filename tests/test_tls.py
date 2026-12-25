import socket, ssl, subprocess, tempfile, threading, unittest
from livemove import MoveError, mail


class Certificate(unittest.TestCase):
    def test_a_mail_server_with_a_wrong_certificate_gets_no_password(self):
        with tempfile.TemporaryDirectory(prefix="lsm-test-") as d:
            for n, name in (("right", "IP:127.0.0.1"), ("wrong", "DNS:else.test")):
                subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                                "-subj", "/CN=x", "-addext", f"subjectAltName={name}", "-keyout", f"{d}/{n}.key", "-out", f"{d}/{n}.pem"],
                               check=True, capture_output=True)
            for cert, ca, reached in (("right", None, False), ("wrong", "wrong", False), ("right", "right", True)):
                with self.subTest(cert=cert, ca=ca):
                    heard = self.serve(f"{d}/{cert}")
                    with self.assertRaises(MoveError) as e:
                        mail.Box("old", {"host": "127.0.0.1", "port": heard.port, "ca_file": ca and f"{d}/{ca}.pem"}, "me", "secret-word")
                    self.assertEqual("CERTIFICATE_VERIFY_FAILED" in str(e.exception), not reached, e.exception)
                    heard.thread.join()
                    self.assertEqual(b"secret-word" in heard.data, reached)

    def serve(self, cert):
        """Says hello, takes one login, refuses it."""
        class Heard:
            data = b""
        s = socket.create_server(("127.0.0.1", 0))
        Heard.port = s.getsockname()[1]
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(cert + ".pem", cert + ".key")

        def run():
            c, _ = s.accept()
            try:
                c = ctx.wrap_socket(c, server_side=True)
                c.sendall(b"* OK hello\r\n")
                while line := c.recv(4096):
                    Heard.data += line
                    tag = line.split()[0]
                    c.sendall(b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK x\r\n" if b"CAPABILITY" in line.upper() else tag + b" NO x\r\n")
            except OSError:
                pass
            finally:
                c.close()
                s.close()
        Heard.thread = threading.Thread(target=run)
        Heard.thread.start()
        return Heard
