"""Local current-user-only shutdown transport (Windows only)."""
import argparse
import re
import threading
import time


def pipe_name(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
        raise argparse.ArgumentTypeError('Invalid shutdown pipe name')
    return value


class ShutdownPipe:
    def __init__(self, name, stack):
        import win32api, win32con, win32security, win32pipe, pywintypes
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        finally:
            token.Close()
        acl = win32security.ACL()
        acl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_READ | win32con.GENERIC_WRITE, sid)
        sd = win32security.SECURITY_DESCRIPTOR()
        sd.SetSecurityDescriptorDacl(1, acl, 0)
        sa = pywintypes.SECURITY_ATTRIBUTES()
        sa.SECURITY_DESCRIPTOR = sd
        self.handle = win32pipe.CreateNamedPipe('\\\\.\\pipe\\' + pipe_name(name),
            win32pipe.PIPE_ACCESS_DUPLEX | 0x80000,
            win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_NOWAIT | 8,
            1, 64, 64, 0, sa)
        self.stack = stack
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        import win32pipe, win32file, pywintypes
        connected, data, deadline = False, b'', 0
        while not self.stack._stop.wait(.05):
            try:
                if not connected:
                    try:
                        win32pipe.ConnectNamedPipe(self.handle, None)
                    except pywintypes.error as exc:
                        if exc.winerror != 535:
                            if exc.winerror in (536, 232): continue
                            raise
                    connected, deadline = True, time.monotonic() + 2
                try:
                    _, chunk = win32file.ReadFile(self.handle, 64)
                    data += chunk
                except pywintypes.error as exc:
                    if exc.winerror != 232: raise
                if data == b'shutdown\n':
                    self.stack._stop.set()
                    try:
                        self.stack.disarm_director()
                    except Exception:
                        self.stack.log.error('Shutdown disarm failed')
                    self.stack.stop()
                    win32file.WriteFile(self.handle, b'ok\n')
                    return
                if len(data) > 32 or b'\n' in data or time.monotonic() > deadline:
                    win32pipe.DisconnectNamedPipe(self.handle)
                    connected, data = False, b''
            except pywintypes.error:
                try: win32pipe.DisconnectNamedPipe(self.handle)
                except pywintypes.error: pass
                connected, data = False, b''

    def close(self):
        self.thread.join(timeout=30)
        import win32file
        win32file.CloseHandle(self.handle)
